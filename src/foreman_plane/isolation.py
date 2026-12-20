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
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

__all__ = [
    "Isolation",
    "Target",
    "WriteSet",
    "build_write_set",
    "parse_acceptance_path",
    "paths_overlap",
    "staged_path_for",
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

#: Sub directory that holds the bytes of a rejected (unauthorised) write.
REJECT_DIRNAME = "rejected"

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


def _normalise(path: str) -> str:
    return os.path.normpath(path)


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
        if _is_under(_normalise(str(staged)), _normalise(str(attempt))):
            return str(staged)
        # a relative path that escapes the working directory (``../x``)
        # must not escape the isolation area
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

    seen: set[str] = set()
    targets: list[Target] = []
    for literal, declared in entries:
        relative = not os.path.isabs(literal)
        final = _normalise(literal if not relative else os.path.join(base, literal))
        if final in seen:
            continue
        seen.add(final)
        targets.append(
            Target(
                literal=literal,
                relative=relative,
                final=final,
                key=_real_key(final),
                staged="",  # filled in below (the attempt dir is needed)
                declared=declared,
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
                if other.declared and _is_under(target.final, other.final) and other.final != target.final:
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
        #: The errors of the last publish (a write that failed).
        self.publish_errors: list[dict] = []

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
    def snapshot(self, write_set: WriteSet) -> dict[str, dict]:
        """The state of every final target **before** the body runs."""
        snapshot: dict[str, dict] = {}
        for target in write_set.targets:
            if target.scope:
                continue
            final = Path(target.final)
            entry: dict = {"exists": False, "sha256": None, "size": None, "copy": None}
            if final.is_file():
                try:
                    data = final.read_bytes()
                except OSError:
                    data = b""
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
            if target.scope:
                continue
            entry = snapshot.get(target.final)
            if entry is None:
                continue
            final = Path(target.final)
            if not final.exists():
                if entry.get("exists"):
                    changed.append(
                        {
                            "final": target.final,
                            "kind": "removed",
                            "sha256": None,
                            "size": None,
                            "previous_sha256": entry.get("sha256"),
                        }
                    )
                continue
            if not final.is_file():
                continue
            try:
                data = final.read_bytes()
            except OSError:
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
                    }
                )
        return changed

    # ------------------------------------------------------------------
    # the rollback (an unauthorised generation leaves nothing behind)
    # ------------------------------------------------------------------
    def restore(
        self, write_set: WriteSet, snapshot: dict[str, dict], changes: Iterable[dict]
    ) -> list[dict]:
        """Undo the writes of a generation that is no longer authorised."""
        restored: list[dict] = []
        for change in changes:
            final = Path(str(change.get("final") or ""))
            if not str(final):
                continue
            entry = snapshot.get(str(final)) or {}
            # R6-FIX (M3) — only undo bytes that are **ours**.  When the
            # content on disk is not the content this generation wrote,
            # somebody else (the new winner) wrote it in the meantime:
            # restoring the old snapshot would destroy the content of the
            # winner.  The old code restored first and quarantined after,
            # so the evidence it kept was the *restored* content and not
            # the rejected bytes.
            expected = change.get("sha256")
            if expected is not None and final.is_file():
                try:
                    current = _sha256_bytes(final.read_bytes())
                except OSError:
                    current = None
                if current is not None and current != expected:
                    restored.append(
                        {"final": str(final), "action": "skipped_unknown_author"}
                    )
                    continue
            try:
                if not entry.get("exists"):
                    # the target did not exist before the attempt → the
                    # bytes of the old generation must not survive
                    if final.is_file():
                        final.unlink()
                        restored.append({"final": str(final), "action": "removed"})
                    continue
                copy = entry.get("copy")
                if not copy or not Path(str(copy)).is_file():
                    continue
                data = Path(str(copy)).read_bytes()
                final.parent.mkdir(parents=True, exist_ok=True)
                tmp = final.with_name(f".foreman-rollback-{final.name}.{os.getpid()}")
                tmp.write_bytes(data)
                os.replace(tmp, final)
                restored.append({"final": str(final), "action": "restored"})
            except OSError:
                continue
        return restored

    def quarantine(self, changes: Iterable[dict]) -> list[dict]:
        """Keep the bytes of a rejected write as evidence."""
        kept: list[dict] = []
        for change in changes:
            final = Path(str(change.get("final") or ""))
            if not str(final) or not final.is_file():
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
    def seed(self, write_set: WriteSet, skip: Iterable[str] = ()) -> dict[str, str]:
        """Copy the current content of the final targets into the isolation.

        A body that reads a production file has to see the **current**
        content, not an empty file — otherwise the isolation would change
        what the task does.  The acceptance artefact is never seeded: it
        is the output of the task, and a seeded copy would let a stale
        artefact pass the acceptance.

        Returns:
            The staged path of every seeded file and the hash of its
            content (the publish step only writes a file the body
            changed).
        """
        skipped = {str(item) for item in skip}
        seeded: dict[str, str] = {}
        for target in write_set.targets:
            if target.scope or target.final in skipped:
                continue
            final = Path(target.final)
            if not final.is_file():
                continue
            staged = Path(target.staged)
            try:
                data = final.read_bytes()
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(data)
                seeded[target.staged] = _sha256_bytes(data)
            except OSError:
                continue
        return seeded

    # ------------------------------------------------------------------
    # the commit endpoint
    # ------------------------------------------------------------------
    def publish(self, write_set: WriteSet, seeded: dict[str, str] | None = None) -> list[dict]:
        """Copy the staged files to the final targets.

        Only a file the body actually wrote is published: a staged file
        whose content still equals the seeded content was not written by
        the body (it only read it), and publishing it would overwrite the
        production file with its own old content.

        Every file is written to a temporary name in the target
        directory and moved into place with :func:`os.replace`, so a
        reader never sees a half written artefact.
        """
        seeded = seeded or {}
        published: list[dict] = []
        # R6-FIX (M4) — a write that fails is **not** a success: the
        # error is collected and the caller turns it into a failed
        # commit.  The old code swallowed the ``OSError`` and returned a
        # short list, so a broken publish looked like a good one.
        self.publish_errors = []
        for target in write_set.targets:
            staged = Path(target.staged)
            if not staged.exists():
                continue
            if target.staged in seeded:
                try:
                    if _sha256_bytes(staged.read_bytes()) == seeded[target.staged]:
                        continue  # the body only read the file
                except OSError:
                    continue
            final = Path(target.final)
            try:
                final.parent.mkdir(parents=True, exist_ok=True)
                if staged.is_dir():
                    shutil.copytree(staged, final, dirs_exist_ok=True)
                    published.append(
                        {
                            "final": target.final,
                            "staged": target.staged,
                            "kind": "dir",
                            "verified": True,
                        }
                    )
                    continue
                data = staged.read_bytes()
                tmp = final.with_name(f".foreman-publish-{final.name}.{os.getpid()}")
                tmp.write_bytes(data)
                os.replace(tmp, final)
                # R6-FIX — observe the final target after the write: the
                # bytes that are really there must be the bytes we
                # published.
                try:
                    observed = _sha256_bytes(final.read_bytes())
                except OSError:
                    observed = None
                verified = observed == _sha256_bytes(data)
                if not verified:
                    self.publish_errors.append(
                        {"final": target.final, "error": "verify_mismatch"}
                    )
                published.append(
                    {
                        "final": target.final,
                        "staged": target.staged,
                        "kind": "file",
                        "sha256": _sha256_bytes(data),
                        "size": len(data),
                        "verified": verified,
                    }
                )
            except OSError as exc:
                self.publish_errors.append({"final": target.final, "error": str(exc)})
                continue
        return published
