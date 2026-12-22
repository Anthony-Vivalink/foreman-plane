"""R16-FIX (R15-EVAL §6-1) — 来源证明的登记簿。

一个 **final target** 是工作区的资源，不是某个任务或某一代的私产。登记簿
因此为每一个**规范化资源**（以及目录资源的每一个**子项**）保存：

* 最近一次被**接受**的不可变版本 —— 它的**存在性**和它的**摘要**（一次
  字节快照，绝不是「现在磁盘上是什么」）；
* 这个版本的**来源** —— 是哪一次 task / attempt / epoch / commit 接受的。

R16-FIX（R15-EVAL §6-1「先让来源证明按资源和整批生效，缺证即停」）把这一层
改成四件事：

1. **身份统一**：锁的键和登记的键是**同一个**规范化身份（``realpath`` 之后
   的规范路径）。声明用软链接指到别处，也还是那一个资源。
2. **子项身份**：目录的子项与被单独声明的子文件是**同一个**子项（键是
   「父资源 + 相对路径」的规范化结果）。父目录看得到子项的标记，子项也看
   得到父目录的代际 —— 换挡声明粒度绕不过去。
3. **整代清单**：一代的清单是**整版**的 —— 存在性、空目录、**删除项**
   （``exists=False``）都在清单里。一代只写它自己的子项，另一代写剩下的，
   两代合起来才是这一代的完整清单（不再按 ``rel`` 覆写、不再留残项）。
4. **逐版本历史**：每个子项保留它被接受过的**每一个版本**。撤销一次提交
   只去掉那一次提交写的版本，更早的一代**回到台面上**（R15 会得到空表）。

登记簿只回答「我们接受过这个资源的什么、来源是谁」，它自己不决定任何事。

R17-FIX（R16-EVAL §4.4 / §4.5 / §5）在 R16 的基础上补三件事：

1. **删除按子项身份记账**（§4.4）：一代的清单是**整版**的 —— 上一代
   接受过、这一代没有的子项就是**删除**（``exists=False``）。这个判断
   按**子项身份**（规范化路径）做，不再只看**同一个声明根**：先独立
   声明子文件、后通过父目录删掉它，也是一次删除。
2. **消标的合成边界**（§4.5）：消标只认**同一个子项**上的写入，写入
   必须落在「打标」与「消标」**之间**，而且那个提交**没有被撤销**。
3. **旧账迁移是显式的**（§5）：旧账里「消标不带 ``mark_seq``」的形状
   只有在运维**显式**跑一次迁移之后才会被认；新事件一律按新规则判。
"""

from __future__ import annotations

import os
from typing import Any, Iterable

__all__ = [
    "normalise_resource",
    "canonical_resource",
    "is_under",
    "AcceptedRegistry",
    "fold_source_proof",
    "migrate_legacy_events",
]


def normalise_resource(path: Any) -> str:
    """The canonical key of a resource.

    Two declarations of the same file (relative / absolute, with a
    trailing separator, with a different case on a case-insensitive
    filesystem, through a symlink) must fold into **one** entry, otherwise
    the registry would keep two histories for one resource.

    R16-FIX (§6-1) — the key is the **real** path: the isolation lock and
    the registry must name the same resource, so a symlinked declaration
    cannot carry a second, unmarked identity.
    """
    text = str(path or "")
    if not text:
        return ""
    text = os.path.expanduser(text)
    text = os.path.abspath(text)
    text = os.path.realpath(text)
    text = os.path.normpath(text)
    return os.path.normcase(text)


#: R16-FIX (§6-1) — the same canonical identity under an explicit name:
#: the lock key and the registry key are the *same* function.
canonical_resource = normalise_resource


def is_under(child: Any, parent: Any) -> bool:
    """True when the normalised ``child`` lies inside the normalised ``parent``.

    The unit of the isolation is the **resource** *and* its child items:
    a file inside a directory resource is part of that resource, and a
    directory resource is part of every file below it.  A mark on one of
    them has to be seen from the others, otherwise a change of the
    declaration granularity (the file one generation, the directory the
    next) would walk around the isolation.
    """
    child_key = normalise_resource(child)
    parent_key = normalise_resource(parent)
    if not child_key or not parent_key:
        return False
    if child_key == parent_key:
        return True
    return child_key.startswith(parent_key.rstrip("/") + "/")


