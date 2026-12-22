"""R5-FIX · P0-1 — write isolation of an attempt and its commit endpoint.

Before R5-FIX the execution body wrote the **final target** directly: it
was started in the working directory and the artefact appeared exactly
where the card said it should.  Two consequences were fatal:

* a task that lost its lease (a newer attempt took over) still wrote its
  artefact into the final target — the old generation overwrote the
  result of the new one;
* two different reports that write the **same production file** could
  run at the same time, because the mutual exclusion was keyed by the
  *report name* (the acceptance path), not by the *resource* the card
  writes.

R5-FIX splits the write path in two:

``isolation area``
    the attempt directory (``<foreman home>/attempts/<attempt id>``).
    The execution body writes **only** here: the card text it receives
    points at the staged copies, and its working directory *is* the
    isolation area, so a relative write lands there as well.

``commit endpoint``
    the single place where the staged files are published to the final
    targets.  It publishes only when — **inside the task lock** — the
    lease of the attempt is still valid, the epoch of the attempt is
    still the current one and the attempt still owns the task.

Everything that changes the state of a task (the renewal, the takeover,
the reclaim, the commit) uses the same lock, so the check of the commit
endpoint can never race with them.

The isolation is two-layered:

1. **prevention** — the card text is rewritten so that the paths of the
   write set point into the isolation area, and the body runs with the
   isolation area as its working directory;
2. **detection** — the state of every final target is snapshotted
   before the body starts.  A body that ignores the rewrite and writes
   the final target anyway is detected; an attempt that is no longer
   authorised has its write **rolled back**, so the final target of an
   old generation carries **zero** bytes of that generation.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat as stat_module
import sys
import tempfile
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

__all__ = [
    "Isolation",
    "Target",
    "WriteSet",
    "build_write_set",
    "is_managed_rel",
    "parse_acceptance_path",
    "paths_overlap",
    "staged_path_for",
    "write_direct_bytes",
]


#: Sub directory of the attempt directory that holds the staged copies of
#: the **absolute** final targets.
STAGE_DIRNAME = "_stage"

#: Sub directory that holds the **control** files of the attempt (the
#: snapshot, the evidence of a rejected write) — kept apart from the
#: output of the attempt (R6-FIX).
CONTROL_DIRNAME = "_control"

#: Sub directory that holds the pre-run snapshot of the final targets.
SNAPSHOT_DIRNAME = "snapshot"

#: R18-FIX — how long a ``prepared`` batch isolation mark stays valid
#: (seconds).  The window between the mark and the switch is the copy
#: time of the batch (seconds); a mark that is much older belongs to a
#: batch that died before the switch and must not block the resource
#: forever.
BATCH_ISOLATION_TTL = 1800.0

#: Sub directory that holds the bytes of a rejected (unauthorised) write.
REJECT_DIRNAME = "rejected"

#: Sub directory that freezes the accepted bytes before the commit lock.
FROZEN_DIRNAME = "frozen"

#: A path token of the write set — the same character class the card
#: contract uses for its paths, with a longer bound (a real path is
#: longer than a task id).
PATH_TOKEN = re.compile(r"^[A-Za-z0-9_\-./~]{1,400}$")


def _is_path_token(token: str) -> bool:
    """True when a token really is a path (and not a word of the prose).

    A path either contains a separator or carries an extension — the same
    rule the card contract uses for a 【可写路径】 section.
    """
    text = str(token or "").strip()
    if not text or not PATH_TOKEN.match(text):
        return False
    return bool("/" in text or "~" in text or re.search(r"\.[A-Za-z0-9]{1,8}$", text))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _identity(st: os.stat_result) -> dict[str, int]:
    return {
        "dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
        "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns,
    }


def _writer_receipt(stream: Any, path: Path) -> dict:
    """Bind the bytes to the writer's still-open file, not a later path lookup."""
    stream.flush()
    st = os.fstat(stream.fileno())
    if not stat_module.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise OSError("not a private regular file")
    identity = _identity(st)
    if _identity(path.lstat()) != identity:
        raise OSError("writer displaced")
    digest = _sha256_bytes(path.read_bytes())
    if _identity(os.fstat(stream.fileno())) != identity or _identity(path.lstat()) != identity:
        raise OSError("writer changed during receipt")
    return {"path": str(path), "sha256": digest, "stat": identity}


def write_direct_bytes(path: str | os.PathLike[str], data: bytes) -> None:
    """Opt-in API for cooperative CLI writers; ordinary agents should use stage.

    The private inherited descriptor belongs to this invocation, unlike a
    receipt discovered by scanning the workspace or parsing agent prose.
    """
    fd = int(os.environ["FOREMAN_WRITE_RECEIPT_FD"])
    final = Path(os.path.abspath(path))
    with final.open("wb") as stream:
        stream.write(data)
        receipt = _writer_receipt(stream, final)
    if receipt["sha256"] != _sha256_bytes(data):
        raise OSError("direct write changed")
    record = (json.dumps(receipt) + "\n").encode()
    if os.write(fd, record) != len(record):
        raise OSError("short write receipt")


def _normalise(path: str) -> str:
    return os.path.normpath(path)


def _canonical(path: str) -> str:
    """The canonical identity of a resource (the same key the registry uses).

    R17-FIX (R16-EVAL §6-1 第 2 条「首次使用须显式授权或只接收自产」) —
    the accepted-version list is keyed by the **canonical** path, so the
    lookup here must build the same key: absolute, symlink-resolved and
    case-folded.
    """
    try:
        text = os.path.abspath(os.path.expanduser(str(path or "")))
        return os.path.normcase(os.path.normpath(os.path.realpath(text)))
    except OSError:  # pragma: no cover - defensive
        return os.path.normcase(os.path.normpath(str(path or "")))


#: R17-FIX (R16-EVAL §1a「9735 门禁误拒：24 个缓存文件被误判
#: observe_mismatch」) — **受管交付范围**（一个定义，处处使用）。
#:
#: 一个目录资源交付的是**受管文件**：源码、配置、文档。那些不是受管
#: 文件的字节码缓存和备份文件不属于交付物：
#:
#: * ``__pycache__/`` —— 解释器的字节码缓存；
#: * ``.pyc`` / ``.pyo`` —— 生成的字节码；
#: * ``*.bak-*`` —— 约定的备份文件（上一轮改测试时留下的旧版本）。
#:
#: 这个范围被**快照、冻结、发布、观察和恢复**共用：它们看到的是同一
#: 个受管文件清单。**只**在观察一侧过滤是不够的（那样发布时仍会把
#: 缓存当成交付物），**全局忽略未知文件**也不行（受管文件增删改仍要
#: 拒）。
MANAGED_EXCLUDED_DIRS = frozenset({"__pycache__"})
MANAGED_EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})
MANAGED_EXCLUDED_NAME_MARKERS = (".bak-",)


def is_managed_rel(rel: str) -> bool:
    """Is this relative path part of the **managed delivery scope**?

    The path is relative to the root of the directory resource (the
    separator is ``/`` or the platform one).  Everything that is not
    managed is a build artefact or a backup copy — never signed into
    the delivery manifest or published. Bypass monitoring still sees it.
    """
    text = str(rel or "").replace("\\", "/")
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts:
        return False
    for part in parts[:-1]:
        if part in MANAGED_EXCLUDED_DIRS:
            return False
    name = parts[-1]
    if name in MANAGED_EXCLUDED_DIRS:
        return False
    if name.endswith(tuple(MANAGED_EXCLUDED_SUFFIXES)):
        return False
    if any(marker in name for marker in MANAGED_EXCLUDED_NAME_MARKERS):
        return False
    return True


def _real_key(path: str) -> str:
    """The key of a resource for the mutual exclusion.

    ``realpath`` so that two spellings of the same file (a symlink and
    its target) compete for the same lock.
    """
    try:
        return os.path.normpath(os.path.realpath(path))
    except OSError:  # pragma: no cover - defensive
        return os.path.normpath(path)


def _is_under(child: str, parent: str) -> bool:
    """True when ``child`` is ``parent`` itself or lies inside it."""
    child_n = _normalise(child)
    parent_n = _normalise(parent)
    if child_n == parent_n:
        return True
    return child_n.startswith(parent_n.rstrip("/") + "/")


def paths_overlap(left: str, right: str) -> bool:
    """True when two resource keys must not be written at the same time.

    Two keys overlap when they are the same path **or** when one of them
    is a parent directory of the other one.  A card that writes
    ``/srv/app`` (a directory) and a card that writes
    ``/srv/app/report.json`` (a file inside it) touch the same bytes of
    the production tree, therefore they must be mutually exclusive — the
    directory publish of the first card would overwrite the file of the
    second one (R6-FIX · M5).
    """
    if not left or not right:
        return False
    return _is_under(left, right) or _is_under(right, left)


def parse_acceptance_path(acceptance: str | None) -> str | None:
    """The path part of an acceptance string (``path::criteria``)."""
    if not acceptance:
        return None
    raw = str(acceptance).strip()
    if not raw:
        return None
    path = raw.split("::")[0].strip()
    return path or None


@dataclass(frozen=True)
class Target:
    """One file (or directory) the attempt is allowed to write."""

    literal: str
    """The path as the card wrote it (relative or absolute)."""

    relative: bool
    """True when the card wrote a relative path."""

    final: str
    """The absolute path of the final target."""

    key: str
    """The normalised path used for the mutual exclusion."""

    staged: str
    """The absolute path of the staged copy inside the isolation area."""

    declared: bool = False
    """True when the card declared the path in 【可写路径】."""

    scope: bool = False
    """True when the target is a directory that *contains* other targets."""

    def to_dict(self) -> dict:
        return {
            "literal": self.literal,
            "final": self.final,
            "key": self.key,
            "staged": self.staged,
            "declared": self.declared,
            "scope": self.scope,
        }


