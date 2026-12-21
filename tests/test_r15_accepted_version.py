"""R15-FIX (R14-EVAL §6-1) —— 先封跨代误放行：已接受版本、隔离与来源证明。

R14-EVAL §4.1–4.2 的实测反例，本轮逐条钉住：

* **§4.1 第 1 组（被跳过的对象被当成基线）**：提交端跳过一个 final
  （来源不明的现物）之后，那些字节**不再是基线** —— 下一代既不能
  seed 它们，也不能把它们签进清单；要么这一批自己产出这些字节，
  要么整批冻结。
* **§4.1 第 2 组 / B-3（回滚没碰的对象被当成基线）**：同理。
* **§4.1 第 3 组（单条先行 ``final_proven`` 消标）**：消标必须绑定一个
  **真正闭合**的 commit；单条先行事件消不掉任何东西。
* **§4.1 第 4 组（声明粒度换挡、跨任务复用）**：隔离的单位是**资源
  及其子项**，而且是**全局**的：别的任务留下的未证明字节，本任务
  也不能签；跨任务复用的资源，其「最近已接受版本」照样是基线。
* **§4.2（同目录代间漂移、seed 交错）**：目录资源按**子项**记账 ——
  只换掉一个子项也要看得出来；seed 只从**验证过的副本**取 ——
  现物在取完快照之后被换掉时，执行体看到的仍然是那份被证明过的字节，
  而那一批也不许把那份额外的字节切上去。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.accepted import (  # noqa: E402
    AcceptedRegistry,
    is_under,
    normalise_resource,
)
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import Isolation  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9732"
OTHER_TASK = "T-20261221-9733"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


class _Body:
    """一个可控的执行体：只写卡片点名的**隔离区副本**。"""

    def __init__(
        self,
        content: str = "GOOD\n",
        exit_code: int = 0,
        write_acceptance: bool = True,
        write_writable: bool = True,
        direct: tuple[tuple[str, str], ...] = (),
        inside: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.content = content
        self.exit_code = exit_code
        self.write_acceptance = write_acceptance
        self.write_writable = write_writable
        # 直接写现物（越权）
        self.direct = list(direct)
        # 写目录目标的 staged 子项：[(相对路径, 内容)]
        self.inside = list(inside)
        self.on_run = None
        self.ran = False
        self.seen: dict[str, str | None] = {}

    def run(self, task, **kwargs) -> RunResult:
        self.ran = True
        for line in (task or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("【验收】"):
                target = Path(
                    stripped[len("【验收】"):].strip().split("::")[0].strip()
                )
                # 记录执行体看到的**基线**。
                self.seen[str(target)] = _read(target)
                if self.write_acceptance:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(self.content, encoding="utf-8")
            elif stripped.startswith("【可写路径】"):
                for item in stripped[len("【可写路径】"):].split():
                    path = Path(item)
                    self.seen[str(path)] = _read(path)
                    if path.suffix:
                        if self.write_writable:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text(self.content, encoding="utf-8")
                    else:
                        for rel, text in self.inside:
                            child = path / rel
                            child.parent.mkdir(parents=True, exist_ok=True)
                            child.write_text(text, encoding="utf-8")
        for path, text in self.direct:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text, encoding="utf-8")
        if self.on_run is not None:
            self.on_run()
        return RunResult(exit_code=self.exit_code, stdout="", stderr="")


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.production.mkdir(parents=True, exist_ok=True)
        self.config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        self.ledger = Ledger(self.config.ledger_path)
        (self.home / "agents.json").write_text(
            json.dumps(
                {"agents": {"writer": {"command": f'"{sys.executable}" -c "pass" {{task}}'}}}
            ),
            encoding="utf-8",
        )
        # 三个资源：验收产物 / 一个可写文件 / 一个可写目录
        self.report = self.production / "report.md"
        self.aux = self.production / "aux.md"
        self.aux.write_text("OLD\n", encoding="utf-8")
        self.tree = self.production / "tree"
        self.tree.mkdir(parents=True, exist_ok=True)
        (self.tree / "item.md").write_text("ITEM\n", encoding="utf-8")

    # -- helpers ---------------------------------------------------------
    def dispatcher(self, body=None) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def dispatch(
        self,
        body,
        writable: list[Path] | None = None,
        task: str = TASK,
        card_text: str | None = None,
    ) -> dict:
        """Dispatch one generation.

        A second generation of the same task id needs ``force``: the first
        one ended in a terminal state (``done``), and the plane refuses a
        re-dispatch of a terminal task without it.  The force only lifts
        the idempotency check — the attempt, the epoch and the journal are
        still allocated anew.
        """
        text = card_text if card_text is not None else self.card(
            writable=writable, task=task
        )
        return self.dispatcher(body).dispatch(
            text,
            agent="writer",
            workdir=str(self.home),
            force=True,
        )

    def card(
        self,
        writable: list[Path] | None = None,
        task: str = TASK,
        acceptance: str | None = None,
    ) -> str:
        acc = acceptance or f"{self.report}::contains=GOOD"
        lines = [f"【id】{task}", f"【验收】{acc}"]
        if writable:
            lines.append("【可写路径】" + " ".join(str(item) for item in writable))
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def events(self, kind: str, task: str = TASK) -> list[dict]:
        return [r for r in self.ledger.events(task) if r.get("event") == kind]

    def mark_unproven(self, final: Path, task: str = TASK) -> None:
        """在 ledger 里留下一个「未证明」的隔离标记。"""
        self.ledger.append(
            "final_unproven",
            task,
            final=str(final),
            sha256=None,
            reason="unproven_previous_attempt",
        )


# ----------------------------------------------------------------------
# 登记簿本身：按资源、按子项
# ----------------------------------------------------------------------
class AcceptedRegistryTests(unittest.TestCase):
    """R15-FIX (§6-1) — 「最近已接受的不可变版本」的登记簿。"""

    def test_a_resource_without_history_has_no_version(self) -> None:
        registry = AcceptedRegistry.from_events([])
        self.assertFalse(registry.has_history("/x/report.md"))
        self.assertEqual(registry.items("/x/report.md"), {})
        self.assertIsNone(registry.commit_id("/x/report.md"))

    def test_the_version_is_kept_per_child_item(self) -> None:
        registry = AcceptedRegistry.from_events(
            [
                {
                    "event": "accepted_version",
                    "final": "/x/tree",
                    "kind": "dir_item",
                    "rel": "a.md",
                    "sha256": "1",
                    "commit_id": "c1",
                },
                {
                    "event": "accepted_version",
                    "final": "/x/tree",
                    "kind": "dir_item",
                    "rel": "b.md",
                    "sha256": "2",
                    "commit_id": "c1",
                },
            ]
        )
        items = registry.items("/x/tree")
        self.assertEqual(sorted(items), ["a.md", "b.md"])
        diffs = registry.compare(
            "/x/tree",
            {
                "a.md": {"sha256": "1", "exists": True},
                "b.md": {"sha256": "9", "exists": True},
            },
        )
        self.assertEqual([d["rel"] for d in diffs], ["b.md"])
        self.assertEqual(diffs[0]["kind"], "changed")

    def test_a_revocation_removes_exactly_that_commit(self) -> None:
        registry = AcceptedRegistry.from_events(
            [
                {
                    "event": "accepted_version",
                    "final": "/x/a.md",
                    "kind": "file",
                    "rel": "",
                    "sha256": "1",
                    "commit_id": "c1",
                },
                {
                    "event": "accepted_version",
                    "final": "/x/b.md",
                    "kind": "file",
                    "rel": "",
                    "sha256": "2",
                    "commit_id": "c2",
                },
                {"event": "accepted_revoked", "commit_id": "c1"},
            ]
        )
        self.assertFalse(registry.has_history("/x/a.md"))
        self.assertTrue(registry.has_history("/x/b.md"))

    def test_one_resource_folds_into_one_key(self) -> None:
        self.assertEqual(normalise_resource("/x/tree/"), normalise_resource("/x/tree"))
        self.assertTrue(is_under("/x/tree/item.md", "/x/tree"))
        self.assertFalse(is_under("/x/tree2/item.md", "/x/tree"))


# ----------------------------------------------------------------------
# §4.1 第 1 组：提交端跳过的对象保持隔离
# ----------------------------------------------------------------------
class RestoreSkipTests(_Case):
    """R14-EVAL §4.1 第 1 组 — 跳过（来源不明）的 final 不是基线。"""

    def _skipped_by_the_restore(self):
        body = _Body(content="GOOD\n", direct=[(str(self.aux), "GOOD\n")])
        dispatcher = self.dispatcher(body)
        original = Isolation.restore

        def _restore_after_a_swap(iso, *args, **kwargs):
            # 恢复入口：现物已经被换成来源不明的字节 —— 恢复必须跳过它，
            # 不得用控制副本盖掉（R13-EVAL §3 B 第 3 条）。
            self.aux.write_text("STOLEN\n", encoding="utf-8")
            return original(iso, *args, **kwargs)

        with unittest.mock.patch.object(
            Isolation, "restore", _restore_after_a_swap
        ):
            receipt = dispatcher.dispatch(
                self.card(writable=[self.report, self.aux]),
                agent="writer",
                workdir=str(self.home),
                force=True,
            )
        return receipt

    def test_the_violation_is_caught_before_the_switch(self) -> None:
        receipt = self._skipped_by_the_restore()
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("commit_reason"), "isolation_violation")
        classes = receipt.get("change_classification") or []
        self.assertTrue(classes)
        self.assertEqual(classes[0].get("class"), "confirmed_violation")

    def test_the_skipped_final_is_kept_in_isolation(self) -> None:
        receipt = self._skipped_by_the_restore()
        actions = {
            str(item.get("final")): item.get("action")
            for item in receipt.get("rolled_back") or []
        }
        self.assertEqual(actions.get(str(self.aux)), "skipped_unknown_author")
        self.assertTrue(
            self.events("final_unproven"),
            "a skipped final stays in isolation — it is recorded in the ledger",
        )

    def test_the_next_generation_does_not_seed_it(self) -> None:
        self._skipped_by_the_restore()
        body = _Body(content="GOOD\n", write_writable=False)
        receipt = self.dispatch(body, writable=[self.report, self.aux])
        untrusted = receipt.get("untrusted_targets") or {}
        self.assertIn(
            str(self.aux),
            untrusted,
            "the unproven bytes are not a baseline of the next generation",
        )
        for path, seen in body.seen.items():
            self.assertNotEqual(
                seen,
                "STOLEN\n",
                f"the unproven bytes must not be seeded into {path}",
            )

    def test_the_next_generation_freezes_instead_of_signing_them_in(self) -> None:
        self._skipped_by_the_restore()
        body = _Body(content="GOOD\n", write_writable=False)
        receipt = self.dispatch(body, writable=[self.report, self.aux])
        self.assertEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "a batch that does not produce the unproven bytes is frozen",
        )
        self.assertEqual(receipt.get("published"), [])
        self.assertEqual(self.aux.read_text(encoding="utf-8"), "STOLEN\n")


# ----------------------------------------------------------------------
# §4.1 第 2 组：回滚没碰的对象保持隔离
# ----------------------------------------------------------------------
class RollbackUntouchedTests(_Case):
    """R14-EVAL §4.1 第 2 组 / B-3 — 回滚没动的对象不是基线。"""

    def _untouched(self):
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        original = Isolation.detect_changes
        state = {"injected": False}

        def _detect_then_write(iso, *args, **kwargs):
            result = original(iso, *args, **kwargs)
            if not state["injected"]:
                state["injected"] = True
                # 检测刚做完，别人在切换之前动了现物 —— 归属不明。
                self.aux.write_text("OTHER\n", encoding="utf-8")
            return result

        with unittest.mock.patch.object(
            Isolation, "detect_changes", _detect_then_write
        ):
            receipt = dispatcher.dispatch(
                self.card(writable=[self.report, self.aux]),
                agent="writer",
                workdir=str(self.home),
                force=True,
            )
        return receipt, state

    def test_the_batch_is_not_published(self) -> None:
        receipt, state = self._untouched()
        self.assertTrue(state["injected"], "the race was really injected")
        self.assertNotEqual(receipt.get("commit"), "published")

    def test_the_untouched_final_is_kept_in_isolation(self) -> None:
        receipt, _state = self._untouched()
        untouched = receipt.get("rollback_untouched") or []
        finals = {str(item.get("final")) for item in untouched}
        self.assertIn(str(self.aux), finals)
        self.assertTrue(
            self.events("final_unproven"),
            "a final nobody rolled back stays in isolation",
        )

    def test_the_next_generation_freezes(self) -> None:
        self._untouched()
        body = _Body(content="GOOD\n", write_writable=False)
        receipt = self.dispatch(body, writable=[self.report, self.aux])
        self.assertEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "the untouched bytes are not a baseline of the next generation",
        )
        self.assertEqual(self.aux.read_text(encoding="utf-8"), "OTHER\n")


# ----------------------------------------------------------------------
# §4.1 第 3 组：消标必须绑定一个闭合的 commit
# ----------------------------------------------------------------------
class ProvenBindingTests(_Case):
    """R14-EVAL §4.1 第 3 组 — 单条先行 ``final_proven`` 消不掉标记。"""

    def _frozen_dispatch(self):
        body = _Body(content="GOOD\n", write_writable=False)
        return self.dispatch(body, writable=[self.report, self.aux])

    def test_a_lone_proven_event_clears_nothing(self) -> None:
        self.mark_unproven(self.aux)
        self.ledger.append(
            "final_proven",
            TASK,
            final=str(self.aux),
            sha256=None,
            notes=["先行事件，没有 commit 绑定"],
        )
        receipt = self._frozen_dispatch()
        self.assertEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "a lone final_proven event never clears the isolation",
        )

    def test_a_proven_event_with_a_wrong_commit_clears_nothing(self) -> None:
        self.mark_unproven(self.aux)
        self.ledger.append(
            "final_proven",
            TASK,
            final=str(self.aux),
            sha256=None,
            commit_id="commit-not-the-one",
        )
        receipt = self._frozen_dispatch()
        self.assertEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "a final_proven bound to another commit never clears the isolation",
        )

    def test_the_closed_commit_clears_the_mark(self) -> None:
        self.mark_unproven(self.aux)
        # 这一批自己产出了 aux 的字节 —— 提交闭合之后标记才消掉。
        body = _Body(content="GOOD\n")
        receipt = self.dispatch(body, writable=[self.report, self.aux])
        self.assertEqual(receipt.get("commit"), "published")
        proven = self.events("final_proven")
        self.assertTrue(proven, "a closed commit writes the disproof of the mark")
        self.assertTrue(proven[-1].get("commit_id"), "the disproof is bound to a commit")
        self.assertEqual(receipt.get("commit_reason"), "ok")


# ----------------------------------------------------------------------
# §4.1 第 4 组：粒度换挡与跨任务
# ----------------------------------------------------------------------
class GranularityTests(_Case):
    """R14-EVAL §4.1 第 4 组 — 隔离的单位是资源**及其子项**，而且是全局的。"""

    def _declare_the_directory(self, task: str = TASK):
        body = _Body(content="GOOD\n", write_writable=False)
        return self.dispatch(body, writable=[self.report, self.tree], task=task)

    def test_a_marked_file_makes_its_directory_untrusted(self) -> None:
        self.mark_unproven(self.tree / "item.md")
        receipt = self._declare_the_directory()
        untrusted = receipt.get("untrusted_targets") or {}
        self.assertIn(
            str(self.tree),
            untrusted,
            "declaring the parent directory does not walk around the mark",
        )
        self.assertEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "a directory that contains an unproven item is not a baseline",
        )

    def test_another_task_gets_the_same_isolation(self) -> None:
        self.mark_unproven(self.tree / "item.md")
        receipt = self._declare_the_directory(task=OTHER_TASK)
        untrusted = receipt.get("untrusted_targets") or {}
        self.assertIn(
            str(self.tree),
            untrusted,
            "the isolation of a resource belongs to the resource, not to a task",
        )

    def test_the_mark_of_another_task_still_binds(self) -> None:
        self.mark_unproven(self.tree / "item.md", task=OTHER_TASK)
        receipt = self._declare_the_directory(task=TASK)
        untrusted = receipt.get("untrusted_targets") or {}
        self.assertIn(str(self.tree), untrusted)


# ----------------------------------------------------------------------
# §4.2：同目录代间漂移
# ----------------------------------------------------------------------
class DriftTests(_Case):
    """R14-EVAL §4.2 — 目录资源按**子项**记账。"""

    def _publish_the_tree(self):
        body = _Body(content="GOOD\n", inside=(("item.md", "NEW\n"),))
        receipt = self.dispatch(body, writable=[self.report, self.tree])
        self.assertEqual(receipt.get("commit"), "published")
        return receipt

    def test_the_accepted_version_is_kept_per_child_item(self) -> None:
        self._publish_the_tree()
        versions = self.events("accepted_version")
        tree_items = [
            item
            for item in versions
            if item.get("final") == normalise_resource(self.tree)
        ]
        self.assertTrue(tree_items, "the directory resource is recorded")
        self.assertEqual(
            [item.get("rel") for item in tree_items],
            ["item.md"],
            "the record is per child item, not one digest for the tree",
        )
        self.assertTrue(tree_items[0].get("commit_id"))
        self.assertEqual(tree_items[0].get("source"), "published_commit")

    def test_a_changed_child_makes_the_directory_untrusted(self) -> None:
        self._publish_the_tree()
        # 现物的一个子项被换掉了 —— 目录资源不再��那份已接受的副本。
        (self.tree / "item.md").write_text("TAMPERED\n", encoding="utf-8")
        body = _Body(content="GOOD\n", write_writable=False)
        receipt = self.dispatch(body, writable=[self.report, self.tree])
        untrusted = receipt.get("untrusted_targets") or {}
        self.assertEqual(
            untrusted.get(str(self.tree)),
            "differs_from_accepted_version",
            "one replaced child item is enough to lose the accepted version",
        )
        self.assertEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "a drifted directory is not a baseline of the next generation",
        )
        self.assertEqual(receipt.get("published"), [])

    def test_the_next_generation_may_reproduce_the_tree(self) -> None:
        self._publish_the_tree()
        (self.tree / "item.md").write_text("TAMPERED\n", encoding="utf-8")
        body = _Body(content="GOOD\n", inside=(("item.md", "NEW\n"),))
        receipt = self.dispatch(body, writable=[self.report, self.tree])
        self.assertEqual(
            receipt.get("commit"),
            "published",
            "a batch that produces the bytes itself is not frozen",
        )


# ----------------------------------------------------------------------
# §4.2：seed 交错
# ----------------------------------------------------------------------
class SeedInterleavingTests(_Case):
    """R14-EVAL §4.2 — 只从**验证过的副本** seed。"""

    def _swap_after_the_snapshot(self):
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        original = Isolation.snapshot
        state = {"injected": False}

        def _snapshot_then_swap(iso, *args, **kwargs):
            result = original(iso, *args, **kwargs)
            if not state["injected"]:
                state["injected"] = True
                # 快照取完之后，现物被换成了来源不明的字节。
                self.aux.write_text("STOLEN\n", encoding="utf-8")
            return result

        with unittest.mock.patch.object(
            Isolation, "snapshot", _snapshot_then_swap
        ):
            receipt = dispatcher.dispatch(
                self.card(writable=[self.report, self.aux]),
                agent="writer",
                workdir=str(self.home),
                force=True,
            )
        return receipt, body, state

    def test_the_body_sees_the_verified_copy(self) -> None:
        _receipt, body, state = self._swap_after_the_snapshot()
        self.assertTrue(state["injected"], "the swap was really injected")
        seen = {str(path): text for path, text in body.seen.items()}
        self.assertNotIn(
            "STOLEN\n",
            seen.values(),
            "the body must not see the bytes that were never proven",
        )

    def test_the_swapped_bytes_are_not_switched_over(self) -> None:
        receipt, _body, _state = self._swap_after_the_snapshot()
        self.assertNotEqual(
            receipt.get("commit"),
            "published",
            "a batch that cannot prove the live bytes does not switch them",
        )
        self.assertEqual(
            self.aux.read_text(encoding="utf-8"),
            "STOLEN\n",
            "the bytes of the other writer are not overwritten",
        )


# ----------------------------------------------------------------------
# §4.2：跨任务复用
# ----------------------------------------------------------------------
class CrossTaskTests(_Case):
    """R14-EVAL §4.2 — 跨任务复用的资源也有「最近已接受版本」。"""

    def test_the_accepted_version_of_another_task_is_a_baseline(self) -> None:
        body = _Body(content="GOOD\n")
        receipt = self.dispatch(body, writable=[self.report, self.aux], task=OTHER_TASK)
        self.assertEqual(receipt.get("commit"), "published")
        versions = self.events("accepted_version", task=OTHER_TASK)
        self.assertTrue(versions, "the closed commit records the accepted version")

        # 另一个任务用同一个资源：没有漂移 → 不是未证明的。
        body2 = _Body(content="GOOD2\n")
        receipt2 = self.dispatch(body2, writable=[self.report, self.aux], task=TASK)
        untrusted = receipt2.get("untrusted_targets") or {}
        self.assertNotIn(str(self.aux), untrusted)
        self.assertEqual(receipt2.get("commit"), "published")

    def test_a_drift_is_detected_across_tasks(self) -> None:
        body = _Body(content="GOOD\n")
        self.dispatch(body, writable=[self.report, self.aux], task=OTHER_TASK)
        self.aux.write_text("TAMPERED\n", encoding="utf-8")
        body2 = _Body(content="GOOD\n", write_writable=False)
        receipt2 = self.dispatch(body2, writable=[self.report, self.aux], task=TASK)
        untrusted = receipt2.get("untrusted_targets") or {}
        self.assertEqual(
            untrusted.get(str(self.aux)),
            "differs_from_accepted_version",
            "the accepted version of another task is binding too",
        )
        self.assertEqual(receipt2.get("commit_reason"), "unproven_baseline")


# ----------------------------------------------------------------------
# 依赖不满足：验收产物不得由上一代的现物顶替
# ----------------------------------------------------------------------
class AcceptanceDependencyTests(_Case):
    """R14-EVAL §4.2「依赖不满足」 — 验收产物不能是上一代的现物。"""

    def test_the_live_artefact_does_not_substitute_for_this_attempt(self) -> None:
        """上一代的现物**不能**顶替这一代的验收产物。"""
        body = _Body(content="GOOD\n")
        receipt = self.dispatch(body, writable=[self.aux])
        self.assertEqual(receipt.get("commit"), "published")
        self.assertEqual(self.report.read_text(encoding="utf-8"), "GOOD\n")

        # 下一代把验收产物写成别的内容：现物里还留着 GOOD，
        # 但验收读的是**这一代的隔离副本** —— 它不合格，就不发布。
        body2 = _Body(content="BAD\n")
        receipt2 = self.dispatch(body2, writable=[self.aux])
        self.assertIsNot(receipt2.get("acceptance_ok"), True)
        self.assertNotEqual(receipt2.get("commit"), "published")
        self.assertEqual(
            self.report.read_text(encoding="utf-8"),
            "GOOD\n",
            "a failed acceptance never switches a byte",
        )

    def test_a_missing_acceptance_artefact_does_not_pass(self) -> None:
        """这一代根本没产出验收产物：上一代的现物不能顶替它。"""
        body = _Body(content="GOOD\n")
        receipt = self.dispatch(body, writable=[self.aux])
        self.assertEqual(receipt.get("commit"), "published")

        # 下一代不写验收产物（可写路径里也没有它）。
        body2 = _Body(content="GOOD\n", write_acceptance=False)
        receipt2 = self.dispatch(body2, writable=[self.aux])
        self.assertIsNot(receipt2.get("acceptance_ok"), True)
        self.assertNotEqual(receipt2.get("commit"), "published")


# ----------------------------------------------------------------------
# 回归：干净路径没有被误拒
# ----------------------------------------------------------------------
class GreenPathTests(_Case):
    """回归 — 正常路径仍然发布，并且记下已接受的版本。"""

    def test_the_clean_path_still_publishes(self) -> None:
        body = _Body(content="GOOD\n")
        receipt = self.dispatch(body, writable=[self.report, self.aux])
        self.assertEqual(receipt.get("commit"), "published")
        self.assertEqual(
            [str(item.get("final")) for item in receipt.get("published") or []],
            [str(self.report), str(self.aux)],
        )
        self.assertTrue(self.events("done"))
        self.assertEqual(receipt.get("untrusted_targets"), {})
        self.assertEqual(self.events("final_unproven"), [])

    def test_the_accepted_version_is_recorded_with_its_provenance(self) -> None:
        body = _Body(content="GOOD\n")
        receipt = self.dispatch(body, writable=[self.report, self.aux])
        self.assertEqual(receipt.get("commit"), "published")
        versions = self.events("accepted_version")
        finals = {item.get("final") for item in versions}
        self.assertIn(normalise_resource(self.aux), finals)
        self.assertIn(normalise_resource(self.report), finals)
        for item in versions:
            self.assertTrue(item.get("commit_id"), "the version is bound to a commit")
            self.assertEqual(item.get("source"), "published_commit")
            self.assertTrue(item.get("sha256"))

    def test_the_second_generation_sees_the_accepted_version(self) -> None:
        body = _Body(content="GOOD\n")
        self.dispatch(body, writable=[self.report, self.aux])
        registry = AcceptedRegistry.from_events(self.ledger.events())
        self.assertTrue(registry.has_history(self.aux))
        self.assertTrue(registry.commit_id(self.aux))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