def _item_path(final: str, rel: str) -> str:
    """The identity of one **child item** of a resource.

    A plain file is its own item (the relative path is empty); a child of
    a directory resource is identified by the resource plus the relative
    path.  The identity is canonical, so the same child declared on its
    own and declared through its parent is **one** item.
    """
    if not final:
        return ""
    if not rel:
        return final
    return normalise_resource(os.path.join(final, rel))


def _rel_under(final: str, item_path: str) -> str | None:
    """The relative path of ``item_path`` inside ``final`` (or ``None``)."""
    if not final or not item_path:
        return None
    if item_path == final:
        return ""
    if item_path.startswith(final.rstrip("/") + "/"):
        return item_path[len(final.rstrip("/")) + 1:]
    return None


class AcceptedRegistry:
    """The folded state of the accepted-version ledger events."""

    def __init__(self) -> None:
        # item path -> the versions written for it, oldest first
        self.item_versions: dict[str, list[dict[str, Any]]] = {}
        # final -> the generations written for it, oldest first
        self.generations: dict[str, list[dict[str, Any]]] = {}
        # the revoked commit ids
        self.revoked: set[str] = set()
        # (event index, final, commit id) of every accepted write
        self.writes: list[tuple[int, str, str | None]] = []
        self._rewrite_marks: dict[tuple[int, str], int] = {}
        # R18-FIX (R17-EVAL §6-1 第 1 条「消标按精确子项覆盖」) —
        # (event index, **子项路径**, commit id)：每一次写入的**子项身份**。
        # 父目录的一次登记能消掉**它自己写过的那个子项**上的标记，别的
        # 子项不动（R17-EVAL §4.5 的边界不变）。
        self.item_writes: list[tuple[int, str, str | None]] = []
        # R16-FIX (R15-EVAL §6-1「提交清单完整持久化后一次生效」) —
        # commit id -> the finals whose **complete** manifest already landed
        # in one of its events.  The detail events of the same commit are
        # then redundant: the manifest is the authority (it carries
        # existence, empty trees and deletions).
        self._covered: dict[str, set[str]] = {}

    # ------------------------------------------------------------------
    # folding
    # ------------------------------------------------------------------
    @classmethod
    def from_events(cls, events: Iterable[dict] | None) -> "AcceptedRegistry":
        """Fold the ledger events (oldest first) into the registry.

        ``accepted_version`` writes one immutable version of one resource
        (or of one child item of a directory resource); ``accepted_generation``
        writes the **complete** manifest of one generation (existence, empty
        trees and deletions included); ``accepted_revoked`` removes every
        version that was written by the revoked commit.
        """
        registry = cls()
        for index, record in enumerate(events or []):
            if not isinstance(record, dict):
                continue
            kind = str(record.get("event") or "")
            if kind == "accepted_version":
                registry._apply_version(record, index)
            elif kind == "accepted_generation":
                registry._apply_generation(record, index)
            elif kind == "accepted_revoked":
                registry._revoke(record)
        return registry

    def _push(self, final: str, rel: str, entry: dict[str, Any]) -> None:
        path = _item_path(final, rel)
        if not path:
            return
        self.item_versions.setdefault(path, []).append(entry)

    def _make_entry(
        self,
        final: str,
        rel: str,
        record: dict[str, Any],
        index: int,
        *,
        sha256: Any = None,
        exists: Any = True,
        kind: str | None = None,
    ) -> dict[str, Any]:
        return {
            "final": final,
            "rel": rel,
            "item_path": _item_path(final, rel),
            "kind": kind or record.get("kind") or ("dir_item" if rel else "file"),
            "sha256": record.get("sha256") if sha256 is None else sha256,
            "exists": bool(record.get("exists", True)) if exists is None else bool(exists),
            "commit_id": record.get("commit_id"),
            "source": record.get("source") or "published_commit",
            "task_id": record.get("task_id"),
            "attempt_id": record.get("attempt_id"),
            "epoch": record.get("epoch"),
            "index": index,
        }

    def _apply_version(self, record: dict, index: int) -> None:
        final = normalise_resource(record.get("final"))
        if not final:
            return
        # R16-FIX (R15-EVAL §6-1「提交清单完整持久化后一次生效」) — 一条
        # ``accepted_version`` 事件可以带着这一批的**完整清单**
        # (``generation``)。清单先落盘，这一代才算登记了；随后写下的
        # 明细（每子项一条）是**冗余**的 —— 清单才是权威（它带存在性、
        # 空目录和删除项）。
        generation = record.get("generation")
        if isinstance(generation, dict) and isinstance(generation.get("finals"), dict):
            commit_id = str(record.get("commit_id") or "")
            covered = self._covered.setdefault(commit_id, set())
            # 同一提交的清单只登记一次：后面的明细事件是冗余的。已经
            # 登记过的 final 也不再重复登记（补齐是幂等的）。
            pending = {
                key: spec
                for key, spec in generation["finals"].items()
                if normalise_resource(key) not in covered
            }
            if not pending:
                return
            for key, spec in pending.items():
                item = normalise_resource(key)
                if not item:
                    continue
                covered.add(item)
                self._apply_one_generation(item, spec, record, index)
            return
        # 明细事件：如果同一提交的完整清单已经落盘，这条明细不重复登记。
        if final in self._covered.get(str(record.get("commit_id") or ""), set()):
            return
        # R17-FIX (R16-EVAL §5「旧账兼容退化」) — 迁移把「已经被同一提交
        # 的完整清单覆盖」的旧明细标成 ``covered``：它不再重复登记（清单
        # 才是权威）。但**写入**仍然记下来 —— 消标要看的是「这个提交写过
        # 这个资源」，不是「这个资源有几条明细」。
        if record.get("covered"):
            self.writes.append((index, final, record.get("commit_id")))
            return
        rel = str(record.get("rel") or "")
        entry = self._make_entry(final, rel, record, index)
        self._push(final, rel, entry)
        self.writes.append((index, final, record.get("commit_id")))
        # R18-FIX (R17-EVAL §6-1 第 1 条「消标按精确子项覆盖」) — 这次
        # 写入**子项身份**也记下来：一条 ``accepted_version`` 写的是
        # 「这个子项的字节被这个提交接受了」。父目录的一次登记因此能消掉
        # **它自己写过的那个子项**上的标记（干净后继），但消不掉**别的**
        # 子项上的标记（R17-EVAL §4.5 的边界不变）。
        self.item_writes.append(
            (index, _item_path(final, rel), record.get("commit_id"))
        )

    def _apply_generation(self, record: dict, index: int) -> None:
        """Apply the **complete manifest** of one generation.

        The manifest is written either for one resource (``final`` +
        ``manifest``) or for a whole batch (``finals``).
        """
        finals = record.get("finals")
        if isinstance(finals, dict) and finals:
            commit_id = str(record.get("commit_id") or "")
            covered = self._covered.setdefault(commit_id, set())
            for key, spec in finals.items():
                item = normalise_resource(key)
                if not item:
                    continue
                covered.add(item)
                self._apply_one_generation(item, spec, record, index)
            return
        final = normalise_resource(record.get("final"))
        spec = record.get("manifest")
        if spec is None:
            spec = record.get("items")
        self._apply_one_generation(final, spec or {}, record, index)

    def _apply_one_generation(
        self,
        final: str,
        spec: Any,
        record: dict,
        index: int,
    ) -> None:
        if not final:
            return
        if not isinstance(spec, dict):
            return
        kind = str(spec.get("kind") or "dir")
        items = spec.get("items")
        if not isinstance(items, dict):
            items = {
                str(rel): (info if isinstance(info, dict) else {"sha256": info})
                for rel, info in spec.items()
                if rel not in ("kind",)
            }
        written: dict[str, dict[str, Any]] = {}
        for rel in sorted(items):
            info = items[rel] if isinstance(items[rel], dict) else {"sha256": items[rel]}
            entry = self._make_entry(
                final,
                str(rel),
                record,
                index,
                sha256=info.get("sha256"),
                exists=info.get("exists", True),
                kind="dir_item" if str(rel) else ("file" if kind == "file" else "dir_item"),
            )
            self._push(final, str(rel), entry)
            written[str(rel)] = entry
        # R16-FIX (§6-1) — **整版替换**：上一代有、这一代没有的子项被记为
        # 「不存在」（删除项进清单）。否则两代各写一部分时，清单会一直留
        # 着上一代的残项（混版）。
        #
        # R17-FIX (R16-EVAL §4.4「跨根删除 + 空树版本」) — 这一步按
        # **子项身份**（规范化路径）判断，不再只看**同一个声明根**。
        # 旧实现只统计 ``self.generations[final]``（同一个根下的历代），
        # 于是「先**独立**声明子文件、后由**父目录**的清单删掉它」这一种
        # 删除根本没有被记下来：登记簿仍然报着那个子文件的**旧版本**，
        # 旧字节被当成「已证明」签进清单。
        for item_path in self._deleted_items(final, kind, index, written):
            rel = _rel_under(final, item_path)
            if rel is None:
                continue
            entry = self._make_entry(
                final, rel, record, index, sha256=None, exists=False, kind="dir_item"
            )
            self._push(final, rel, entry)
            written[rel] = entry
        self.generations.setdefault(final, []).append(
            {
                "index": index,
                "kind": kind,
                "items": written,
                "commit_id": record.get("commit_id"),
            }
        )
        # Coverage (including inferred tombstones) is not a write. Only
        # explicitly rewritten items with a frozen seed sequence may clear
        # a mark. Legacy full manifests without this proof remain readable
        # as versions, but do not authorize removing isolation marks.
        rewrites = spec.get("rewrite_marks")
        if not isinstance(rewrites, dict):
            return
        for rel, seq in rewrites.items():
            if type(seq) is not int or seq < 1 or not isinstance(rel, str):
                continue
            if rel and (rel not in items or not written[rel].get("exists")):
                continue
            if not rel and not spec.get("exists", True):
                continue
            key = _item_path(final, rel)
            self._rewrite_marks[index, key] = seq
            self.item_writes.append((index, key, record.get("commit_id")))

    def _deleted_items(
        self,
        final: str,
        kind: str,
        index: int,
        written: dict[str, dict[str, Any]],
    ) -> list[str]:
        """The item paths this generation **deletes**.

        A generation is the **complete** manifest of the resource it
        declares: an item that was accepted before and is not in the
        manifest any more is **deleted** (``exists=False``).

        R17-FIX (R16-EVAL §4.4) — the deletion is decided on the **item
        identity** (the canonical path of the item), never on the
        declaration root.  A child that was accepted **on its own** and
        is later dropped by the manifest of its **parent directory** is
        the very same deletion — it must be visible from every
        declaration root of that item, otherwise the deleted bytes stay
        in the registry as an accepted version.

        The root itself is a deletion candidate only for a **file**
        resource (a file is its own item); a directory root is not an
        item of its own manifest.

        R18-FIX (R17-EVAL §3.2 第 1 条「旧文件证明复活」) — **换型**
        也是删除：同一个路径先是文件（a1 接受 ``aux.md=GOOD``），后来
        变成**目录**（a2 接受空目录 ``aux.md``），那么 a1 的那份文件证明
        在 a2 就不再成立 —— 路径已经不是那个文件了。旧实现只按
        ``final.rstrip("/") + "/"`` 前缀找子项，文件根本身（``rel=""``）
        落在这个前缀**之外**，于是它永远不会被记成删除：登记簿仍报着
        a1 的摘要，a3 把旧字节放回去就能被当成「已证明」签进清单
        （R17-EVAL §3.2 的第一个新回归）。
        """
        candidates: list[str] = []
        written_paths = {
            str(entry.get("item_path") or "") for entry in written.values()
        }
        prefix = final.rstrip("/") + "/"
        paths = [path for path in self.item_versions if path.startswith(prefix)]
        if kind == "file" and final in self.item_versions:
            paths.append(final)
        elif kind == "dir" and final in self.item_versions:
            # R18-FIX (R17-EVAL §3.2 第 1 条) — **换型**：这一代把这条
            # 路径声明成**目录**，而之前它是一个**文件**（rel 为空的
            # 根项）—— 那个文件的版本就此作废（记成删除）。
            root_versions = self.item_versions.get(final) or []
            root_latest = root_versions[-1] if root_versions else None
            if root_latest is not None and str(root_latest.get("rel") or "") == "":
                paths.append(final)
        for item_path in sorted(set(paths)):
            if item_path in written_paths:
                continue
            versions = self.item_versions.get(item_path) or []
            latest = versions[-1] if versions else None
            if latest is not None and int(latest.get("index") or 0) >= index:
                # written by **this** event (another final of the same
                # batch) — that is a write, not a deletion
                continue
            candidates.append(item_path)
        return candidates

    def _revoke(self, record: dict) -> None:
        commit_id = record.get("commit_id")
        if not commit_id:
            return
        self.revoked.add(str(commit_id))

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    def _current_version(self, versions: list[dict[str, Any]]) -> dict | None:
        """The newest version that was not revoked.

        R16-FIX (§6-1) — 撤销一次提交只去掉那一次提交写的版本；**更早的
        一代回到台面上**（R15 在这里得到的是空表）。
        """
        for entry in reversed(versions):
            commit_id = entry.get("commit_id")
            if commit_id is not None and str(commit_id) in self.revoked:
                continue
            return entry
        return None

    def has_history(self, final: Any) -> bool:
        """Is there an accepted version of this resource at all?"""
        key = normalise_resource(final)
        if self.items(key):
            return True
        return bool(self.generations.get(key))

    def items(self, final: Any) -> dict[str, dict]:
        """The accepted items of a resource (``rel`` -> entry).

        For a plain file the only key is ``""`` (the file itself); for a
        directory it is one key per child item.  The projection is made on
        the **item identity**, so a child that was accepted on its own and
        the same child accepted through its parent are one item.
        """
        key = normalise_resource(final)
        out: dict[str, dict] = {}
        for item_path, versions in self.item_versions.items():
            rel = _rel_under(key, item_path)
            if rel is None:
                continue
            current = self._current_version(versions)
            if current is None:
                continue
            out[rel] = current
        return out

    def commit_id(self, final: Any) -> str | None:
        """The commit that accepted the current version of a resource."""
        items = self.items(final)
        best: dict | None = None
        for entry in items.values():
            if not entry.get("commit_id"):
                continue
            if best is None or int(entry.get("index") or 0) >= int(best.get("index") or 0):
                best = entry
        if best is not None:
            return str(best.get("commit_id"))
        # R17-FIX (R16-EVAL §4.4「空树版本」) — 一个**没有子项**的资源
        # （空树、空文件）没有子项可查，退回到**代际**记录。旧实现取的是
        # **最早**一代的提交号，于是两次连续的空树登记（c1 → c2）报出来的
        # 仍然是 c1 —— 登记簿落后了一代。这里取**最新**（且没有被撤销的）
        # 一代。
        for generation in reversed(self.generations.get(normalise_resource(final), [])):
            commit_id = generation.get("commit_id")
            if not commit_id:
                continue
            if str(commit_id) in self.revoked:
                continue
            return str(commit_id)
        return None

    def prove_map(self) -> dict[str, str]:
        """The accepted digest of every item that exists.

        R16-FIX (§6-1) — 这是「已经证明过」的清单：这一批**没有自己产出**
        的字节，只有落在这份清单里（摘要相同）才算有来源。
        """
        out: dict[str, str] = {}
        for item_path, versions in self.item_versions.items():
            current = self._current_version(versions)
            if current is None:
                continue
            if not current.get("exists", True):
                continue
            digest = current.get("sha256")
            if not digest:
                continue
            out[item_path] = str(digest)
        return out

    def written_after(
        self,
        final: Any,
        commit_id: Any,
        index: int,
        until: int | None = None,
        mark_seq: int | None = None,
    ) -> bool:
        """Did ``commit_id`` write an accepted version of **this** item
        **after** the event at ``index`` (and **before** ``until``)?

        R16-FIX (§6-1) — 消标必须绑定**更新的**同资源提交：旧提交的编号
        重放一次，什么也消不掉。

        R17-FIX (R16-EVAL §4.5「消标的合成边界」) — 三条边界：

        * ``until`` —— 这次写入必须落在**打标**与**消标****之间**。
          「打标 → 消标 → 未来登记」里的那次登记是**将来**的证据，
          消不掉**当时**的标记。
        * **同一个子项** —— 父目录/子文件的**前缀关系不是**同一个子项：
          子文件上的标记不会被父目录的一次登记消掉（换挡声明粒度
          绕不过去）。
        * **没有被撤销** —— 被撤销的提交写的版本不算证据。
        """
        if not commit_id:
            return False
        key = normalise_resource(final)
        for event_index, final_key, written_commit in self.writes:
            if event_index <= index:
                continue
            if until is not None and event_index >= int(until):
                continue
            if str(written_commit or "") != str(commit_id):
                continue
            if str(written_commit or "") in self.revoked:
                continue
            if final_key != key:
                continue
            return True
        # R18-FIX (R17-EVAL §6-1 第 1 条「消标按精确子项覆盖」) — 父目录
        # 的一次登记能消掉**它自己写过的那个子项**上的标记：那一代确实
        # 产出了那个子项的字节（干净后继）。**别的**子项消不掉
        # （R17-EVAL §4.5 的边界不变）。
        for event_index, item_key, written_commit in self.item_writes:
            if event_index <= index:
                continue
            if until is not None and event_index >= int(until):
                continue
            if str(written_commit or "") != str(commit_id):
                continue
            if str(written_commit or "") in self.revoked:
                continue
            if item_key != key:
                continue
            frozen = self._rewrite_marks.get((event_index, key))
            if frozen is not None and frozen != mark_seq:
                continue
            return True
        return False

    def compare(self, final: Any, live: dict[str, dict]) -> list[dict]:
        """Compare the live state of a resource with its accepted version.

        ``live`` maps ``rel`` -> ``{"sha256": ..., "exists": ...}`` and
        describes the state that was *verified* by the commit endpoint
        (the snapshot), not whatever is on the disk right now.

        Returns the list of differences:

        * ``"changed"`` — the bytes differ from the accepted version;
        * ``"added"`` — the live state has an item the accepted version
          does not have (this includes the *missing → new* case: the
          accepted version says the item does not exist, now it does);
        * ``"missing"`` — the accepted version has an item the live state
          does not have any more: a **deletion**.  A deletion carries no
          unproven bytes, so it does not stop a batch — the next
          generation records it in its own manifest (``exists=False``).
        """
        key = normalise_resource(final)
        accepted = self.items(key)
        # R16-FIX (§6-1「无历史须显式初始化」) — 一个**从没有被接受过**
        # 的资源没有「漂移」可言：它没有可比对的版本。这不是授信 ——
        # 「没有版本」意味着它的字节来源不明，这一批必须**自己产出**它，
        # 否则不许把它签进清单（这条准入在提交端签字的那一步，见
        # ``isolation.publish`` 的 ``proven``）。
        if not self.has_history(key):
            return []
        diffs: list[dict] = []
        for rel, entry in sorted(accepted.items()):
            current = live.get(rel)
            live_exists = current is not None and bool(current.get("exists", True))
            if not entry.get("exists", True):
                if live_exists:
                    diffs.append(
                        {
                            "final": key,
                            "rel": rel,
                            "kind": "added",
                            "accepted_sha256": None,
                            "live_sha256": current.get("sha256"),
                        }
                    )
                continue
            if not live_exists:
                diffs.append(
                    {
                        "final": key,
                        "rel": rel,
                        "kind": "missing",
                        "accepted_sha256": entry.get("sha256"),
                        "live_sha256": None,
                    }
                )
                continue
            if current.get("sha256") != entry.get("sha256"):
                diffs.append(
                    {
                        "final": key,
                        "rel": rel,
                        "kind": "changed",
                        "accepted_sha256": entry.get("sha256"),
                        "live_sha256": current.get("sha256"),
                    }
                )
        for rel, current in sorted(live.items()):
            if rel in accepted:
                continue
            diffs.append(
                {
                    "final": key,
                    "rel": rel,
                    "kind": "added",
                    "accepted_sha256": None,
                    "live_sha256": current.get("sha256"),
                }
            )
        return diffs