@dataclass(frozen=True)
class WriteSet:
    """The resources one attempt may write."""

    targets: tuple[Target, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.targets

    def keys(self) -> tuple[str, ...]:
        """The lock keys of the mutual exclusion.

        Every target contributes its own key; a target that lies inside a
        *scope* (a declared directory) contributes the key of that scope
        as well — two different reports that write into the same
        production directory therefore compete for the same lock.
        """
        out: list[str] = []
        for target in self.targets:
            if target.key not in out:
                out.append(target.key)
        for scope in self.targets:
            if not scope.scope:
                continue
            for target in self.targets:
                if target.key == scope.key:
                    continue
                if _is_under(target.final, scope.final) and scope.key not in out:
                    out.append(scope.key)
        return tuple(out)

    def describe(self) -> list[dict]:
        return [target.to_dict() for target in self.targets]


def staged_path_for(
    attempt_dir: str | os.PathLike[str],
    literal: str,
    final: str,
    relative: bool,
) -> str:
    """Where the staged copy of one final target lives.

    A **relative** path keeps its shape: ``out.md`` is staged as
    ``<attempt dir>/out.md``, which is also where the body lands when it
    writes the relative path (the working directory of the body *is* the
    isolation area).  An **absolute** path is mirrored below
    ``<attempt dir>/_stage`` so that two different absolute paths never
    collide.
    """
    attempt = Path(attempt_dir)
    if relative:
        staged = attempt / literal
        reserved = {STAGE_DIRNAME, CONTROL_DIRNAME, ".claim"}
        parts = Path(literal).parts
        unsafe = (
            ".." in parts
            or bool(parts and parts[0] in reserved)
            or not _is_under(_normalise(str(staged)), _normalise(str(attempt)))
        )
        if not unsafe:
            return str(staged)
        # a relative path that escapes the working directory (``../x``)
        # or points at a control file (``.claim``, ``_control/...``)
        # must not escape the isolation area (R7-FIX · M3)
        return str(attempt / STAGE_DIRNAME / "escape" / _sha256_text(final)[:16] / Path(final).name)
    return str(attempt / STAGE_DIRNAME / str(final).lstrip("/"))


def build_write_set(
    card,
    workdir: str | os.PathLike[str] | None,
) -> WriteSet:
    """The resources one card may write.

    The set is built from three sources:

    * the **acceptance artefact** — the file the card must produce;
    * the paths the card declares in 【可写路径】 (the production files
      and directories the task may touch);
    * the ``needs_api`` entries that are absolute paths (the artefacts
      the API is supposed to write).

    Relative paths are resolved against the working directory of the
    dispatch — the same rule the acceptance uses.
    """
    base = str(Path(workdir).expanduser()) if workdir else str(Path.cwd())

    entries: list[tuple[str, bool]] = []
    acceptance_path = parse_acceptance_path(getattr(card, "acceptance", None))
    if acceptance_path:
        entries.append((acceptance_path, False))
    for item in getattr(card, "writable_paths", []) or []:
        token = str(item).strip()
        if token and _is_path_token(token):
            entries.append((token, True))
    for item in getattr(card, "needs_api", []) or []:
        token = str(item).strip()
        if token.startswith("/") and _is_path_token(token):
            entries.append((token, True))

    # R9-FIX (§3.1) — deduplicate by the **normalized canonical final
    # path**, not by the spelling of the card.  Two entries that resolve
    # to the same resource (a symlink, ``./x`` and ``x``, or a file that
    # is also listed as a writable path) are one single target; a path
    # that is declared anywhere keeps ``declared=True``.
    merged: dict[str, tuple[str, str, bool, bool]] = {}
    order: list[str] = []
    for literal, declared in entries:
        relative = not os.path.isabs(literal)
        final = _normalise(literal if not relative else os.path.join(base, literal))
        key = _real_key(final)
        if key not in merged:
            merged[key] = (final, literal, declared, relative)
            order.append(key)
            continue
        old_final, old_literal, old_declared, old_relative = merged[key]
        merged[key] = (
            old_final,
            old_literal,
            bool(old_declared or declared),
            bool(old_relative and relative),
        )
    targets: list[Target] = []
    for key in order:
        final, literal, declared, relative = merged[key]
        targets.append(
            Target(
                literal=literal,
                relative=relative,
                final=final,
                key=key,
                staged="",  # filled in below (the attempt dir is needed)
                declared=bool(declared),
                scope=False,
            )
        )

    # A declared path that contains another target is a *scope*: two
    # reports that write into the same production directory must not run
    # at the same time.
    scoped: list[Target] = []
    for target in targets:
        scope = target.declared and os.path.isdir(target.final)
        if not scope:
            for other in targets:
                if other is target:
                    continue
                if other.declared and _is_under(other.final, target.final) and other.final != target.final:
                    scope = True
                    break
        scoped.append(
            Target(
                literal=target.literal,
                relative=target.relative,
                final=target.final,
                key=target.key,
                staged=target.staged,
                declared=target.declared,
                scope=scope,
            )
        )
    return WriteSet(targets=tuple(scoped))


class _UnprovenBaseline(Exception):
    """R14-FIX-B (§5-1) — 现物的来源无法证明。

    触发条件：一个 final 的现物字节**既没有**被信任的基线（最近已接受
    版本 / 快照），**也没有**被这一批自己产出。这种现物既不能 seed，
    也不能签进这一代的清单：整批冻结（一个字节都不切）。
    """

    def __init__(self, final: str, reason: str) -> None:
        super().__init__(f"unproven_baseline:{final}:{reason}")
        self.final = final
        self.reason = reason

    def as_error(self) -> dict:
        return {
            "final": self.final,
            "error": "unproven_baseline",
            "reason": self.reason,
        }


class _SeedUnverified(Exception):
    """R15-FIX (R14-EVAL §6-1) — 快照里那份**已验证的副本**不可用。

    触发条件：快照记下了这个 final 的摘要，却没有留下可读的副本，或
    副本的摘要与快照对不上。这时 seed **不发生**：body 读到的必须是
    一份被证明过的字节，不能是一份来路不明的现物。
    """


class Isolation:
    """The isolation area of one attempt and its commit endpoint."""

    def __init__(self, attempt_dir: str | os.PathLike[str]) -> None:
        self.attempt_dir = Path(attempt_dir)
        #: R6-FIX — the **output** of the attempt (the staged copies the
        #: body writes) and the **control** files of the attempt (the
        #: snapshot, the evidence of a rejected write) live in two
        #: different directories: a control file can never be mistaken
        #: for an output and published as one.
        self.stage_root = self.attempt_dir / STAGE_DIRNAME
        self.control_root = self.attempt_dir / CONTROL_DIRNAME
        self.snapshot_root = self.control_root / SNAPSHOT_DIRNAME
        self.reject_root = self.control_root / REJECT_DIRNAME
        self.frozen_root = self.control_root / FROZEN_DIRNAME
        #: The errors of the last publish (a write that failed).
        self.publish_errors: list[dict] = []
        #: The errors of the last seed (a copy that failed).
        self.seed_errors: list[dict] = []
        #: R14-FIX-B (§5-1) — the errors of the last **snapshot**: a final
        #: target whose state could not be read.  A snapshot that cannot be
        #: read is **not** an empty file: the state of that target is
        #: unknown, and an unknown state is never a baseline.
        self.snapshot_errors: list[dict] = []
        #: R14-FIX-B (§5-1) — the finals whose live bytes were **not**
        #: seeded because their provenance could not be proven.  Their
        #: live bytes must never enter a published manifest.
        self.seed_skipped: list[dict] = []
        #: R7-FIX (M4) — the immutable manifest of what was actually
        #: published (final path -> {"kind", "sha256"/"files"}).  The
        #: observation after the publish compares the live target with this
        #: manifest, never with the mutable staged copy.
        self.published_manifest: dict[str, dict] = {}
        self.seed_marks: dict[str, int] = {}
        #: R8 — errors of freezing the accepted bytes.
        self.freeze_errors: list[dict] = []
        #: R8 — journals recovered by the last publish.
        self.recovered_journals: list[dict] = []
        #: R11-FIX (§3.4) — the digests this commit endpoint published.  A
        #: generic restore must never undo the bytes of a batch that this
        #: attempt already committed: the recovery of one failure may not
        #: be undone by the next failure (B/F).
        self._published_digests: dict[str, str] = {}
        #: R11-FIX (§3.4) — the per-file digests of the published directory
        #: targets (final directory → {relative path: sha256}).
        self._published_files: dict[str, dict[str, str]] = {}
        # None = standalone diagnostic API. Dispatch always starts a fresh,
        # initially empty receipt set. Only receipts can confer write-back rights.
        self._body_writes: dict[str, dict] | None = None
        # R28-FIX — shape of the execution body.  A CLIRunner subprocess
        # cannot emit writer receipts (the FOREMAN_WRITE_RECEIPT_FD channel
        # has no emitter in the harness), so its _body_writes stays empty.
        self._subprocess_body: bool = False
        self._direct_manifest: dict[str, dict] = {}

    @contextmanager
    def capture_writes(self, write_set: WriteSet, *, subprocess_body: bool):
        """Witness only the current runner invocation, never the collection window.

        Embedded Python runners need no change to their file API: c_return
        identifies the actual stream on this thread after a successful write.
        No process-wide open hook, no inference from an open-for-write alone.
        Unsupported writers must stage or send a receipt via the CLI channel.
        """
        self._body_writes = {}
        self._subprocess_body = bool(subprocess_body)
        if write_set.empty:
            yield None
            return
        if subprocess_body:
            with tempfile.TemporaryFile() as channel:
                yield channel.fileno()
                channel.seek(0)
                try:
                    raw = channel.read(4 * 1024 * 1024 + 1)
                    if len(raw) > 4 * 1024 * 1024:
                        return
                    receipts = [json.loads(row) for row in raw.splitlines()]
                    self._body_writes = {r["path"]: r for r in receipts}
                except (KeyError, TypeError, ValueError, RecursionError):
                    self._body_writes = {}
            return

        files = {t.final for t in write_set.targets if not t.scope}
        roots = tuple(t.final.rstrip(os.sep) + os.sep for t in write_set.targets if t.scope)
        previous = sys.getprofile()
        if previous is not None and not callable(previous):
            yield None  # do not disturb a native profiler
            return

        positions = {}

        def witness(frame, event, method):
            if previous is not None:
                previous(frame, event, method)
            if event not in ("c_call", "c_return", "c_exception") or method.__name__ != "write":
                return
            stream = method.__self__
            if not isinstance(stream, (io.TextIOWrapper, io.BufferedWriter, io.BufferedRandom, io.FileIO)):
                return
            try:
                if event == "c_call":
                    name = os.path.abspath(os.fsdecode(stream.name))
                    if name in files or name.startswith(roots):
                        self._body_writes.pop(name, None)
                        positions[id(stream)] = (name, stream.tell())
                    return
                started = positions.pop(id(stream), None)
                if started and event == "c_return" and stream.tell() > started[1]:
                    name = started[0]
                    self._body_writes[name] = _writer_receipt(stream, Path(name))
            except (OSError, TypeError, ValueError, AttributeError):
                pass  # no stable, named descriptor: no receipt

        sys.setprofile(witness)
        try:
            yield None
        finally:
            sys.setprofile(previous)

    def witnessed(self, final: str, digest: str, identity: dict | None) -> bool:
        """Strict r25 writer receipt.  Never inferred from a basis or stat."""
        receipt = (self._body_writes or {}).get(final)
        return bool(identity and digest and receipt and receipt.get("sha256") == digest
                    and receipt.get("stat") == identity)

    def _cli_body_no_receipt_channel(self) -> bool:
        """R28-FIX — a subprocess CLI body whose receipt channel was silent.

        The FOREMAN_WRITE_RECEIPT_FD channel has no emitter in the CLI
        harness, so ``_body_writes`` is exactly ``{}`` for every external
        CLI dispatch.  An embedded Python body (r25 profiler receipts) and
        a CLI body that really did emit receipts are *not* this shape.
        """
        return bool(self._subprocess_body and self._body_writes == {})

    def _strict_basis(self, final: str, basis: dict) -> bool:
        """The r25 witness applied to a collected direct-write basis."""
        if basis.get("target_kind") == "file":
            return self.witnessed(final, basis.get("live_sha256"), basis.get("stat"))
        return self._owns_change({
            "kind": "dir_written", "final": final, "files": basis.get("live_files"),
            "stats": basis.get("file_stats"), "removed": basis.get("removed"),
        })

    @staticmethod
    def _cli_basis_evidence(basis: dict) -> bool:
        """R28-FIX — positive evidence replacing the missing CLI receipts.

        Only the r24-08/r24-09 four-factor evidence qualifies: declared
        high-risk permission, readable snapshot with a delta, in-window
        stat credential, and (for a file) staged bytes equal to the live
        bytes; for a directory every changed item's own digest, snapshot
        delta and stat credential.  A basis that fails any factor never
        reaches the commit endpoint's ``direct_writes`` map.
        """
        if not isinstance(basis, dict):
            return False
        if not (
            basis.get("permission_basis") == "declared_high_risk"
            and basis.get("declared") is True
            and basis.get("permission_declared") is True
            and basis.get("scope") == "system"
            and basis.get("permission") == "danger-full-access"
            and basis.get("snapshot_readable") is True
        ):
            return False
        start, end = basis.get("window_start"), basis.get("window_end")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            return False
        lo, hi = float(start) - 2.0, float(end) + 2.0
        if basis.get("target_kind") == "file":
            stat = basis.get("stat")
            if (not isinstance(stat, dict) or stat.get("mtime_ns") is None
                    or not isinstance(basis.get("live_sha256"), str)
                    or basis.get("live_sha256") == basis.get("snapshot_sha256")):
                return False
            if basis.get("staged_bytes_match") is False:
                return False
            moment = int(stat["mtime_ns"]) / 1_000_000_000.0
            return (lo <= moment <= hi
                    and basis.get("mtime_ns") == stat.get("mtime_ns"))
        if basis.get("target_kind") != "dir":
            return False
        files = basis.get("live_files")
        stats = basis.get("file_stats")
        snapshot_files = basis.get("snapshot_files")
        if (not isinstance(files, dict) or not files or not isinstance(stats, dict)
                or not isinstance(snapshot_files, dict) or basis.get("removed")):
            return False
        if set(stats) != set(files) or any(not is_managed_rel(rel) for rel in files):
            return False
        if basis.get("mtime_ns") is None:
            return False
        for rel, digest in files.items():
            stat = stats.get(rel)
            if not isinstance(stat, dict) or stat.get("mtime_ns") is None:
                return False
            if snapshot_files.get(rel) == digest:
                return False  # no snapshot delta: external bytes, not ours
            if not (lo <= int(stat["mtime_ns"]) / 1_000_000_000.0 <= hi):
                return False
        return True

    def witnessed_basis(self, final: str, basis: dict) -> bool:
        """R28-FIX — strict witness, or CLI no-receipt positive evidence.

        Embedded Python bodies keep the r25 strict witness unchanged.  A
        subprocess CLI body has no receipt emitter, so its empty receipt set
        must not erase the four-factor evidence that the collection endpoint
        already proved; that evidence is re-checked here under the lock.
        """
        if self._strict_basis(final, basis):
            return True
        return self._cli_body_no_receipt_channel() and self._cli_basis_evidence(basis)

    def attribution_basis_for(self, final: str, basis: dict) -> str:
        """Which kind of author evidence admitted one direct candidate."""
        if self._strict_basis(final, basis):
            return "writer_receipt"
        if self._cli_body_no_receipt_channel() and self._cli_basis_evidence(basis):
            return "cli_body_no_receipt_channel"
        return "unproven"

    def _owns_change(self, change: dict) -> bool:
        final = change["final"]
        if change.get("kind") == "written":
            return self.witnessed(final, change.get("sha256"), change.get("stat"))
        files = change.get("files") or {}
        stats = change.get("stats") or {}
        return bool(change.get("kind") == "dir_written" and not change.get("removed")
                    and files and files.keys() == stats.keys() and all(
                        is_managed_rel(rel) and self.witnessed(
                            os.path.join(final, rel), sha, stats[rel]
                        ) for rel, sha in files.items()
                    ))

    # ------------------------------------------------------------------
    # the staged copies
    # ------------------------------------------------------------------
    def bind(self, write_set: WriteSet) -> WriteSet:
        """Fill in the staged path of every target of the set."""
        bound: list[Target] = []
        for target in write_set.targets:
            bound.append(
                Target(
                    literal=target.literal,
                    relative=target.relative,
                    final=target.final,
                    key=target.key,
                    staged=staged_path_for(
                        self.attempt_dir, target.literal, target.final, target.relative
                    ),
                    declared=target.declared,
                    scope=target.scope,
                )
            )
        return WriteSet(targets=tuple(bound))

    def rewrite(self, text: str, write_set: WriteSet) -> str:
        """Point the card text at the staged copies.

        * an **absolute** path of the write set is replaced everywhere it
          occurs — the body that follows the card writes into the
          isolation area;
        * a **relative** path is only replaced inside the acceptance
          line, so the body gets the absolute staged path while the rest
          of the prose stays untouched.
        """
        out = text or ""
        # --- absolute targets: one single pass over the original text ---
        # The staged path contains the final path as a substring, so a
        # per-target ``str.replace`` would rewrite its own result (a path
        # of paths).  One alternation over all literals replaces every
        # occurrence exactly once.
        literals: dict[str, str] = {}
        for target in sorted(write_set.targets, key=lambda item: -len(item.final)):
            if target.relative or not target.staged:
                continue
            for literal in (target.final, target.literal):
                if literal and literal not in literals:
                    literals[literal] = target.staged
        if literals:
            pattern = re.compile(
                "|".join(
                    re.escape(literal)
                    for literal in sorted(literals, key=len, reverse=True)
                )
            )
            out = pattern.sub(lambda match: literals[match.group(0)], out)
        # --- relative targets: inside their own acceptance line only ---
        for target in write_set.targets:
            if target.relative and target.staged:
                out = self._rewrite_relative(out, target)
        return out

    def rewrite_acceptance(
        self, acceptance: str | None, write_set: WriteSet
    ) -> str | None:
        """Point the acceptance at the staged copy of the artefact.

        The acceptance of an attempt is checked against the artefact of
        **this** attempt (the staged copy in the isolation area): a stale
        file that the body never produced can never satisfy a criterion.
        """
        if not acceptance:
            return acceptance
        literal = parse_acceptance_path(acceptance)
        if not literal:
            return acceptance
        for target in write_set.targets:
            if target.literal != literal and target.final != literal:
                continue
            if not target.staged:
                break
            head, sep, tail = acceptance.partition("::")
            return target.staged + (sep + tail if sep else "")
        return acceptance

    @staticmethod
    def _rewrite_relative(text: str, target: Target) -> str:
        """Replace a relative acceptance path inside its own line."""
        lines = text.split("\n")
        for index, line in enumerate(lines):
            if "验收" not in line and "acceptance" not in line.lower():
                continue
            if target.literal not in line:
                continue
            lines[index] = line.replace(target.literal, target.staged, 1)
            break
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # the snapshot (detection of a write that bypassed the isolation)
    # ------------------------------------------------------------------
    @staticmethod
    def _stat_fields(path: Path) -> dict | None:
        """R8 — a cheap ownership credential captured at detection time."""
        try:
            stat = path.stat()
        except OSError:
            return None
        return _identity(stat)

    @staticmethod
    def _explicit_files(write_set: WriteSet) -> set[str]:
        """All target paths of a write set (kept for compatibility)."""
        return {_normalise(target.final) for target in write_set.targets}

    @staticmethod
    def _excluded_for(write_set: WriteSet, target: Target) -> set[str]:
        """R9-FIX (§3.1) — the paths a directory target must not copy.

        A directory target must never seed, freeze or publish another
        target that lives inside it (the acceptance file, a writable
        file, or a nested declared directory): that target has its own
        accepted bytes and its own write barrier.  The recursive
        exclusion also removes a stale acceptance artefact that happens
        to live inside the declared directory.
        """
        out: set[str] = set()
        own = _normalise(target.final)
        for other in write_set.targets:
            other_final = _normalise(other.final)
            if other_final == own:
                continue
            if _is_under(other_final, own):
                out.add(other_final)
        return out

    @staticmethod
    def _tree_manifest(
        root: Path,
        *,
        final_root: str | None = None,
        excluded: set[str] | None = None,
        monitor: bool = False,
    ) -> dict[str, str]:
        """Monitoring sees backups and caches too; only delivery filters them."""
        manifest: dict[str, str] = {}
        if not root.is_dir():
            return manifest
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = str(path.relative_to(root))
            if not monitor and not is_managed_rel(rel):
                continue
            if excluded and final_root is not None:
                final_path = _normalise(os.path.join(final_root, rel))
                if any(
                    final_path == item or _is_under(final_path, item)
                    for item in excluded
                ):
                    continue
            try:
                manifest[rel] = _sha256_bytes(path.read_bytes())
            except OSError:
                manifest[rel] = "<unreadable>"
        return manifest

    def snapshot(self, write_set: WriteSet) -> dict[str, dict]:
        """The state of every final target **before** the body runs.

        R7-FIX (M3) — declared directories (``scope``) are snapshotted
        too.  The old code skipped them, so a body that wrote directly
        into a declared directory could neither be detected nor rolled
        back, and a directory write was seeded from nothing.
        """
        snapshot: dict[str, dict] = {}
        for target in write_set.targets:
            final = Path(target.final)
            excluded = self._excluded_for(write_set, target)
            if final.is_dir() or target.scope:
                entry: dict = {
                    "exists": final.is_dir(),
                    "kind": "dir",
                    "sha256": None,
                    "size": None,
                    "copy": None,
                    "manifest": {},
                }
                monitored = self._tree_manifest(
                    final, final_root=target.final, excluded=excluded, monitor=True
                )
                entry["monitored"] = monitored
                manifest = {k: v for k, v in monitored.items() if is_managed_rel(k)}
                entry["manifest"] = manifest
                if final.is_dir():
                    copy_root = self.snapshot_root / (
                        "dir-" + _sha256_text(target.final)[:16]
                    )
                    try:
                        if copy_root.exists():
                            shutil.rmtree(copy_root)
                        copy_root.mkdir(parents=True, exist_ok=True)
                        for rel in manifest:
                            src = final / rel
                            dst = copy_root / rel
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_bytes(src.read_bytes())
                        entry["copy"] = str(copy_root)
                    except OSError:
                        entry["copy"] = None
                snapshot[target.final] = entry
                continue
            entry = {
                "exists": False,
                "kind": "file",
                "sha256": None,
                "size": None,
                "copy": None,
                "manifest": {},
            }
            if final.is_file():
                try:
                    data = final.read_bytes()
                except OSError as exc:
                    # R14-FIX-B (§5-1) — 快照失败即停：读不到的 target
                    # **不是**「空文件」。旧代码把 OSError 吞掉、拿 b""
                    # 冒充快照，于是「刚创建的文件」被判成窗内越权写，
                    # 而「读错」又被当成「他人在窗外写」。读不到的
                    # 状态是**未知**：未知的状态永远不能当基线，
                    # 也不能 seed、不能进清单、不能被覆盖。
                    entry["read_error"] = str(exc)
                    self.snapshot_errors.append(
                        {
                            "final": target.final,
                            "error": "snapshot_unreadable",
                            "detail": str(exc),
                        }
                    )
                    snapshot[target.final] = entry
                    continue
                entry["exists"] = True
                entry["sha256"] = _sha256_bytes(data)
                entry["size"] = len(data)
                copy = self.snapshot_root / _sha256_text(target.final)[:16]
                try:
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    copy.write_bytes(data)
                    entry["copy"] = str(copy)
                except OSError:
                    entry["copy"] = None
            snapshot[target.final] = entry
        return snapshot

    def detect_changes(
        self, write_set: WriteSet, snapshot: dict[str, dict]
    ) -> list[dict]:
        """The final targets the body changed behind the isolation."""
        changed: list[dict] = []
        for target in write_set.targets:
            entry = snapshot.get(target.final)
            if entry is None:
                continue
            final = Path(target.final)
            if entry.get("kind") == "dir":
                if not final.exists():
                    if entry.get("exists"):
                        changed.append(
                            {
                                "final": target.final,
                                "kind": "dir_removed",
                                "sha256": None,
                                "size": None,
                                "files": {},
                                "removed": list(entry.get("manifest") or {}),
                                "previous_sha256": None,
                                # R11-FIX (§3.4) — a removal carries the
                                # inode of the parent directory as its
                                # credential: only the directory that still
                                # holds the same inode proves that nobody
                                # else touched it since the detection.
                                "parent_stat": self._stat_fields(final.parent),
                            "owned": False,
                                }
                        )
                    continue
                if not final.is_dir():
                    changed.append(
                        {
                            "final": target.final,
                            "kind": "dir_replaced",
                            "sha256": None,
                            "size": None,
                            "files": {},
                            "removed": [],
                            "previous_sha256": None,
                            "owned": False,
                        }
                    )
                    continue
                old = entry.get("monitored", entry.get("manifest")) or {}
                excluded = self._excluded_for(write_set, target)
                current = self._tree_manifest(
                    final, final_root=target.final, excluded=excluded, monitor=True
                )
                if current != old:
                    files = {
                        rel: digest
                        for rel, digest in current.items()
                        if old.get(rel) != digest
                    }
                    removed = [rel for rel in old if rel not in current]
                    stats = {
                        rel: self._stat_fields(final / rel)
                        for rel in files
                    }
                    changed.append(
                        {
                            "final": target.final,
                            "kind": "dir_written",
                            "sha256": None,
                            "size": None,
                            "files": files,
                            "removed": removed,
                            "previous_sha256": None,
                            "owned": False,
                            "stats": stats,
                        }
                    )
                continue
            if not final.exists():
                if entry.get("exists"):
                    changed.append(
                        {
                            "final": target.final,
                            "kind": "removed",
                            "sha256": None,
                            "size": None,
                            "previous_sha256": entry.get("sha256"),
                            # R11-FIX (§3.4) — the credential of a removal.
                            "parent_stat": self._stat_fields(final.parent),
                        "owned": False,
                        }
                    )
                continue
            if not final.is_file():
                changed.append(
                    {
                        "final": target.final,
                        "kind": "written",
                        "sha256": None,
                        "size": None,
                        "previous_sha256": entry.get("sha256"),
                        "owned": False,
                    }
                )
                continue
            try:
                data = final.read_bytes()
            except OSError:
                changed.append(
                    {
                        "final": target.final,
                        "kind": "unreadable",
                        "sha256": None,
                        "size": None,
                        "previous_sha256": entry.get("sha256"),
                        "owned": False,
                    }
                )
                continue
            digest = _sha256_bytes(data)
            if digest != entry.get("sha256"):
                changed.append(
                    {
                        "final": target.final,
                        "kind": "written",
                        "sha256": digest,
                        "size": len(data),
                        "previous_sha256": entry.get("sha256"),
                        "owned": False,
                        "stat": self._stat_fields(final),
                        "owned": False,
                    }
                )
        return changed

    # ------------------------------------------------------------------
    # R13-FIX — the attribution of a detected change
    # ------------------------------------------------------------------
    def classify_changes(
        self,
        changes: Iterable[dict],
        *,
        window: tuple[float, float] | None = None,
        authoritative: dict[str, Any] | None = None,
        snapshot: dict[str, dict] | None = None,
        body_digests: Iterable[str] | None = None,
        tolerance_s: float = 2.0,
        direct_writes: dict[str, dict] | None = None,
    ) -> list[dict]:
        """R14-FIX-B (§5-1) — classify a detected change **before** the switch.

        A change of a final target is not automatically a violation of
        the isolation: it can also be the work of *another* writer (an
        external process, a parallel generation, an operator).  The
        commit endpoint therefore sorts every detected change into one
        of six classes **before** it touches the final. In dispatch both
        positive classes additionally require the execution's original
        per-item writer receipts; an arbitrary digest match cannot grant
        authorship or rollback rights:

        ``confirmed_violation``
            the change carries **positive evidence** that it is the
            work of this attempt: the live bytes are bytes this attempt
            produced (they are among the digests the body staged).  Only
            this class may be blamed on the body.
        ``unattributed``
            the target changed, but nothing proves **who** changed it.
            The mtime is a clue, not an authorship: a timestamp inside
            the execution window is *not* a proof.  This class stops the
            commit without touching the final and without accusing the
            body.
        ``external_conflict``
            the change is provably **not** the body's: the live bytes
            are a published version of this task, or the target was
            touched outside the execution window.
        ``read_error``
            the final could not be read — nothing can be said about it.
        ``unknown``
            nothing can be said: no execution window, no timestamp, no
            published version to compare with.
        ``authorized_direct_write``
            the write bypassed the isolation but landed on a final that the
            card explicitly authorised (declared writable path under an
            explicitly declared high-risk permission), the snapshot proves
            the difference, and the stat credential puts the write inside this
            attempt's execution window.  A file also matches the accepted
            artefact bytes; a directory revalidates every changed item's live
            digest, snapshot delta and own in-window stat under the task lock.
            It is attributed, but it is **not** a ``confirmed_violation``: the
            commit endpoint adopts the bytes without overwriting the final.

        ``direct_writes`` maps a final to the evidence that authorises this
        class.  Without it the behaviour is exactly the old one: a write
        behind the isolation with no positive evidence stays ``unattributed``.
        R26-FIX: the four-factor authorisation is checked **before** the
        ``body_bytes_in_final`` positive evidence, so a declared acceptance
        artefact written straight to its final is not misclassified as a
        ``confirmed_violation`` just because the body also staged those bytes.
        A missing factor falls through to the old classes unchanged.

        The important classes are ``unattributed`` and ``unknown``: the
        commit endpoint must not guess.  A change it cannot attribute is
        a conflict, never a violation — it may neither be blamed on the
        body nor be overwritten (F: 不得覆盖他人字节).

        Args:
            changes: the detected changes (``detect_changes``).
            window: ``(start, end)`` of the execution window of this
                attempt, as POSIX timestamps.
            authoritative: the published versions of the task
                (final → sha256 for files, final → manifest for dirs).
            snapshot: the state of the finals before the body ran.
            body_digests: the digests this attempt produced in the
                stage — the only positive evidence of authorship.
            tolerance_s: the slack around the window (a filesystem
                timestamp is not exact).

        Returns:
            One record per change: ``final``, ``kind``, ``class``,
            ``reason`` and the ``evidence`` the class was derived from.
        """
        auth = dict(authoritative or {})
        snap = dict(snapshot or {})
        body_set = {str(item) for item in (body_digests or []) if item}
        direct_map = dict(direct_writes or {})
        classified: list[dict] = []
        for change in changes or []:
            final = str(change.get("final") or "")
            kind = str(change.get("kind") or "")
            digest = change.get("sha256")
            entry = snap.get(final) if isinstance(snap.get(final), dict) else {}
            mtime_ns, source = self._change_mtime(change)
            live_digests = self._change_digests(change)
            evidence: dict[str, Any] = {
                "final": final,
                "kind": kind,
                "live_sha256": digest,
                "snapshot_sha256": entry.get("sha256"),
                "authoritative_sha256": None,
                "mtime_ns": mtime_ns,
                "mtime_source": source,
                "window_start": None,
                "window_end": None,
                # R14-FIX-B (§5-1) — the mtime is a **clue**; it never
                # establishes the author.  The author is only named when
                # the live bytes are bytes this attempt produced.
                "mtime_is_only_a_clue": True,
                "attributed": False,
                "author": "unknown",
                "body_digest_match": bool(live_digests & body_set)
                if live_digests
                else False,
                # R28-FIX — the audit field says *which* author evidence
                # was used: a writer receipt, or a CLI body with no receipt
                # channel plus the four-factor positive evidence.
                "attribution_basis": "none",
            }
            published = auth.get(final)
            if isinstance(published, str):
                evidence["authoritative_sha256"] = published
            elif isinstance(published, dict):
                evidence["authoritative_sha256"] = {
                    str(k): v for k, v in published.items()
                }
            if window is not None:
                try:
                    evidence["window_start"] = float(window[0])
                    evidence["window_end"] = float(window[1])
                except (TypeError, ValueError, IndexError):
                    evidence["window_start"] = None
                    evidence["window_end"] = None

            # Standalone classification can still evaluate supplied stage
            # evidence, but cannot confer a write capability. In dispatch a
            # digest collision (including an aux) never substitutes for the
            # actual writer's file receipt.
            witnessed = self._owns_change(change)
            # R28-FIX — a subprocess CLI body has no writer receipts.  Its
            # declared direct write is attributable only on positive
            # evidence: the four-factor basis revalidated under the lock,
            # a green acceptance, and (for a file) stage bytes == live
            # bytes.  A directory uses the r24-08 per-item evidence
            # instead of a digest match.  External bytes (stage mismatch,
            # out-of-window stat, no snapshot delta) never qualify.
            cli_fallback = bool(
                self._cli_body_no_receipt_channel()
                and final in direct_map
                and direct_map[final].get("attribution_basis") == "cli_body_no_receipt_channel"
                and direct_map[final].get("acceptance_ok") is True
                and (kind != "written" or evidence["body_digest_match"] is True)
                and self._cli_basis_evidence(direct_map[final])
                and self._authorized_direct_write(
                    change, direct_map[final], evidence, tolerance_s
                )
            )
            attributable = witnessed or cli_fallback or (
                self._body_writes is None and live_digests and live_digests <= body_set
            )
            evidence["writer_verified"] = witnessed
            if witnessed:
                evidence["attribution_basis"] = "writer_receipt"
            elif cli_fallback:
                evidence["attribution_basis"] = "cli_body_no_receipt_channel"
            elif attributable:
                evidence["attribution_basis"] = "stage_digest_diagnostic"
            if kind in ("unreadable", "dir_removed"):
                klass, reason = "read_error", "final_unreadable"
            elif self._matches_published_version(change, published):
                klass, reason = "external_conflict", "published_version_present"
            elif attributable and final in direct_map and self._authorized_direct_write(
                change, direct_map[final], evidence, tolerance_s
            ):
                # R26-FIX — 分类优先级：已声明且四证齐全的验收件直写先判。
                # 执行体也可能在 stage 里产出过同样字节（body_digest_match），
                # 但那只是「作者可证」的正证之一，不能据此把卡面明确授权的
                # 直写抢先签成 confirmed_violation。四证由
                # _authorized_direct_write 逐项核过，缺一即落到下面的旧分类。
                # 它仍是绕过隔离，单独成类：提交端采纳现物字节，但绝不
                # 覆盖/回滚，也不签成 isolation_violation。
                klass, reason = "authorized_direct_write", "authorized_final_written_in_window"
                evidence["attributed"] = True
                evidence["author"] = "execution_body"
                evidence["direct_write_basis"] = dict(direct_map[final])
            elif attributable and live_digests and live_digests <= body_set:
                # R14-FIX-B (§5-1) — 正证：final 上的字节就是这一代
                # 执行体产出的字节 —— 隔离确实被绕过了，而且作者可证。
                klass, reason = "confirmed_violation", "body_bytes_in_final"
                evidence["attributed"] = True
                evidence["author"] = "execution_body"
            elif evidence["window_start"] is None:
                klass, reason = "unknown", "no_execution_window"
            elif mtime_ns is None:
                klass, reason = "unknown", "no_timestamp"
            else:
                moment = mtime_ns / 1_000_000_000.0
                start = float(evidence["window_start"]) - float(tolerance_s)
                end = float(evidence["window_end"]) + float(tolerance_s)
                if start <= moment <= end:
                    # R14-FIX-B (§5-1) — 窗内只说明「时间对得上」，
                    # 不说明「是谁写的」。没有正证就不指认执行体，
                    # 也不覆盖 final：这一类按冲突处理。
                    klass, reason = (
                        "unattributed",
                        "changed_in_execution_window_without_evidence",
                    )
                else:
                    klass, reason = (
                        "external_conflict",
                        "outside_execution_window",
                    )
            classified.append(
                {
                    "final": final,
                    "kind": kind,
                    "class": klass,
                    "reason": reason,
                    "evidence": evidence,
                }
            )
        return classified

    @staticmethod
    def _authorized_direct_write(
        change: dict, basis: dict, evidence: dict, tolerance_s: float
    ) -> bool:
        """R24-FIX — is this a *declared, attributed* direct write to a final?

        The class is deliberately narrower than ``unattributed``: mtime in
        the window is only one of four pieces of evidence.  Missing any one
        of them leaves the change in the old classes (conflict/violation),
        so no isolation constraint is relaxed.
        """
        kind = str(change.get("kind") or "")
        if kind not in ("written", "dir_written"):
            return False
        basis = basis or {}
        if not (basis.get("permission_basis") and basis.get("declared")):
            return False
        # R26-FIX — 权限依据必须在分类处也逐项可核，而不是只信收集端：
        # 无 permission_declared、scope 不是 system、权限不是显式声明的
        # danger-full-access，都不属于「已声明验收件直写」。
        if (
            basis.get("permission_declared") is not True
            or basis.get("scope") != "system"
            or basis.get("permission") != "danger-full-access"
        ):
            return False
        if basis.get("snapshot_readable") is not True:
            return False
        if kind == "written":
            if basis.get("acceptance_sha256") != change.get("sha256"):
                return False
            if not change.get("sha256") or not isinstance(change.get("stat"), dict):
                return False
            # A diagnostic caller may supply only stage evidence. Real
            # candidates always carry the full pre-acceptance identity.
            if evidence.get("writer_verified") or "live_sha256" in basis:
                if (basis.get("target_kind") != "file"
                        or basis.get("live_sha256") != change["sha256"]
                        or basis.get("stat") != change["stat"]
                        or basis.get("mtime_ns") != evidence.get("mtime_ns")):
                    return False
        else:
            files = change.get("files")
            stats = change.get("stats")
            snapshot_files = basis.get("snapshot_files")
            if not isinstance(files, dict) or not files:
                return False
            if basis.get("target_kind") != "dir" or basis.get("live_files") != files:
                return False
            # A deletion has no child stat of its own.  Never authorise it
            # using the mtime of another changed file in the same directory.
            if change.get("removed") or basis.get("removed"):
                return False
            if not isinstance(snapshot_files, dict) or any(
                snapshot_files.get(rel) == digest for rel, digest in files.items()
            ):
                return False
            if not isinstance(stats, dict) or basis.get("file_stats") != stats:
                return False
            if set(stats) != set(files) or any(
                not isinstance(stat, dict) or stat.get("mtime_ns") is None
                for stat in stats.values()
            ):
                return False
            if evidence.get("mtime_source") != "child_stats":
                return False
            start = evidence.get("window_start")
            end = evidence.get("window_end")
            if start is None or end is None:
                return False
            start_f = float(start) - float(tolerance_s)
            end_f = float(end) + float(tolerance_s)
            # Per-item verification: one current mtime cannot cover a stale
            # sibling.  This is also what makes child_stats an actual check,
            # rather than merely relabelling an unattributed directory delta.
            if any(
                not (
                    start_f
                    <= int(stat["mtime_ns"]) / 1_000_000_000.0
                    <= end_f
                )
                for stat in stats.values()
            ):
                return False
        start = evidence.get("window_start")
        end = evidence.get("window_end")
        mtime_ns = evidence.get("mtime_ns")
        if start is None or end is None or mtime_ns is None:
            return False
        moment = float(mtime_ns) / 1_000_000_000.0
        return (
            float(start) - float(tolerance_s)
            <= moment
            <= float(end) + float(tolerance_s)
        )

    @staticmethod
    def _change_digests(change: dict) -> set[str]:
        """The digests of the bytes that are live on the final target."""
        digests: set[str] = set()
        digest = change.get("sha256")
        if isinstance(digest, str) and digest:
            digests.add(digest)
        files = change.get("files")
        if isinstance(files, dict):
            for value in files.values():
                if isinstance(value, str) and value:
                    digests.add(value)
        return digests

    @staticmethod
    def _change_mtime(change: dict) -> tuple[int | None, str | None]:
        """The mtime that proves when a change was written."""
        stat = change.get("stat")
        if isinstance(stat, dict) and stat.get("mtime_ns") is not None:
            try:
                return int(stat["mtime_ns"]), "file_stat"
            except (TypeError, ValueError):
                pass
        parent = change.get("parent_stat")
        if isinstance(parent, dict) and parent.get("mtime_ns") is not None:
            try:
                return int(parent["mtime_ns"]), "parent_stat"
            except (TypeError, ValueError):
                pass
        stats = change.get("stats")
        if isinstance(stats, dict) and stats:
            stamps: list[int] = []
            for recorded in stats.values():
                if isinstance(recorded, dict) and recorded.get("mtime_ns") is not None:
                    try:
                        stamps.append(int(recorded["mtime_ns"]))
                    except (TypeError, ValueError):
                        continue
            if stamps:
                return max(stamps), "child_stats"
        return None, None

    @staticmethod
    def _matches_published_version(change: dict, published: Any) -> bool:
        """Do the live bytes match a published version of the task?

        A final that carries the bytes of the *published version* of the
        task was written by the commit endpoint itself — an external
        writer, not the execution body.
        """
        if published is None:
            return False
        kind = str(change.get("kind") or "")
        if isinstance(published, str):
            return kind == "written" and change.get("sha256") == published
        if isinstance(published, dict):
            stats = change.get("stats")
            files = change.get("files")
            if not isinstance(files, dict) or not files:
                return False
            for rel, digest in files.items():
                if not isinstance(digest, str):
                    return False
                if published.get(str(rel)) != digest:
                    return False
            if isinstance(stats, dict) and stats:
                return True
        return False

    # ------------------------------------------------------------------
    # the rollback (an unauthorised generation leaves nothing behind)
    # ------------------------------------------------------------------
    def _restore_file(self, copy: Path | None, final: Path, old_sha: str | None,
                      digest: str, identity: dict) -> str:
        """Compensate one witnessed write; never infer ownership of a deletion."""
        tmp = None
        try:
            if old_sha is not None:
                if copy is None:
                    return "skipped_unreadable"
                data = copy.read_bytes()
                if _sha256_bytes(data) != old_sha:
                    return "skipped_unverified_snapshot"
                with tempfile.NamedTemporaryFile(dir=final.parent, delete=False) as stream:
                    tmp = Path(stream.name)
                    stream.write(data)
            # The baseline copy and temporary write may be slow. Recheck
            # both halves of the original receipt *after* preparing them.
            if (final.is_symlink() or not final.is_file()
                    or _sha256_bytes(final.read_bytes()) != digest
                    or self._stat_fields(final) != identity):
                return "skipped_unknown_author"
            if tmp is None:
                final.unlink()
                return "removed"
            os.replace(tmp, final)
            tmp = None
            return "restored"
        except OSError:
            return "skipped_unreadable"
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def _credential_matches(self, change: dict) -> bool:
        final = Path(change["final"])
        stats = (change["stats"] if change["kind"] == "dir_written"
                 else {"": change["stat"]})
        return all(self._stat_fields(final / rel) == identity
                   for rel, identity in stats.items())

    @staticmethod
    def _switch_matches(identity: list, actual: dict | None) -> bool:
        return bool(actual and identity == [actual[k] for k in ("dev", "ino", "mtime_ns", "size")])

    def _target_unchanged(self, record: dict, dst: Path) -> bool:
        """R11-FIX (§3.4) — does the target still hold the backed-up state?

        The switch of a publish batch is *conditional*: it only happens
        while the target still carries the bytes (or the absence of
        bytes) that the batch backed up.  A writer that replaced the
        target in the meantime is never overwritten.
        """
        if record.get("existed"):
            if record.get("is_dir"):
                return dst.is_dir()
            try:
                if not dst.is_file():
                    return False
                return _sha256_bytes(dst.read_bytes()) == record.get("old_sha256")
            except OSError:
                return False
        return not (dst.exists() or dst.is_symlink())

    def claim_changes(self, changes: Iterable[dict]) -> list[dict]:
        """R11-FIX (§3.4) — grant the ownership of the detected changes.

        R10 granted the ownership to *every* change it could see: the
        generic rollback then became an authority to undo whatever bytes
        happened to sit on the final target — including the bytes of a
        winner that published while this attempt was running (F).

        The ownership is now granted by the commit endpoint, and only for
        a change whose credential still matches the live file.  The
        caller must only call this while it still holds the admission
        (an unauthorised generation owns nothing).
        """
        claimed: list[dict] = []
        for change in changes:
            item = dict(change)
            item["owned"] = self._owns_change(item) and self._credential_matches(item)
            claimed.append(item)
        return claimed

    def restore(
        self,
        write_set: WriteSet,
        snapshot: dict[str, dict],
        changes: Iterable[dict],
        authoritative: dict[str, object] | None = None,
    ) -> list[dict]:
        """Undo the writes of a generation that is no longer authorised.

        ``authoritative`` maps a final path to the digest of the content
        that was **published** for it by the winning generation (R7-FIX ·
        M3).  For a directory target it maps the final path to a
        ``{relative: sha256}`` dict.  A target whose current digest is
        the digest the winner published belongs to the winner and is
        never touched by the rollback of a losing generation.
        """
        authoritative = dict(authoritative or {})
        restored: list[dict] = []
        allowed = {target.final for target in write_set.targets}
        for change in changes:
            final = change.get("final")
            if final in self._published_digests:
                restored.append({"final": final, "action": "skipped_published_batch"})
                continue
            if (final not in allowed or final not in snapshot or snapshot[final].get("read_error")
                    or change.get("owned") is not True or not self._owns_change(change)):
                restored.append({"final": final, "action": "skipped_unknown_author"})
                continue
            entry = snapshot[final]
            auth = authoritative.get(final)
            directory = change["kind"] == "dir_written"
            files = change["files"] if directory else {"": change["sha256"]}
            stats = change["stats"] if directory else {"": change["stat"]}
            old = entry["manifest"] if directory else {"": entry["sha256"]}
            published = self._published_files.get(final, {})
            for rel, digest in files.items():
                path = Path(final) / rel
                winner = auth.get(rel) if isinstance(auth, dict) else auth
                if published.get(rel) == digest:
                    action = "skipped_published_batch"
                elif winner == digest:
                    action = "skipped_unknown_author"
                else:
                    copy = Path(entry["copy"]) / rel if entry.get("copy") else None
                    action = self._restore_file(copy, path, old.get(rel), digest, stats[rel])
                restored.append({"final": str(path), "action": action})
        return restored

    def quarantine(self, changes: Iterable[dict]) -> list[dict]:
        """Keep the bytes of a rejected write as evidence."""
        kept: list[dict] = []
        for change in changes:
            final = Path(str(change.get("final") or ""))
            if not str(final):
                continue
            if change.get("kind") == "dir_written":
                for rel in (change.get("files") or {}):
                    path = final / rel
                    if not path.is_file():
                        continue
                    try:
                        self.reject_root.mkdir(parents=True, exist_ok=True)
                        copy = (
                            self.reject_root
                            / _sha256_text(str(final))[:16]
                            / rel
                        )
                        copy.parent.mkdir(parents=True, exist_ok=True)
                        copy.write_bytes(path.read_bytes())
                        kept.append({"final": str(path), "evidence": str(copy)})
                    except OSError:
                        continue
                continue
            if not final.is_file():
                continue
            try:
                self.reject_root.mkdir(parents=True, exist_ok=True)
                copy = self.reject_root / _sha256_text(str(final))[:16]
                copy.write_bytes(final.read_bytes())
                kept.append({"final": str(final), "evidence": str(copy)})
            except OSError:
                continue
        return kept

    # ------------------------------------------------------------------
    # the seeded copies (the body must be able to *read* the current state)
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # the cross-task batch isolation (R18-FIX)
    # ------------------------------------------------------------------
    @staticmethod
    def _batch_isolation_path(directory: Path, finals: list[str]) -> Path:
        """The marker of one batch, named after the resources it switches."""
        key = hashlib.sha256(
            "\n".join(sorted(set(str(item) for item in finals))).encode("utf-8")
        ).hexdigest()[:24]
        return Path(directory) / f"{key}.json"

    def _write_batch_isolation(
        self,
        directory: Path,
        meta: dict | None,
        finals: list[str],
    ) -> Path | None:
        """Persist the isolation of one batch **before** the switch.

        R18-FIX (R17-EVAL §6-1 第 1 条「切换前持久化跨任务可见的整批隔
        离」) — 提交日志（journal）是**按任务**存放的：另一个任务在
        seed 之前看不见「这一批正在切换这些资源」，于是它可以读到这一
        批正在写的现物，并把失败批次旁边的旁件签进自己的清单
        （R17-EVAL §3.1 的第二条误放行链）。

        这份标记写在**共享的目录**里（foreman home 之下），因此对所有
        任务可见；它在第一次 ``os.replace`` **之前**落盘，并且是**整
        批**的（这一批要切换的全部资源）。
        """
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        path = self._batch_isolation_path(Path(directory), finals)
        payload = {
            "version": 1,
            "phase": "prepared",
            "meta": dict(meta or {}),
            "finals": sorted(set(str(item) for item in finals)),
            "written_at": time.time(),
        }
        try:
            self._write_journal(path, payload)
        except OSError:
            return None
        return path

    @staticmethod
    def _set_batch_isolation_phase(path: Path | None, phase: str) -> None:
        """Mark the isolation of a batch as committed (or remove it)."""
        if path is None:
            return
        target = Path(path)
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        if phase == "committed":
            payload["phase"] = "committed"
            payload["committed_at"] = time.time()
            try:
                data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode(
                    "utf-8"
                )
                tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
                with open(tmp, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, target)
            except OSError:
                pass
            return
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _batch_isolation_blocks(directory: Path | str | None, final: str) -> str | None:
        """Is this resource inside a batch that is currently switching?

        The markers of the *other* tasks are the ones that matter: the
        batch of this attempt is not written yet when it seeds.

        A marker whose batch died before the switch would block the
        resource forever, so a ``prepared`` mark that is older than
        ``BATCH_ISOLATION_TTL`` seconds is **stale** and is cleaned up
        (the refusal is always the safe side, but a permanent refusal
        is not a decision).
        """
        if directory is None:
            return None
        try:
            entries = sorted(Path(directory).glob("*.json"))
        except OSError:
            return None
        now = time.time()
        for entry in entries:
            try:
                payload = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            if str(payload.get("phase") or "") != "prepared":
                continue
            written_at = payload.get("written_at")
            if isinstance(written_at, (int, float)) and (
                now - float(written_at) > BATCH_ISOLATION_TTL
            ):
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            for item in payload.get("finals") or []:
                try:
                    if _is_under(str(item), str(final)) or _is_under(
                        str(final), str(item)
                    ):
                        return entry.name
                except (TypeError, ValueError):
                    continue
        return None

    def seed(
        self,
        write_set: WriteSet,
        skip: Iterable[str] = (),
        untrusted: dict[str, str] | None = None,
        snapshot: dict[str, dict] | None = None,
        batch_isolation_dir: str | os.PathLike[str] | None = None,
    ) -> dict[str, str]:
        """Copy the current content of the final targets into the isolation.

        A body that reads a production file has to see the **current**
        content, not an empty file — otherwise the isolation would change
        what the task does.  The acceptance artefact is never seeded: it
        is the output of the task, and a seeded copy would let a stale
        artefact pass the acceptance.

        R14-FIX-B (§5-1) — a final whose **provenance cannot be proven**
        (``untrusted``: the live bytes differ from the last accepted
        version, or a previous attempt left unproven bytes there) is
        **not** seeded: seeding it would make those bytes the baseline of
        this generation, and the next manifest would sign them in.  Such
        a final has to be produced by this batch itself, or the batch is
        frozen.

        R15-FIX (R14-EVAL §6-1) — **只从验证过的副本 seed**。当调用方
        给出快照（``snapshot``）时，seed 读的是快照里那份**已经验证过
        的副本**，不是现物上的第二次读取：两次读取之间现物可能已经被
        换掉，而被换掉的那份字节从未被证明过。副本的摘要必须与快照
        记录的摘要一致，否则这份 seed 不可信 —— 不 seed，并把该 final
        交给提交端（它必须自己产出字节，或者整批冻结）。

        Returns:
            The staged path of every seeded file and the hash of its
            content (the publish step only writes a file the body
            changed).
        """
        skipped = {str(item) for item in skip}
        untrusted_map = dict(untrusted or {})
        snapshot_map = dict(snapshot or {})
        seeded: dict[str, str] = {}
        # R7-FIX (M4) — a seed that fails is **not** a silent success:
        # the caller has to know that the body would read an empty file
        # where the production file used to be.
        self.seed_errors = []
        self.seed_skipped = []
        for target in write_set.targets:
            if target.final in skipped:
                continue
            if target.final in untrusted_map:
                # R14-FIX-B (§5-1) — 未能证明来源的现物不能 seed。
                self.seed_skipped.append(
                    {
                        "final": target.final,
                        "reason": untrusted_map.get(target.final) or "unproven",
                    }
                )
                continue
            # R18-FIX (R17-EVAL §6-1 第 1 条「切换前持久化跨任务可见的
            # 整批隔离」) — 另一个任务正在切换的资源**不 seed**：这一批
            # 若把「正在被别人写的现物」当成自己的基线，就会把别人的
            # 字节签进自己的清单（§3.1 的第二条误放行链）。阻断是
            # **整批**的：批次里的任何一个资源被别的批次占住，这一批就
            # 不能 seed 那一个资源。
            blocked_by = self._batch_isolation_blocks(batch_isolation_dir, target.final)
            if blocked_by:
                self.seed_skipped.append(
                    {
                        "final": target.final,
                        "reason": "batch_isolated",
                        "marker": blocked_by,
                    }
                )
                self.seed_errors.append(
                    {
                        "final": target.final,
                        "error": "batch_isolated",
                        "marker": blocked_by,
                    }
                )
                continue
            final = Path(target.final)
            staged = Path(target.staged)
            excluded = self._excluded_for(write_set, target)
            entry = snapshot_map.get(target.final)
            if final.is_dir() or target.scope:
                # R7-FIX (M3): a declared directory is seeded too — the
                # body must be able to read the current tree.
                if not final.is_dir():
                    continue
                try:
                    if staged.exists():
                        if staged.is_dir():
                            shutil.rmtree(staged)
                        else:
                            staged.unlink()
                    # R9-FIX (§3.1) — never seed an explicit file target
                    # (in particular the acceptance artefact) through the
                    # parent directory: a stale copy would be a free pass
                    # for acceptance and could be published over the real
                    # deliverable.
                    def _ignore(directory: str, names: list[str]) -> set[str]:
                        base = Path(directory)
                        ignored: set[str] = set()
                        for name in names:
                            path = base / name
                            # R17-FIX (§1a) — 受管交付范围：缓存和备份
                            # 文件不进 stage（也就永远不会被发布）。
                            if not is_managed_rel(name):
                                ignored.add(name)
                                continue
                            rel = str(path.relative_to(final)) if _is_under(str(path), str(final)) else name
                            full = _normalise(os.path.join(target.final, rel))
                            if any(full == item or _is_under(full, item) for item in excluded):
                                ignored.add(name)
                        return ignored

                    # R15-FIX (§6-1) — 优先用**快照里那份已验证的副本**。
                    source = Path(str(entry.get("copy"))) if entry and entry.get("copy") else final
                    shutil.copytree(source, staged, ignore=_ignore)
                    manifest = self._tree_manifest(
                        staged, final_root=target.final, excluded=excluded
                    )
                    if entry is not None:
                        expected = {
                            str(rel): sha
                            for rel, sha in (entry.get("manifest") or {}).items()
                        }
                        if expected and manifest != expected:
                            # 副本与快照对不上：这份 seed 不可信。
                            shutil.rmtree(staged, ignore_errors=True)
                            self.seed_skipped.append(
                                {
                                    "final": target.final,
                                    "reason": "snapshot_copy_mismatch",
                                }
                            )
                            self.seed_errors.append(
                                {
                                    "final": target.final,
                                    "error": "snapshot_copy_mismatch",
                                }
                            )
                            continue
                    for rel, digest in manifest.items():
                        seeded[f"{target.staged}::{rel}"] = digest
                except OSError as exc:
                    self.seed_errors.append({"final": target.final, "error": str(exc)})
                continue
            if not final.is_file():
                continue
            try:
                # R15-FIX (§6-1) — 只从验证过的副本 seed。
                if entry is not None:
                    copy = entry.get("copy")
                    if not copy:
                        raise _SeedUnverified("snapshot_copy_missing")
                    data = Path(str(copy)).read_bytes()
                    if entry.get("sha256") and _sha256_bytes(data) != entry["sha256"]:
                        raise _SeedUnverified("snapshot_copy_mismatch")
                else:
                    data = final.read_bytes()
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(data)
                seeded[target.staged] = _sha256_bytes(data)
            except _SeedUnverified as exc:
                self.seed_skipped.append(
                    {"final": target.final, "reason": str(exc)}
                )
                self.seed_errors.append(
                    {"final": target.final, "error": str(exc)}
                )
                continue
            except OSError as exc:
                self.seed_errors.append({"final": target.final, "error": str(exc)})
                continue
        return seeded

    # ------------------------------------------------------------------
    # the frozen accepted bytes (R8 · M1/M2)
    # ------------------------------------------------------------------
    def freeze(
        self, write_set: WriteSet, acceptance: dict | None = None
    ) -> dict[str, dict]:
        """Freeze the accepted staged bytes before the commit lock.

        R8 — the body may still be alive while another thread starts the
        commit.  The commit must publish exactly the bytes that were
        accepted, not whatever the body happens to leave in the staged
        area later.  ``freeze`` copies those bytes below ``_control``;
        ``publish`` reads only from the frozen copies and ``verify_frozen``
        rejects a commit when the staged bytes changed in the meantime.
        """
        self.freeze_errors = []
        manifest: dict[str, dict] = {}
        try:
            if self.frozen_root.exists():
                shutil.rmtree(self.frozen_root)
            self.frozen_root.mkdir(parents=True, exist_ok=True)
            for target in write_set.targets:
                staged = Path(target.staged)
                excluded = self._excluded_for(write_set, target)
                if not staged.exists():
                    continue
                if target.scope or staged.is_dir():
                    if not staged.is_dir():
                        self.freeze_errors.append(
                            {"final": target.final, "error": "expected_directory"}
                        )
                        continue
                    copy_root = self.frozen_root / (
                        "dir-" + _sha256_text(target.final)[:16]
                    )
                    copy_root.mkdir(parents=True, exist_ok=True)
                    files: dict[str, str] = {}
                    for path in sorted(staged.rglob("*")):
                        if not path.is_file():
                            continue
                        rel = str(path.relative_to(staged))
                        # R17-FIX (§1a) — 受管交付范围（与快照、发布、
                        # 观察、恢复同一个范围）。
                        if not is_managed_rel(rel):
                            continue
                        full = _normalise(os.path.join(target.final, rel))
                        if any(full == item or _is_under(full, item) for item in excluded):
                            continue
                        data = path.read_bytes()
                        dest = copy_root / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(data)
                        files[rel] = _sha256_bytes(data)
                    manifest[target.final] = {
                        "kind": "dir",
                        "exists": True,
                        "files": files,
                        "copy": str(copy_root),
                    }
                else:
                    data = staged.read_bytes()
                    copy_path = self.frozen_root / (
                        "file-" + _sha256_text(target.final)[:16]
                    )
                    copy_path.write_bytes(data)
                    manifest[target.final] = {
                        "kind": "file",
                        "exists": True,
                        "sha256": _sha256_bytes(data),
                        "size": len(data),
                        "copy": str(copy_path),
                    }
            if acceptance and acceptance.get("path") and acceptance.get("sha256"):
                acc_path = str(acceptance.get("path"))
                acc_sha = str(acceptance.get("sha256"))
                target = next(
                    (
                        item
                        for item in write_set.targets
                        if item.staged == acc_path or item.final == acc_path
                    ),
                    None,
                )
                if target is not None:
                    entry = manifest.get(target.final)
                    # R24-FIX — the acceptance was verified against the
                    # **final** of an authorised direct write: there is no
                    # staged copy to freeze.  The commit endpoint adopts
                    # those bytes under the task lock instead; a staged
                    # digest mismatch does not apply here.
                    direct_final = (
                        acceptance.get("source") == "direct_final"
                        and acc_path == target.final
                        and not Path(target.staged).exists()
                    )
                    if (
                        not direct_final
                        and (
                            not entry
                            or entry.get("kind") != "file"
                            or entry.get("sha256") != acc_sha
                        )
                    ):
                        self.freeze_errors.append(
                            {
                                "final": target.final,
                                "error": "acceptance_digest_mismatch",
                                "expected": acc_sha,
                                "actual": entry.get("sha256") if entry else None,
                            }
                        )
        except OSError as exc:
            self.freeze_errors.append({"final": "", "error": f"freeze_failed:{exc}"})
        return manifest

    def verify_frozen(
        self, write_set: WriteSet, frozen: dict[str, dict] | None
    ) -> list[dict]:
        """R8 — compare the current staged bytes with the frozen manifest."""
        if frozen is None:
            return []
        errors: list[dict] = []
        for target in write_set.targets:
            staged = Path(target.staged)
            entry = frozen.get(target.final)
            if entry is None:
                if staged.exists():
                    errors.append(
                        {
                            "final": target.final,
                            "error": "accepted_bytes_changed",
                            "expected": None,
                            "actual": "present",
                        }
                    )
                continue
            if entry.get("kind") == "dir":
                if not staged.is_dir():
                    errors.append(
                        {
                            "final": target.final,
                            "error": "accepted_bytes_changed",
                            "expected": entry.get("files") or {},
                            "actual": None,
                        }
                    )
                    continue
                excluded = self._excluded_for(write_set, target)
                current = self._tree_manifest(
                    staged, final_root=target.final, excluded=excluded
                )
                expected = entry.get("files") or {}
                if current != expected:
                    errors.append(
                        {
                            "final": target.final,
                            "error": "accepted_bytes_changed",
                            "expected": expected,
                            "actual": current,
                        }
                    )
                continue
            try:
                exists = staged.is_file()
                data = staged.read_bytes() if exists else b""
            except OSError:
                exists = False
                data = b""
            actual = _sha256_bytes(data) if exists else None
            if (
                not exists
                or actual != entry.get("sha256")
                or len(data) != entry.get("size")
            ):
                errors.append(
                    {
                        "final": target.final,
                        "error": "accepted_bytes_changed",
                        "expected": entry.get("sha256"),
                        "actual": actual,
                    }
                )
        return errors

    # ------------------------------------------------------------------
    # the commit endpoint
    # ------------------------------------------------------------------
    def precheck(
        self, write_set: WriteSet, seeded: dict[str, str] | None = None
    ) -> list[dict]:
        """R7-FIX (M4) — preflight the full deliverable list before a commit.

        Missing declared writable targets are optional here. Acceptance and
        the direct-grant barrier separately enforce the required artefact.
        A target inside the attempt's own control area is reserved.
        """
        errors: list[dict] = []
        for target in write_set.targets:
            final = str(target.final)
            staged = Path(target.staged)
            if _is_under(final, str(self.attempt_dir)):
                errors.append({"final": target.final, "error": "reserved_target"})
                continue
            if target.scope:
                # a declared directory is optional as a deliverable, but
                # if its staged copy is a plain file the shape is wrong
                if staged.exists() and staged.is_file():
                    errors.append(
                        {"final": target.final, "error": "expected_directory"}
                    )
                continue
            if not staged.exists():
                # The acceptance artefact is mandatory; a declared writable
                # path is optional (the body may not need to change it).
                if not target.declared:
                    errors.append({"final": target.final, "error": "staged_missing"})
                continue
            if staged.is_dir():
                continue
            try:
                staged.read_bytes()
            except OSError:
                errors.append({"final": target.final, "error": "staged_unreadable"})
        return errors

    @staticmethod
    def _journal_payload(
        meta: dict,
        ops: list[dict],
        temps: list[str] | None = None,
        manifest: dict | None = None,
    ) -> dict:
        """R10-FIX (§3.2-1) — one immutable batch journal.

        The journal is written once, before the first switch, and is
        never rewritten per file.  Recovery therefore sees either the
        whole prepared batch or the whole committed batch, never a
        half-batch assembled from per-op ``switched`` flags.
        """
        return {
            "version": 2,
            "meta": dict(meta or {}),
            "phase": "prepared",
            "usable": True,
            "ops": ops,
            "temps": list(temps or []),
            "manifest": dict(manifest or {}),
        }

    @staticmethod
    def closure_digest(value: dict) -> str:
        return _sha256_text(json.dumps(value, sort_keys=True, separators=(",", ":")))

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _write_bytes_durable(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        with open(tmp, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        Isolation._fsync_dir(path.parent)

    def _write_journal(self, path: Path, payload: dict) -> None:
        """R9-FIX (§3.2) — durable, atomic write of the commit journal."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        with open(tmp, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        self._fsync_dir(path.parent)

    def mark_journal_committed(self, path: Path) -> bool:
        """Mark the journal as committed (R9-FIX §3.2)."""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return False
            payload["phase"] = "committed"
            self._write_journal(path, payload)
            return True
        except (OSError, ValueError):
            return False

    def invalidate_journal(
        self, path: Path | str | None, reason: str = "refused"
    ) -> bool:
        """R13-FIX (§5-2) — mark a journal **unusable**.

        A journal of a batch that was refused — an isolation violation,
        an external conflict — may never restore bytes again: its
        backup is the *live* content of the final, and that content may
        be the bytes the violator wrote behind the isolation.  The
        journal stays on disk as the evidence of the half-published
        state; it is only marked unusable, so a later attempt skips it
        instead of recovering a hostile baseline (F).

        A journal that is already **committed** is a published version
        of the task and is never invalidated.

        Args:
            path: the journal file.
            reason: why the journal is unusable (recorded in it).

        Returns:
            ``True`` when the journal was marked unusable.
        """
        if path is None:
            return False
        jpath = Path(str(path))
        try:
            payload = json.loads(jpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        if payload.get("phase") == "committed":
            return False
        payload["usable"] = False
        payload["invalidated_reason"] = str(reason or "refused")
        payload["invalidated_at"] = time.time()
        try:
            self._write_journal(jpath, payload)
        except OSError:
            return False
        return True

    def discard_journal(self, path: Path | None) -> bool:
        """Remove a journal and make the removal durable."""
        if path is None:
            return True
        try:
            path.unlink(missing_ok=True)
            self._fsync_dir(path.parent)
            return True
        except OSError:
            return False

    def _archive_journal(self, path: Path, bucket: str = "journal-skipped") -> bool:
        """Keep a durable copy of a skipped/quarantined journal as evidence."""
        try:
            archive = (
                self.control_root
                / bucket
                / f"{path.name}.{time.time_ns()}"
            )
            archive.parent.mkdir(parents=True, exist_ok=True)
            self._write_bytes_durable(archive, path.read_bytes())
            return True
        except OSError:
            return False

    def _quarantine_journal(self, path: Path, error: str) -> None:
        """R10-FIX (§3.2-2) — archive an unusable journal, then remove it.

        Nothing referenced by the journal is touched: the archive is kept
        for an operator to inspect and the next publish fails closed.

        R11-FIX (§3.4) — the original is only removed when the archive
        exists.  A failed archive must not destroy the evidence.
        """
        archived = self._archive_journal(path, "journal-quarantine")
        if not archived:
            self.publish_errors.append(
                {"final": str(path), "error": "journal_archive_failed"}
            )
        elif not self.discard_journal(path):
            self.publish_errors.append(
                {"final": str(path), "error": "journal_unlink_failed"}
            )
        self.publish_errors.append({"final": str(path), "error": error})

    @staticmethod
    def _safe_temp(raw: str, allowed: list[str] | None, control_root: Path) -> bool:
        try:
            path = Path(str(raw))
        except (TypeError, ValueError):
            return False
        if not path.name.startswith((".foreman-publish-", ".foreman-recover-")):
            return False
        text = _normalise(str(path))
        if _is_under(text, _normalise(str(control_root))):
            return True
        if allowed is None:
            return False
        return any(
            _is_under(text, parent) for parent in allowed
        )

    def _recover_journal(
        self,
        path: Path | None,
        write_set: WriteSet | None = None,
        meta: dict | None = None,
    ) -> list[dict]:
        """Close a journal left by a publish that crashed mid-switch.

        R10-FIX (§3.2-1/2): the journal is an immutable batch.  A prepared
        journal is rolled back as a whole, version-conditional per file;
        a committed journal is returned to the caller for receipt closure.
        Legacy journals without explicit per-op ``switched`` and
        ``new_sha256`` fields, journals with unknown ownership, and
        journals containing ops outside the current write set are
        quarantined without touching any final path.
        """
        recovered: list[dict] = []
        if path is None or not path.exists():
            return recovered
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.publish_errors.append(
                {"final": str(path), "error": f"journal_unreadable:{exc}"}
            )
            return recovered
        ops = payload.get("ops") if isinstance(payload, dict) else None
        if not isinstance(ops, list):
            self.publish_errors.append(
                {"final": str(path), "error": "journal_invalid"}
            )
            return recovered
        current_meta = meta or {}
        journal_meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        journal_task = journal_meta.get("task_id")
        current_task = current_meta.get("task_id")
        if journal_task is None or current_task is None:
            self._quarantine_journal(path, "journal_unknown_ownership")
            recovered.append({"final": str(path), "action": "quarantined_unknown_ownership"})
            return recovered
        if str(journal_task) != str(current_task):
            # A journal of another task is evidence for that task; never
            # touch its ops, temps or journal file, and fail closed.
            recovered.append({"final": str(path), "action": "skipped_foreign_task"})
            self.publish_errors.append(
                {"final": str(path), "error": "journal_foreign_task"}
            )
            return recovered

        # --- R13-FIX (§5-2) — an invalidated journal is evidence, not a
        # batch.  It was written by a refused publish (an isolation
        # violation or a conflict with an external writer); its backup is
        # the live content of the final, which may be the bytes of the
        # violator.  It is never restored — and it must not block the
        # next authorised attempt either.
        if isinstance(payload, dict) and payload.get("usable") is False:
            recovered.append(
                {
                    "final": str(path),
                    "action": "skipped_invalidated_journal",
                    "reason": payload.get("invalidated_reason") or "refused",
                }
            )
            if write_set is not None:
                self._archive_journal(path, "journal-invalid")
            return recovered

        # --- legacy / malformed journal: quarantine, touch nothing ------
        # R11-FIX (§3.4) — a journal of an unknown shape is evidence, not a
        # batch: only the immutable format of this endpoint (version 2, a
        # known phase and a manifest) may drive a recovery.
        legacy_bad = False
        payload_version = payload.get("version") if isinstance(payload, dict) else None
        payload_phase = payload.get("phase") if isinstance(payload, dict) else None
        if payload_version != 2:
            legacy_bad = True
        if payload_phase not in ("prepared", "committed"):
            legacy_bad = True
        if not isinstance(payload.get("manifest"), dict):
            legacy_bad = True
        for record in ops:
            if not isinstance(record, dict):
                legacy_bad = True
                break
            if "switched" not in record or not isinstance(record.get("switched"), bool):
                legacy_bad = True
                break
            if record.get("new_sha256") is None or not record.get("dst"):
                legacy_bad = True
                break
            if record.get("is_dir"):
                legacy_bad = True
                break
        if legacy_bad:
            self._quarantine_journal(path, "journal_legacy_quarantined")
            recovered.append({"final": str(path), "action": "quarantined_legacy"})
            return recovered

        if write_set is not None:
            allowed: list[str] | None = [
                _normalise(target.final) for target in write_set.targets
            ]
        else:
            allowed = None  # direct recovery call (legacy unit tests)

        def permitted(dst: Path) -> bool:
            if allowed is None:
                return True
            return any(_is_under(str(dst), final) for final in allowed)

        # Pre-scan scope: a journal with any out-of-scope op is evidence of
        # an attempt to move data outside this write set — quarantine the
        # whole journal and touch nothing.
        if allowed is not None:
            for record in ops:
                dst = Path(str(record.get("dst") or ""))
                if not str(dst) or not permitted(dst):
                    self._quarantine_journal(path, "journal_outside_scope")
                    recovered.append(
                        {"final": str(dst), "action": "quarantined_outside_scope"}
                    )
                    return recovered

        if payload.get("phase") == "committed":
            # A committed batch is complete: return its immutable manifest
            # so the caller can close the sidecar / done receipt (R10-FIX
            # §3.2-4), then discard the journal.
            # A committed batch already switched its temps. Never unlink a
            # path now occupied by another writer during read-only discovery.
            # R11-FIX (§3.4) — the committed journal is the evidence of the
            # published batch: it is **not** deleted before the receipt is
            # closed.  The caller deletes it once the receipt exists.
            recovered.append(
                {
                    "final": str(path),
                    "action": "committed_recovered",
                    "journal": str(path),
                    "meta": dict(journal_meta),
                    "ops": ops,
                    "manifest": payload.get("manifest") or {},
                }
            )
            return recovered

        failed = False
        skipped_author = False
        untrusted_baseline = False
        for record in reversed(ops):
            dst = Path(str(record.get("dst") or ""))
            new_sha = record.get("new_sha256")
            old_sha = record.get("old_sha256")
            existed = bool(record.get("existed"))
            try:
                current_sha = (
                    _sha256_bytes(dst.read_bytes()) if dst.is_file() else None
                )
            except OSError:
                current_sha = None
            displaced = "switch_identity" in record and not self._switch_matches(
                record["switch_identity"], self._stat_fields(dst)
            )
            if current_sha != new_sha or displaced:
                if (existed and old_sha is not None and current_sha == old_sha) or (
                    not existed and current_sha is None and not dst.exists()
                ):
                    recovered.append({"final": str(dst), "action": "skipped_not_switched"})
                    continue
                recovered.append({"final": str(dst), "action": "skipped_unknown_author"})
                skipped_author = True
                continue
            backup_raw = record.get("backup")
            backup = Path(str(backup_raw)) if backup_raw else None
            trusted_sha = record.get("trusted_sha256")
            try:
                if existed:
                    if not backup or not backup.is_file():
                        raise OSError("journal_backup_missing")
                    data = backup.read_bytes()
                    data_sha = _sha256_bytes(data)
                    # R11-FIX (§3.4) / R13-FIX (§5-2) — the restore baseline is
                    # the **trusted** copy (the state of the final before the
                    # body ran), never the live bytes; without a trusted
                    # baseline the backup must still be the bytes the journal
                    # vouched for (evidence, not a batch).
                    if trusted_sha is not None:
                        if data_sha != trusted_sha:
                            recovered.append(
                                {
                                    "final": str(dst),
                                    "action": "skipped_untrusted_baseline",
                                    "expected_sha256": trusted_sha,
                                    "backup_sha256": data_sha,
                                }
                            )
                            untrusted_baseline = True
                            continue
                    elif record.get("baseline") == "untrusted":
                        # R13-FIX (§5-2) — this journal has **no** trusted
                        # baseline: its backup holds the live bytes, which
                        # may be the ones the body wrote behind the
                        # isolation.  They are never restored (F).
                        recovered.append(
                            {
                                "final": str(dst),
                                "action": "skipped_untrusted_baseline",
                                "reason": "no_trusted_baseline",
                                "backup_sha256": data_sha,
                            }
                        )
                        untrusted_baseline = True
                        continue
                    elif old_sha is not None and data_sha != old_sha:
                        recovered.append(
                            {"final": str(dst), "action": "skipped_unknown_author"}
                        )
                        skipped_author = True
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp = dst.with_name(
                        f".foreman-recover-{dst.name}.{os.getpid()}"
                    )
                    with open(tmp, "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(tmp, dst)
                    self._fsync_dir(dst.parent)
                    recovered.append({"final": str(dst), "action": "restored"})
                else:
                    if dst.is_file() or dst.is_symlink():
                        dst.unlink()
                    self._fsync_dir(dst.parent)
                    recovered.append({"final": str(dst), "action": "removed"})
            except OSError as exc:
                failed = True
                self.publish_errors.append(
                    {"final": str(dst), "error": f"journal_recovery_failed:{exc}"}
                )
        for raw in payload.get("temps") or []:
            if not self._safe_temp(str(raw), allowed, self.control_root):
                continue
            try:
                Path(str(raw)).unlink(missing_ok=True)
            except OSError:
                pass
        if skipped_author:
            # Keep the journal as evidence and fail closed until an operator
            # resolves the unknown author (R9-FIX §3.2 / R10-FIX §3.2-2).
            recovered.append({"final": str(path), "action": "journal_kept_unknown_author"})
            self.publish_errors.append(
                {"final": str(path), "error": "journal_unknown_author"}
            )
            return recovered
        if untrusted_baseline:
            # R13-FIX (§5-2) — this journal is not a batch: its baseline is
            # not the trusted state of the final.  It is archived as the
            # evidence of the half-published state and removed, so that no
            # later attempt can restore the suspicious bytes.  The publish
            # itself is **not** blocked — the next authorised attempt has to
            # be able to publish.
            recovered.append(
                {"final": str(path), "action": "journal_kept_untrusted_baseline"}
            )
            if write_set is not None:
                self._archive_journal(path, "journal-untrusted")
            if not self.discard_journal(path):
                self.publish_errors.append(
                    {"final": str(path), "error": "journal_unlink_failed"}
                )
            return recovered
        if not failed:
            if allowed is not None:
                self._archive_journal(path)
            if not self.discard_journal(path):
                self.publish_errors.append(
                    {"final": str(path), "error": "journal_unlink_failed"}
                )
        return recovered

    @staticmethod
    def _unmanaged_digest(files: dict[str, str]) -> str:
        # Detect out-of-scope mutations without delivering these files.
        ignored = {k: v for k, v in files.items() if not is_managed_rel(k)}
        return _sha256_text(json.dumps(ignored, sort_keys=True))

    def freeze_direct(self, write_set: WriteSet, snapshot: dict, grants: dict) -> dict:
        """No live reads: freeze snapshot + the exact classified, witnessed delta."""
        result = {}
        for target in write_set.targets:
            final = target.final
            if final not in grants:
                continue
            basis = grants[final]
            if not target.declared or not self.witnessed_basis(final, basis):
                continue
            if basis["target_kind"] == "file":
                if basis.get("acceptance_sha256") != basis["live_sha256"]:
                    continue
                staged = Path(target.staged)
                if staged.exists():
                    # R28-FIX — a CLI body with no receipt channel may leave
                    # the same bytes in the stage (thin-shell shape).  The
                    # frozen/accepted digest must still equal the staged
                    # bytes; a mismatch is an external change and no grant.
                    if not self._cli_body_no_receipt_channel() or not staged.is_file():
                        continue
                    try:
                        if (_sha256_bytes(staged.read_bytes())
                                != basis.get("acceptance_sha256")):
                            continue
                    except OSError:
                        continue
                result[final] = {
                    "kind": "file", "exists": True, "sha256": basis["acceptance_sha256"],
                    "direct_stats": {"": dict(basis["stat"])},
                }
            else:
                baseline = snapshot[final]
                staged = Path(target.staged)
                excluded = self._excluded_for(write_set, target)
                if staged.exists() and (not staged.is_dir() or self._tree_manifest(
                        staged, final_root=final, excluded=excluded) != baseline["manifest"]):
                    continue
                result[final] = {
                    "kind": "dir", "exists": True,
                    "files": {**baseline["manifest"], **basis["live_files"]},
                    "excluded": sorted(self._excluded_for(write_set, target)),
                    "direct_stats": {k: dict(v) for k, v in basis["file_stats"].items()},
                    "unmanaged_sha256": self._unmanaged_digest(baseline["monitored"]),
                }
        self._direct_manifest = deepcopy(result)
        return result

    @classmethod
    def direct_mismatches(cls, manifest: dict) -> list[str]:
        """Recheck the pinned set and writer identities, never learn new grants."""
        problems = []
        for final, entry in manifest.items():
            if not isinstance(entry, dict) or "direct_stats" not in entry:
                continue
            root = Path(final)
            stats = entry["direct_stats"]
            if (not isinstance(stats, dict) or not stats or root.is_symlink()
                    or entry.get("exists") is not True or entry.get("kind") not in ("file", "dir")):
                problems.append(final)
                continue
            if entry.get("kind") == "dir":
                excluded = entry.get("excluded")
                if (not isinstance(excluded, list) or not all(isinstance(x, str) for x in excluded)
                        or not isinstance(entry.get("files"), dict)):
                    problems.append(final)
                    continue
                current = cls._tree_manifest(
                    root, final_root=final, excluded=set(entry["excluded"]), monitor=True
                )
                managed = {k: v for k, v in current.items() if is_managed_rel(k)}
                if (not root.is_dir() or managed != entry["files"]
                        or not stats.keys() <= managed.keys()
                        or cls._unmanaged_digest(current) != entry.get("unmanaged_sha256")):
                    problems.append(final)
                    continue
            else:
                try:
                    if (set(stats) != {""} or not root.is_file()
                            or _sha256_bytes(root.read_bytes()) != entry.get("sha256")):
                        problems.append(final)
                        continue
                except OSError:
                    problems.append(final)
                    continue
            if any(not identity or (root / rel).is_symlink()
                   or cls._stat_fields(root / rel) != identity for rel, identity in stats.items()):
                problems.append(final)
        return problems

    def publish(
        self,
        write_set: WriteSet,
        seeded: dict[str, str] | None = None,
        frozen: dict[str, dict] | None = None,
        journal_path: str | os.PathLike[str] | None = None,
        journal_meta: dict | None = None,
        batch_isolation_dir: str | os.PathLike[str] | None = None,
        keep_journal: bool = False,
        authorize: "Callable[[], tuple[bool, str]] | None" = None,
        trusted: dict[str, dict] | None = None,
        untrusted: dict[str, str] | None = None,
        expected_live: dict[str, str] | None = None,
        expected_live_items: dict[str, str] | None = None,
        proven: dict[str, str] | None = None,
        first_use_authorized: set[str] | None = None,
        direct_finals: dict[str, dict] | None = None,
    ) -> list[dict]:
        """Copy the accepted bytes to the final targets — as one batch.

        R9-FIX (§3.1/§3.2) — one canonical plan per final path, accepted
        bytes read from the frozen copies, recursive exclusion of nested
        targets, a durable journal with per-op new digests and switch
        flags, an authority re-check immediately before the first switch,
        and an **immutable** expected manifest derived from the published
        bytes (never re-read from the live final after the switch).

        R13-FIX (§5-2) — the backup of a final is the **trusted** copy (the
        state of the final before the execution body ran, given as
        ``trusted``), never the live bytes: the live bytes may be the ones
        the body wrote behind the isolation, and a restore baseline must
        never be taken from them.  The live digest stays the credential of
        the switch (the target must still hold what this batch backed up).
        """
        seeded = seeded or {}
        journal_meta = journal_meta or {}
        untrusted_map = dict(untrusted or {})
        expected_live_map = dict(expected_live or {})
        # R17-FIX (§6-1 第 2 条) — 目录资源的**子项**在切换前的现物摘要：
        # 用来判断某个子项的字节是「这一批自己产出」还是「沿用现物」。
        expected_live_items_map = dict(expected_live_items or {})
        # R17-FIX (R16-EVAL §6-1 第 2 条「首次使用须显式授权或只接收自产」)
        # — ``proven`` 是**已经证明过**的清单（canonical 路径 -> 摘要）：
        # 这一批**没有自己产出**的字节，只有落在这份清单里（摘要相同）
        # 或者被显式授权，才算有来源，可以签进这一代的清单。
        # ``proven is None`` 表示调用方没有提供这份清单 —— 这时不做
        # 这道准入（直接调用 ``publish`` 的老用法），但**运行器永远
        # 提供它**（``runner._source_proof`` 的同一份登记簿）。
        proven_map = dict(proven) if proven is not None else None
        authorised_map = {
            _canonical(str(path)) for path in (first_use_authorized or set())
        }
        # R24-FIX — finals whose live bytes were attributed to this attempt
        # by the commit endpoint (authorised direct write).  Their bytes are
        # already on the final: publish signs them into the manifest but
        # never switches/overwrites them.
        direct = direct_finals or {}
        self.publish_errors = []
        self.published_manifest = {}
        self.recovered_journals = []
        self._publish_backups = []
        self._publish_backup_root = self.control_root / "publish-backup"
        jpath = Path(journal_path) if journal_path else None
        # R11-FIX (§3.4) — the recovery of an old batch **writes** to the
        # final targets: it needs the same admission as the publish itself.
        # An attempt that lost its lease may not roll the production tree
        # back — it keeps the journal as the evidence and fails closed
        # (§5: 半批恢复后失租 / 先恢复并闭合旧批再建新基线).
        if authorize is not None and jpath is not None and jpath.exists():
            try:
                allowed_now, auth_reason = authorize()
            except Exception as exc:  # fail closed
                allowed_now, auth_reason = False, f"authorize_error:{exc}"
            if not allowed_now:
                self.publish_errors.append(
                    {"final": str(jpath), "error": f"authorization_lost:{auth_reason}"}
                )
                self.recovered_journals = []
                return []
        self.recovered_journals = self._recover_journal(
            jpath, write_set=write_set, meta=journal_meta
        )
        if any(r.get("action") == "committed_recovered" for r in self.recovered_journals):
            # Only the dispatcher can verify the winner. Never replace the
            # previous committed journal with the next prepared batch.
            self.publish_errors.append({"final": str(jpath), "error": "closure_pending"})
        if self.publish_errors:
            return []
        if direct != self._direct_manifest:
            self.publish_errors.append({"final": "", "error": "direct_grant_mismatch"})
            return []
        direct = deepcopy(self._direct_manifest)
        errors = self.precheck(write_set, seeded)
        errors.extend({"final": path, "error": "direct_version_changed"}
                      for path in self.direct_mismatches(direct))
        if errors:
            self.publish_errors = errors
            return []

        # build the plan first — nothing is written while planning.  The
        # dict key is the canonical final path: the first target wins and
        # a directory target never adds a path owned by another target.
        plan: list[tuple[Target, str, list[tuple[Path, bytes, str | None]]]] = []
        planned: set[str] = set()
        try:
            for target in write_set.targets:
                staged = Path(target.staged)
                final = Path(target.final)
                excluded = self._excluded_for(write_set, target)
                if target.final in direct:
                    # The attributed bytes are already live.  In particular,
                    # never publish the directory's stale seeded/frozen copy
                    # over the direct writes that were just authorised.
                    continue
                if frozen is not None:
                    entry = frozen.get(target.final)
                    if entry is None:
                        continue  # absent at acceptance time
                    if target.scope or entry.get("kind") == "dir":
                        files = entry.get("files") or {}
                        if not files:
                            continue
                        copy_root = Path(str(entry.get("copy") or ""))
                        items: list[tuple[Path, bytes, str | None]] = []
                        for rel in sorted(files):
                            dst = final / rel
                            if str(dst) in planned:
                                continue
                            full = _normalise(str(dst))
                            if any(full == item or _is_under(full, item) for item in excluded):
                                continue
                            data = (copy_root / rel).read_bytes()
                            digest = _sha256_bytes(data)
                            if digest != files[rel]:
                                raise OSError(f"frozen_verify_mismatch:{rel}")
                            if seeded.get(f"{target.staged}::{rel}") == digest:
                                planned.add(str(dst))
                                continue
                            items.append((dst, data, rel))
                            planned.add(str(dst))
                        if items:
                            plan.append((target, "dir", items))
                    else:
                        copy_path = Path(str(entry.get("copy") or ""))
                        data = copy_path.read_bytes()
                        digest = _sha256_bytes(data)
                        if entry.get("sha256") and digest != entry.get("sha256"):
                            raise OSError("frozen_verify_mismatch")
                        if str(final) in planned:
                            continue
                        planned.add(str(final))
                        if seeded.get(target.staged) == digest:
                            continue
                        plan.append((target, "file", [(final, data, None)]))
                    continue
                if not staged.exists():
                    continue  # optional scope target
                if target.staged in seeded and staged.is_file():
                    if _sha256_bytes(staged.read_bytes()) == seeded[target.staged]:
                        continue  # the body only read the file
                if target.scope or staged.is_dir():
                    if not staged.is_dir():
                        # R15-FIX (§6-1) — 一个被标成「未证明」的目录资源
                        # 没有被 seed（它的子项里有来源不明的字节）：这一
                        # 批必须自己产出这些字节，否则**整批冻结**。
                        if target.final in untrusted_map:
                            raise _UnprovenBaseline(
                                target.final, untrusted_map[target.final]
                            )
                        errors.append(
                            {"final": target.final, "error": "expected_directory"}
                        )
                        continue
                    items = []
                    for path in sorted(staged.rglob("*")):
                        if not path.is_file():
                            continue
                        rel = str(path.relative_to(staged))
                        # R17-FIX (§1a) — 受管交付范围（与快照、冻结、
                        # 观察、恢复同一个范围）。
                        if not is_managed_rel(rel):
                            continue
                        dst = final / rel
                        full = _normalise(str(dst))
                        if any(full == item or _is_under(full, item) for item in excluded):
                            continue
                        if str(dst) in planned:
                            continue
                        data = path.read_bytes()
                        digest = _sha256_bytes(data)
                        if seeded.get(f"{target.staged}::{rel}") == digest:
                            planned.add(str(dst))
                            continue  # seeded content, not written
                        items.append((dst, data, rel))
                        planned.add(str(dst))
                    if items:
                        plan.append((target, "dir", items))
                else:
                    if str(final) in planned:
                        continue
                    data = staged.read_bytes()
                    planned.add(str(final))
                    plan.append((target, "file", [(final, data, None)]))
        except OSError as exc:
            self.publish_errors.append({"final": "", "error": str(exc)})
            return []
        if errors:
            self.publish_errors = errors
            return []

        # ---- immutable expected manifest, computed BEFORE the switch ----
        expected: dict[str, dict] = {}

        def _check_provenance(item_path: str, digest: str, carried_over: bool) -> None:
            """May this byte be signed into the manifest of this generation?

            R17-FIX (R16-EVAL §6-1 第 2 条「首次使用须显式授权或只接收
            自产」) — 一个字节要进这一代的清单，必须有来源：

            * 这一批**自己产出**的字节 → 有来源（``carried_over`` 为假）；
            * **已经证明过**的版本（``proven`` 里的同一摘要）→ 有来源；
            * 被**显式授权**的首次使用 → 有来源；
            * 其余（沿用现物、却从来没有任何一代签过它）→ **缺证**，
              整批冻结（R16-EVAL §3「无历史显式初始化」未销账：首单预置
              ``STOLEN`` 被签进成功清单并满足依赖）。
            """
            if not carried_over:
                return  # this batch produced the bytes itself
            if proven_map is None:
                return  # the caller did not supply the accepted list
            if str(proven_map.get(item_path) or "") == digest:
                return  # this exact version was accepted before
            if item_path in authorised_map:
                return  # an explicit first-use authorisation
            raise _UnprovenBaseline(item_path, "first_use_not_proven")

        try:
            for target in write_set.targets:
                final = Path(target.final)
                excluded = self._excluded_for(write_set, target)
                entry = frozen.get(target.final) if frozen is not None else None
                if target.final in direct:
                    pinned = direct[target.final]
                    if pinned["kind"] == "dir":
                        for rel, sha in pinned["files"].items():
                            _check_provenance(_canonical(str(final / rel)), sha,
                                              rel not in pinned["direct_stats"])
                    elif target.final in untrusted_map:
                        raise _UnprovenBaseline(target.final, untrusted_map[target.final])
                    expected[target.final] = pinned
                    continue
                if target.scope or (entry is not None and entry.get("kind") == "dir") or final.is_dir():
                    if entry is not None and entry.get("kind") == "dir":
                        files = dict(entry.get("files") or {})
                    elif staged_is_dir := Path(target.staged).is_dir():
                        files = self._tree_manifest(
                            Path(target.staged),
                            final_root=target.final,
                            excluded=excluded,
                        )
                    elif final.is_dir():
                        # R14-FIX-B (§5-1) — 现物目录的清单没有来源证明：
                        # 只能用**被信任的 seed 清单**（快照）。
                        files = {}
                        prefix = target.staged + "::"
                        for key, sha in seeded.items():
                            if key.startswith(prefix):
                                files[key[len(prefix):]] = sha
                        if not files and target.final in untrusted_map:
                            raise _UnprovenBaseline(
                                target.final, untrusted_map[target.final]
                            )
                    else:
                        files = {}
                    # drop nested explicit targets; they are merged below
                    files = {
                        rel: sha
                        for rel, sha in files.items()
                        if not any(
                            _normalise(os.path.join(target.final, rel)) == item
                            or _is_under(
                                _normalise(os.path.join(target.final, rel)), item
                            )
                            for item in excluded
                        )
                    }
                    expected[target.final] = {
                        "kind": "dir",
                        "exists": final.is_dir() or bool(files),
                        "files": files,
                        # R18-FIX — 把**排除项**（嵌套的显式目标）也写进
                        # 清单：恢复路径要按**同一套**规则核对现物（完整
                        # 受管集合），它必须知道哪些路径本来就不在受管
                        # 范围里。
                        "excluded": sorted(excluded),
                    }
                    # R17-FIX (§6-1 第 2 条) — 目录资源按**子项**核对来源：
                    # 这一批没有自己产出、又没有已接受版本的那些子项，
                    # 不能被签进这一代的清单。
                    #
                    # R18-FIX (R17-EVAL §6-1 第 1 条「目录逐项同门禁」) —
                    # 这道门**不再给「整目录」目标（``scope``）免检**：旧
                    # 实现写的是 ``files.items() if not target.scope else
                    # ()``，于是一个声明过的现成目录里的每个子项都跳过
                    # 来源核对 —— 预置在目录里的字节（``STOLEN``）就能
                    # 被签进这一代的清单，而这一批其实什么都没交付
                    # （R17-EVAL §3.1 的完整误放行链）。目录的每个子项
                    # 现在都和单文件走同一道门。
                    for rel, sha in files.items():
                        item_raw = os.path.join(target.final, rel)
                        item_path = _canonical(item_raw)
                        seed_sha = seeded.get(f"{target.staged}::{rel}")
                        live_sha = expected_live_items_map.get(
                            item_raw
                        ) or expected_live_items_map.get(item_path)
                        child_staged = Path(target.staged) / rel
                        # R17-FIX (§6-1 第 2 条) — 「沿用」与「自产」要分
                        # 清楚：这一批在 stage 里写出了这个子项 → 自产；
                        # 只是把基线（seed 副本或现物）搬过来 → 沿用。
                        if seed_sha and seed_sha == sha:
                            carried = True
                        elif child_staged.is_file():
                            carried = False
                        else:
                            carried = True
                        _check_provenance(item_path, str(sha), carried)
                else:
                    if entry is not None:
                        expected[target.final] = {
                            "kind": "file",
                            "exists": True,
                            "sha256": entry.get("sha256"),
                        }
                    elif Path(target.staged).is_file():
                        expected[target.final] = {
                            "kind": "file",
                            "exists": True,
                            "sha256": _sha256_bytes(Path(target.staged).read_bytes()),
                        }
                    elif target.final in untrusted_map:
                        # R14-FIX-B (§5-1) — 未能证明来源的现物既不能
                        # seed，也不能签进这一代的清单：这一批被冻结
                        # （除非这一批自己产出了这个文件的字节）。
                        raise _UnprovenBaseline(
                            target.final, untrusted_map[target.final]
                        )
                    elif target.staged in seeded:
                        # 未改动的文件：清单里写**被信任的 seed 摘要**
                        # （快照里的那份），不是现物。
                        expected[target.final] = {
                            "kind": "file",
                            "exists": True,
                            "sha256": seeded[target.staged],
                        }
                    elif expected_live_map.get(target.final):
                        expected[target.final] = {
                            "kind": "file",
                            "exists": True,
                            "sha256": expected_live_map[target.final],
                        }
                    elif final.exists():
                        # 现物存在，却既没有 seed、也没有被检查过的摘要：
                        # 它的来源无法证明 —— 整批冻结。
                        raise _UnprovenBaseline(target.final, "live_bytes_unproven")
                    else:
                        expected[target.final] = {
                            "kind": "file",
                            "exists": False,
                            "sha256": None,
                        }
                    # R17-FIX (§6-1 第 2 条) — 这个文件要进清单，它的字节
                    # 必须有来源：这一批自己产出的，或者**已经证明过**的
                    # 那一版，或者被显式授权的首次使用。
                    file_sha = expected[target.final].get("sha256")
                    if file_sha:
                        item_path = _canonical(target.final)
                        staged_path = Path(target.staged)
                        # R17-FIX (§6-1 第 2 条) — 「沿用」与「自产」要分
                        # 清楚：stage 里那个文件是**这一批写出来的** → 自产
                        # （哪怕内容恰好和现物一样）；它只是基线的副本
                        # （seed）或者根本不在 stage 里（从现物搬来）→
                        # 沿用，来源要有证明。
                        if seeded.get(target.staged) == str(file_sha):
                            carried = True
                        elif staged_path.is_file():
                            carried = False
                        else:
                            carried = True
                        _check_provenance(item_path, str(file_sha), carried)
            # R11-FIX (§3.4) — one canonical plan per final path: a nested
            # target is **never** merged back into the manifest of its
            # parent.  The parent manifest and the nested manifest use the
            # same exclusion set, so the two can never disagree about who
            # owns a path (E).
        except _UnprovenBaseline as exc:
            # R14-FIX-B (§5-1) — 整批冻结：清单建不起来（现物没有来源
            # 证明）时，这一批**一个字节都不切**。
            self.publish_errors.append(exc.as_error())
            return []
        except OSError as exc:
            self.publish_errors.append({"final": "", "error": f"manifest_failed:{exc}"})
            return []

        backup_root = self._publish_backup_root
        backups: list[dict] = []
        all_ops: list[tuple[Path, bytes, str | None]] = [
            item for _, _, items in plan for item in items
        ]

        # Bind the seed-time mark numbers to the actual switch set, not to
        # the (larger) coverage manifest. A committed journal is the first
        # point at which the whole plan can be treated as executed.
        if journal_meta and "evidence" in journal_meta:
            journal_meta = dict(journal_meta)
            seed_marks = journal_meta.pop("seed_marks", {})
            switched = {_canonical(str(dst)) for dst, _, _ in all_ops}
            evidence_sha = self.closure_digest(journal_meta["evidence"])
            plan_sha = self.closure_digest({str(dst): _sha256_bytes(data) for dst, data, _ in all_ops})
            for final, entry in expected.items():
                is_dir = entry["kind"] == "dir"
                items = entry["files"] if is_dir else {"": entry.get("sha256")}
                rewritten = {
                    rel for rel in items
                    if rel in entry.get("direct_stats", {})
                    or _canonical(str(Path(final) / rel)) in switched
                }
                # A directory-level mark requires a whole fresh tree.
                if is_dir and rewritten and rewritten == set(items):
                    rewritten.add("")
                clear = {}
                for rel in sorted(rewritten):
                    key = _canonical(str(Path(final) / rel))
                    if key in seed_marks:
                        clear[rel] = seed_marks[key]
                entry["closure"] = {"evidence_sha256": evidence_sha,
                                    "plan_sha256": plan_sha, "rewrite_marks": clear}

        # R13-FIX (§5-2) — the trusted copies (the state of the finals before
        # the body ran) are the restore baseline of the batch.
        trusted_sources: dict[str, Path] = {}
        for target in write_set.targets:
            entry = (trusted or {}).get(target.final)
            if not isinstance(entry, dict):
                continue
            copy_raw = entry.get("copy")
            if not copy_raw:
                continue
            copy_root = Path(str(copy_raw))
            manifest = entry.get("manifest")
            if isinstance(manifest, dict) and manifest:
                for rel in manifest:
                    trusted_sources[str(Path(target.final) / rel)] = copy_root / rel
            else:
                trusted_sources[str(Path(target.final))] = copy_root

        def backup(dst: Path, trusted_copy: Path | None = None) -> None:
            record: dict = {
                "dst": dst,
                "existed": False,
                "is_dir": False,
                "backup": None,
                "old_sha256": None,
                "trusted_sha256": None,
                "baseline": "live",
                "new_sha256": None,
            }
            if dst.exists() or dst.is_symlink():
                record["existed"] = True
                record["is_dir"] = dst.is_dir()
                if dst.is_file() or dst.is_symlink():
                    backup_root.mkdir(parents=True, exist_ok=True)
                    copy = backup_root / f"{len(backups)}-{dst.name}"
                    try:
                        live = dst.read_bytes()
                    except OSError:
                        live = None
                    # the live digest is the credential of the switch
                    record["old_sha256"] = (
                        _sha256_bytes(live) if live is not None else None
                    )
                    # R13-FIX (§5-2) — the restore baseline is the trusted
                    # copy, never the live bytes.
                    trusted_data: bytes | None = None
                    if trusted_copy is not None:
                        try:
                            trusted_data = trusted_copy.read_bytes()
                        except OSError:
                            trusted_data = None
                    if trusted_data is not None:
                        copy.write_bytes(trusted_data)
                        record["trusted_sha256"] = _sha256_bytes(trusted_data)
                        record["baseline"] = "snapshot"
                    else:
                        # R13-FIX (§5-2) — no trusted copy: the live bytes
                        # are kept as the **evidence** of the half-published
                        # state, but they are **not** a restore baseline —
                        # they may be the bytes the body wrote behind the
                        # isolation.  A later recovery must skip them.
                        copy.write_bytes(live or b"")
                        record["trusted_sha256"] = None
                        record["baseline"] = "untrusted"
                    record["backup"] = copy
                elif dst.is_dir():
                    backup_root.mkdir(parents=True, exist_ok=True)
                    copy = backup_root / f"{len(backups)}-{dst.name}"
                    shutil.copytree(dst, copy)
                    record["backup"] = copy
            backups.append(record)

        def rollback() -> list[dict]:
            rollback_errors: list[dict] = []
            for record in reversed(backups):
                dst = record["dst"]
                try:
                    # R10-FIX (§3.3) — never clobber bytes that are not
                    # the ones this batch published (conditional batch
                    # rollback, mirroring the journal recovery contract).
                    if record.get("new_sha256") is not None:
                        try:
                            current = (
                                _sha256_bytes(dst.read_bytes())
                                if dst.is_file()
                                else None
                            )
                        except OSError:
                            current = None
                        if current != record.get("new_sha256"):
                            rollback_errors.append(
                                {
                                    "final": str(dst),
                                    "action": "skipped_unknown_author",
                                }
                            )
                            continue
                        # R11-FIX (§3.4) — the same digest written by
                        # somebody else is not ours: the inode captured by
                        # the switch is the second half of the credential.
                        new_stat = record.get("new_stat")
                        if not isinstance(new_stat, dict) or self._stat_fields(dst) != new_stat:
                            rollback_errors.append(
                                {
                                    "final": str(dst),
                                    "action": "skipped_unknown_author",
                                }
                            )
                            continue
                    if record["existed"]:
                        if record["is_dir"]:
                            if dst.is_symlink() or dst.is_file():
                                dst.unlink()
                            elif dst.exists():
                                shutil.rmtree(dst)
                            shutil.copytree(record["backup"], dst)
                        else:
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            data = record["backup"].read_bytes()
                            tmp = dst.with_name(
                                f".foreman-rollback-{dst.name}.{os.getpid()}"
                            )
                            tmp.write_bytes(data)
                            os.replace(tmp, dst)
                    else:
                        if dst.is_dir():
                            shutil.rmtree(dst)
                        elif dst.exists() or dst.is_symlink():
                            dst.unlink()
                except OSError as exc:
                    error = {
                        "final": str(dst),
                        "error": f"rollback_failed:{exc}",
                    }
                    rollback_errors.append(error)
                    self.publish_errors.append(error)
            return rollback_errors

        self._publish_backups = backups
        if backup_root.exists():
            try:
                shutil.rmtree(backup_root)
            except OSError as exc:
                self.publish_errors.append(
                    {"final": "", "error": f"backup_cleanup_failed:{exc}"}
                )
                return []
        try:
            for dst, data, _rel in all_ops:
                backup(dst, trusted_sources.get(str(dst)))
                digest = _sha256_bytes(data)
                backups[-1]["new_sha256"] = digest
        except OSError as exc:
            self.publish_errors.append({"final": "", "error": f"backup_failed:{exc}"})
            return []

        # R10-FIX (§3.2-1) — stage every temp first, then write the journal
        # exactly once with the complete immutable batch (temps, expected
        # new digests and old digests).  The switch loop never rewrites it.
        pending: list[tuple[Path, Path, bytes, str | None]] = []
        try:
            for index, (dst, data, rel) in enumerate(all_ops):
                dst.parent.mkdir(parents=True, exist_ok=True)
                tmp = dst.with_name(
                    f".foreman-publish-{dst.name}.{os.getpid()}.{index}"
                )
                with open(tmp, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                    st = os.fstat(stream.fileno())
                    # Rename changes ctime. Pin the remaining writer fields
                    # before the switch, including for prepared journal replay.
                    backups[index]["switch_identity"] = [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size]
                pending.append((tmp, dst, data, rel))
        except BaseException as exc:
            for tmp, _dst, _data, _rel in pending:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            self.publish_errors.append(
                {"final": "", "error": f"staging_failed:{exc}"}
            )
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return []

        journal_ops = [
            {
                "dst": str(record["dst"]),
                "existed": bool(record["existed"]),
                "is_dir": bool(record["is_dir"]),
                "backup": str(record["backup"]) if record["backup"] else None,
                "old_sha256": record.get("old_sha256"),
                # R13-FIX (§5-2) — the journal names the trusted baseline of
                # the restore, so a later recovery never takes the suspicious
                # live bytes for it.
                "trusted_sha256": record.get("trusted_sha256"),
                "baseline": record.get("baseline", "live"),
                "new_sha256": _sha256_bytes(data),
                "switch_identity": record["switch_identity"],
                "switched": False,
            }
            for record, (_dst, data, _rel) in zip(backups, all_ops)
        ]
        journal: dict | None = None
        if jpath is not None:
            journal = self._journal_payload(
                journal_meta,
                journal_ops,
                temps=[str(tmp) for tmp, _d, _b, _r in pending],
                manifest=expected,
            )
            try:
                self._write_journal(jpath, journal)
            except OSError as exc:
                for tmp, _dst, _data, _rel in pending:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                self.publish_errors.append(
                    {"final": str(jpath), "error": f"journal_write_failed:{exc}"}
                )
                return []

        # R18-FIX (R17-EVAL §6-1 第 1 条「切换前持久化跨任务可见的整批隔
        # 离」) — 在**第一次 os.replace 之前**把这一批要切换的全部资源
        # 写进一份**跨任务可见**的标记（放在 foreman home 下的共享目录
        # 里，而不是按任务存放的提交日志里）。别的任务在 seed 之前能看
        # 到这份标记，于是不会把「这一批正在写的现物」当成自己的基线
        # （R17-EVAL §3.1 的第二条误放行链）。
        #
        # 标记写不成功 = 隔离不成立 = **不切换**（fail closed）。
        isolation_marker: Path | None = None
        if batch_isolation_dir is not None:
            isolation_marker = self._write_batch_isolation(
                Path(batch_isolation_dir),
                journal_meta,
                [str(dst) for _tmp, dst, _data, _rel in pending],
            )
            if isolation_marker is None:
                for tmp, _dst, _data, _rel in pending:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                if jpath is not None:
                    self.discard_journal(jpath)
                self.publish_errors.append(
                    {"final": "", "error": "batch_isolation_write_failed"}
                )
                return []

        # R9-FIX (§3.3) — re-check the authority at the **switch point**,
        # after all the slow copies/tmp writes, immediately before the
        # first os.replace.  A revoked lease cannot publish.
        if authorize is not None:
            try:
                allowed_now, auth_reason = authorize()
            except Exception as exc:  # fail closed
                allowed_now, auth_reason = False, f"authorize_error:{exc}"
            if not allowed_now:
                for tmp, _dst, _data, _rel in pending:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                if jpath is not None:
                    self.discard_journal(jpath)
                # R18-FIX — 这一批没有切换：隔离标记必须一起撤销，
                # 否则别的任务会被一个**已经不切换**的批次挡住。
                self._set_batch_isolation_phase(isolation_marker, "aborted")
                self.publish_errors.append(
                    {"final": "", "error": f"authorization_lost:{auth_reason}"}
                )
                return []

        published: list[dict] = []
        try:
            for index, (tmp, dst, data, _rel) in enumerate(pending):
                # R11-FIX (§3.4) — conditional compensation: the switch only
                # happens while the target still holds the state this batch
                # backed up.  A writer that replaced the target in the
                # meantime is never overwritten (F).
                record = backups[index] if index < len(backups) else None
                if record is not None and not self._target_unchanged(record, dst):
                    raise OSError(f"pre_switch_state_changed:{dst}")
                # R14-FIX-B (§5-1) — 切换时核对**被检查过的那个版本**：
                # 检测之后、切换之前又被人动过的 target 一律不覆盖
                # （旧代码只在备份那一刻读一次现物，检测与备份之间
                # 插进来的写入会被当成「备份时的现物」而被盖掉）。
                expected_version = expected_live_map.get(str(dst))
                if expected_version is not None:
                    try:
                        live_now = _sha256_bytes(dst.read_bytes())
                    except OSError:
                        live_now = None
                    if live_now != expected_version:
                        raise OSError(f"pre_switch_version_changed:{dst}")
                os.replace(tmp, dst)
                if record is not None:
                    switched = self._stat_fields(dst)
                    if not self._switch_matches(record["switch_identity"], switched):
                        raise OSError(f"switch_owner_changed:{dst}")
                    record["new_stat"] = switched
                try:
                    observed = _sha256_bytes(dst.read_bytes())
                except OSError:
                    observed = None
                digest = _sha256_bytes(data)
                if observed != digest:
                    raise OSError(f"verify_mismatch:{dst}")
            for target, kind, items in plan:
                files = [
                    {
                        "rel": rel,
                        "sha256": _sha256_bytes(data),
                        "size": len(data),
                        "verified": True,
                    }
                    for _dst, data, rel in items
                ]
                if kind == "file":
                    item = files[0]
                    published.append(
                        {
                            "final": target.final,
                            "staged": target.staged,
                            "kind": "file",
                            "sha256": item["sha256"],
                            "size": item["size"],
                            "verified": True,
                        }
                    )
                elif files:
                    published.append(
                        {
                            "final": target.final,
                            "staged": target.staged,
                            "kind": "dir",
                            "files": files,
                            "verified": True,
                        }
                    )
        except BaseException as exc:
            self.publish_errors.append(
                {"final": "", "error": f"publish_failed:{exc}"}
            )
            rollback_errors = rollback()
            for tmp, _dst, _data, _rel in pending:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            if jpath is not None and not rollback_errors:
                self.discard_journal(jpath)
            # R18-FIX — 切换失败：隔离标记一起撤销（这一批没有切换）。
            self._set_batch_isolation_phase(isolation_marker, "aborted")
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return []

        if not keep_journal and jpath is not None:
            if not self.discard_journal(jpath):
                self.publish_errors.append(
                    {"final": str(jpath), "error": "journal_unlink_failed"}
                )
                rollback()
                self._set_batch_isolation_phase(isolation_marker, "aborted")
                return []

        # R18-FIX — 这一批切换完成：把隔离标记标成 committed（保留为
        # 证据，不再挡住别的任务）。
        self._set_batch_isolation_phase(isolation_marker, "committed")

        # R9-FIX (§3.1) — the expected manifest is the one computed from
        # the published bytes **before** the switch.  It is never rebuilt
        # from the live final after publication, so a concurrent writer
        # changing the final cannot make the observation agree with it.
        self.published_manifest = expected
        # R11-FIX (§3.4) — remember what this endpoint published: a later
        # rollback of this endpoint must never undo these bytes (F).
        for final_key, entry in expected.items():
            if entry.get("kind") == "file":
                if entry.get("sha256"):
                    self._published_digests[final_key] = str(entry["sha256"])
            elif entry.get("kind") == "dir":
                self._published_files[final_key] = {
                    str(rel): str(sha) for rel, sha in (entry.get("files") or {}).items()
                }
        return published

    def rollback_publication(self) -> list[dict]:
        """Roll back the last successful publish (R9 §3.2 / R10 §3.3).

        Conditional batch rollback: a target is restored/removed only when
        its current bytes are exactly the bytes this batch published.
        Returns per-target action records (including skipped_unknown_author)
        so the caller never treats a skipped target as a clean rollback.
        """
        results: list[dict] = []
        errors: list[dict] = []
        for record in reversed(getattr(self, "_publish_backups", []) or []):
            dst = record["dst"]
            try:
                if record.get("new_sha256") is not None:
                    try:
                        current = (
                            _sha256_bytes(dst.read_bytes()) if dst.is_file() else None
                        )
                    except OSError:
                        current = None
                    if current != record.get("new_sha256"):
                        results.append(
                            {
                                "final": str(dst),
                                "action": "skipped_unknown_author",
                            }
                        )
                        continue
                    # R11-FIX (§3.4) — the inode captured by the switch is
                    # the second half of the credential: the same digest
                    # written by somebody else is not ours to undo (F).
                    new_stat = record.get("new_stat")
                    if (
                        not isinstance(new_stat, dict)
                        or self._stat_fields(dst) != new_stat
                    ):
                        results.append(
                            {
                                "final": str(dst),
                                "action": "skipped_unknown_author",
                            }
                        )
                        continue
                if record["existed"]:
                    if record["is_dir"]:
                        if dst.is_symlink() or dst.is_file():
                            dst.unlink()
                        elif dst.exists():
                            shutil.rmtree(dst)
                        shutil.copytree(record["backup"], dst)
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        data = record["backup"].read_bytes()
                        tmp = dst.with_name(
                            f".foreman-rollback-{dst.name}.{os.getpid()}"
                        )
                        with open(tmp, "wb") as stream:
                            stream.write(data)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(tmp, dst)
                    results.append({"final": str(dst), "action": "restored"})
                else:
                    if dst.is_dir():
                        shutil.rmtree(dst)
                    elif dst.exists() or dst.is_symlink():
                        dst.unlink()
                    results.append({"final": str(dst), "action": "removed"})
            except OSError as exc:
                error = {"final": str(dst), "error": f"rollback_failed:{exc}"}
                errors.append(error)
                results.append({"final": str(dst), "action": "failed", **error})
        return results