def fold_source_proof(
    events: Iterable[dict] | None,
    migrate: bool = False,
) -> tuple[AcceptedRegistry, dict[str, dict]]:
    """Fold the ledger **once** into the registry and the isolation marks.

    R16-FIX (R15-EVAL §6-1) — **一次一致读账**：登记簿和「未证明」标记来自
    **同一次**读取、同一份事件序列。两次分开的读账之间账本可能变，两个结论
    就可能互相矛盾。

    The marks are the finals whose live bytes were never proven
    (``final_unproven``).  A ``final_proven`` event only clears a mark when

    * it is bound to a ``commit_id`` (a lone,先行 event clears nothing),
    * it carries the ``mark_seq`` of the mark it clears (an old mark's
      number replays nothing), and
    * that commit really wrote the accepted version of the **same item**
      **between** the mark and this very event — the write is not
      revoked, and a parent/child relation is **not** the same item.

    R17-FIX (R16-EVAL §4.5) — the unmark event is the **upper bound**
    of the write it accepts: a registration that happens **after** the
    unmark is a *later* fact and cannot clear a mark that was written
    before it.

    R17-FIX (R16-EVAL §5) — ``migrate=True`` runs the **explicit**
    legacy migration first (see ``migrate_legacy_events``).  The
    migration is **never** applied implicitly: a new ledger is folded
    with the strict rules, and only an operator who upgrades an old
    ledger asks for the migration.
    """
    records = [rec for rec in (events or []) if isinstance(rec, dict)]
    if migrate:
        records = migrate_legacy_events(records)
    registry = AcceptedRegistry.from_events(records)
    marks: dict[str, dict] = {}
    counters: dict[str, int] = {}
    for index, record in enumerate(records):
        kind = str(record.get("event") or "")
        final = record.get("final")
        if not isinstance(final, str) or not final:
            continue
        key = normalise_resource(final)
        if kind == "final_unproven":
            counters[key] = counters.get(key, 0) + 1
            marks[key] = {
                "final": final,
                "key": key,
                "sha256": record.get("sha256"),
                "reason": record.get("reason") or "unproven_previous_attempt",
                # R16-FIX (§6-1) — 标记的序号由**账本里的顺序**决定：
                # 这个资源被标过第几次。事件自己写的 ``mark_seq`` 只是
                # 给人看的，折叠时一律按账本顺序重算 —— 这样「旧标记的
                # 序号」不可能被重放（消标必须对得上当前的序号）。
                "mark_seq": counters[key],
                "index": index,
            }
        elif kind == "final_proven":
            commit_id = record.get("commit_id")
            if not commit_id:
                # R15-FIX (§6-1) — 没有 commit 绑定的消标事件不认：
                # 它可能是在提交闭合之前就写下的先行事件。
                continue
            mark = marks.get(key)
            if mark is None:
                continue
            mark_seq = record.get("mark_seq")
            if mark_seq is None:
                # R16-FIX (§6-1) — 消标必须绑定**它要消的那一个标记**的
                # 序号；没有序号的消标事件（旧的、重放的）什么也消不掉。
                continue
            if type(mark_seq) is not int or mark_seq != mark.get("mark_seq"):
                continue
            # R17-FIX (R16-EVAL §4.5) — 这次写入必须落在**打标**与**消标**
            # 之间、写的是**同一个子项**、而且那个提交**没有被撤销**。
            if not registry.written_after(
                key,
                commit_id,
                int(mark.get("index") or 0),
                until=index,
                mark_seq=mark_seq,
            ):
                continue
            marks.pop(key, None)
    return registry, marks


def migrate_legacy_events(events: Iterable[dict] | None) -> list[dict]:
    """Migrate a **legacy** ledger into the current shape.

    R17-FIX (R16-EVAL §5「旧账兼容退化」) — R16 之前，消标事件**不**带
    ``mark_seq``：旧账里合法的形状是「打标 → 同资源的登记 c2 → 带着 c2
    的消标」。R16 之后这种消标什么也消不掉（缺序号），于是已经**关闭**
    的资源被重新冻住 —— 升级不能把旧账重新冻上，但新规则对新事件必须
    一样严。

    所以迁移是**显式**的一步：运维在升级旧账时跑一次它，得到的还是
    **同样严格**的规则 —— 迁移只补上缺失的 ``mark_seq``，不放松任何
    判定。它**不会**在 ``fold_source_proof`` 里自动发生。

    迁移做两件事：

    1. 给旧形状的 ``final_proven`` **补上** ``mark_seq``（按账本顺序
       重算当前标记的序号）。只有在下面三条**全部**成立时才补：

       * 事件带着 ``commit_id``；
       * 它指的是**当时还开着**的标记；
       * 标记与消标**之间**有一次**同一个子项**的、**没有被撤销**的
         写入。

       任何一条不成立，这条事件**原样不动** —— 它什么也消不掉。

    2. 把「同一提交的完整清单已经写过、但这条明细自己不带清单」的旧
       明细标成 ``covered``：清单才是权威，这条明细不再重复登记。

    迁移是**幂等**的：跑两次和跑一次的结果一样。
    """
    records = [rec for rec in (events or []) if isinstance(rec, dict)]
    out = [dict(rec) for rec in records]
    registry = AcceptedRegistry.from_events(records)
    # --- 1. the legacy ``final_proven`` without ``mark_seq`` -----------
    marks: dict[str, dict] = {}
    counters: dict[str, int] = {}
    for index, record in enumerate(records):
        kind = str(record.get("event") or "")
        final = record.get("final")
        if not isinstance(final, str) or not final:
            continue
        key = normalise_resource(final)
        if kind == "final_unproven":
            counters[key] = counters.get(key, 0) + 1
            marks[key] = {
                "final": final,
                "key": key,
                "sha256": record.get("sha256"),
                "reason": record.get("reason") or "unproven_previous_attempt",
                "mark_seq": counters[key],
                "index": index,
            }
            continue
        if kind != "final_proven":
            continue
        commit_id = record.get("commit_id")
        if not commit_id:
            continue
        mark = marks.get(key)
        if mark is None:
            # 没有还开着的标记 —— 这条消标什么也消不掉。
            continue
        if record.get("mark_seq") is None:
            # 旧形状：补上序号 —— 但**只有**在标记与消标**之间**真的有
            # 一次同一个子项的、没有被撤销的写入时才补。
            if registry.written_after(
                key,
                commit_id,
                int(mark.get("index") or 0),
                until=index,
            ):
                out[index]["mark_seq"] = int(mark.get("mark_seq") or 0)
                marks.pop(key, None)
            continue
        if int(record.get("mark_seq")) != int(mark.get("mark_seq") or 0):
            continue
        if not registry.written_after(
            key,
            commit_id,
            int(mark.get("index") or 0),
            until=index,
        ):
            continue
        marks.pop(key, None)
    # --- 2. the legacy detail events that a manifest already covers ----
    # The **complete manifest** of a commit is the authority: a detail
    # event of the same commit that describes an item the manifest has
    # already written is **redundant**.  It is marked ``covered`` (the
    # registry then skips it) — but only when the manifest really wrote
    # that **item** with the **same digest**, so the migration can never
    # lose a version.
    manifest_items: dict[str, dict[str, str]] = {}
    for record in records:
        commit_id = str(record.get("commit_id") or "")
        if not commit_id:
            continue
        finals: Any = None
        generation = record.get("generation")
        if isinstance(generation, dict) and isinstance(generation.get("finals"), dict):
            finals = generation["finals"]
        elif str(record.get("event") or "") == "accepted_generation":
            if isinstance(record.get("finals"), dict):
                finals = record["finals"]
            elif record.get("final"):
                finals = {str(record.get("final")): record.get("manifest") or {}}
        if not finals:
            continue
        for key, spec in finals.items():
            base = normalise_resource(key)
            if not base:
                continue
            items: Any = None
            if isinstance(spec, dict):
                items = spec.get("items")
                if not isinstance(items, dict):
                    items = {
                        str(rel): (info if isinstance(info, dict) else {"sha256": info})
                        for rel, info in spec.items()
                        if rel not in ("kind", "items")
                    }
            if not isinstance(items, dict):
                continue
            for rel, info in items.items():
                info = info if isinstance(info, dict) else {"sha256": info}
                path = _item_path(base, str(rel))
                if not path:
                    continue
                manifest_items.setdefault(commit_id, {})[path] = str(
                    info.get("sha256") or ""
                )
    for record in out:
        if str(record.get("event") or "") != "accepted_version":
            continue
        if isinstance(record.get("generation"), dict):
            continue
        commit_id = str(record.get("commit_id") or "")
        if not commit_id:
            continue
        item = normalise_resource(record.get("final"))
        if not item:
            continue
        path = _item_path(item, str(record.get("rel") or ""))
        written = manifest_items.get(commit_id, {})
        if path not in written:
            continue
        digest = str(record.get("sha256") or "")
        if digest and written[path] and written[path] != digest:
            # the manifest wrote **other** bytes for that item — the detail
            # is not redundant after all
            continue
        record["covered"] = True
    return out
