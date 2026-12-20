"""Dispatch guards (R3-FIX · P0-1 / P0-2).

Three guards sit between the gate and the execution body of a dispatch:

* :class:`ReleaseGuard` — pins the executor (wrapper, decision scripts,
  router dependencies, the run package and the key configuration) into an
  **immutable, content addressed release**.  The attempt runs the pinned
  copies; a version switch of the live files never reaches a running
  order.  A missing file, a digest mismatch, a writable copy or a path
  outside the release **refuses the dispatch** — there is no silent
  fallback to the live files.
* :class:`TaskIdGuard` — checks that the dispatching agent owns the task
  number (the reserved slot ranges are exclusive) and registers the
  **final number exactly once**.  A broken idmap falls back to the
  validated copy; when neither is usable the plane **stops dispatching**.
* :class:`ResourceGuard` — makes the production writes **mutually
  exclusive per resource** (the acceptance artefact of the card) and
  claims the attempt **atomically** (``O_EXCL``), so two instances that
  compete for the same task id can never write the same artefact.

Every guard is **configuration driven**: without configuration the guard
is inert and the plane behaves exactly as before (grey).
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .release_pin import (
    Release,
    ReleaseError,
    ReleaseSource,
    hash_tree,
    package_drift,
    resolve_release,
    sources_from_mapping,
    verify_release,
)
from .taskid_registry import (
    FinalNumberConflict,
    FinalNumberRegistry,
    TaskIdRegistry,
    TaskIdRegistryError,
    check_owner,
    load_registry,
)

__all__ = [
    "GuardError",
    "GuardSettings",
    "ReleaseGuard",
    "ReleaseOutcome",
    "ResourceGuard",
    "TaskIdGuard",
    "TaskIdOutcome",
]


class GuardError(RuntimeError):
    """A guard refused the dispatch — the caller must not run the task."""


# ----------------------------------------------------------------------
# settings
# ----------------------------------------------------------------------
@dataclass
class GuardSettings:
    """The guard configuration of one plane instance."""

    #: Release pinning.
    release_root: str | None = None
    release_sources: list[ReleaseSource] = field(default_factory=list)
    release_package: ReleaseSource | None = None
    release_rewrite_paths: bool = True
    #: Task numbers.
    idmap_path: str | None = None
    validated_idmap_path: str | None = None
    final_number_dir: str | None = None
    #: Locks.
    lock_dir: str | None = None

    @property
    def release_enabled(self) -> bool:
        """Whether the release pinning is configured."""
        return bool(self.release_root) and bool(self.release_sources)

    @property
    def task_ids_enabled(self) -> bool:
        """Whether the task-number checks are configured."""
        return bool(self.idmap_path) and bool(self.final_number_dir)

    @classmethod
    def from_settings(
        cls,
        settings: Mapping[str, Any] | None,
        home: str | os.PathLike[str] | None = None,
    ) -> "GuardSettings":
        """Read the guard settings out of the home settings.

        The two blocks are optional::

            "exec_release": {
              "root": "/root/foreman-tasks/releases",
              "sources": {"wrapper": "/root/foreman-tasks/agents/run_cli_agent.sh"},
              "package": "/root/foreman-tasks/venv/.../foreman_plane",
              "rewrite_paths": true
            },
            "task_ids": {
              "idmap": "/root/foreman-tasks/idmap.json",
              "validated": "/root/foreman-tasks/idmap.validated.json",
              "final_dir": "/root/foreman-tasks/home/final_numbers"
            }

        Args:
            settings: The home settings (``None`` → no guards).
            home: The foreman home (used for the default lock directory).

        Returns:
            The effective guard settings.
        """
        out = cls()
        settings = settings or {}
        release = settings.get("exec_release")
        if isinstance(release, Mapping):
            root = str(release.get("root") or "").strip()
            if root:
                out.release_root = root
            out.release_sources = sources_from_mapping(release.get("sources"))
            package = str(release.get("package") or "").strip()
            if package:
                kind = "dir" if Path(package).is_dir() else "file"
                out.release_package = ReleaseSource(label="run_package", path=package, kind=kind)
            out.release_rewrite_paths = bool(release.get("rewrite_paths", True))
        task_ids = settings.get("task_ids")
        if isinstance(task_ids, Mapping):
            out.idmap_path = str(task_ids.get("idmap") or "").strip() or None
            out.validated_idmap_path = str(task_ids.get("validated") or "").strip() or None
            out.final_number_dir = str(task_ids.get("final_dir") or "").strip() or None
        locks = settings.get("locks")
        if isinstance(locks, Mapping):
            out.lock_dir = str(locks.get("dir") or "").strip() or None
        if not out.lock_dir and home:
            out.lock_dir = str(Path(home).expanduser() / "locks")
        return out


# ----------------------------------------------------------------------
# release guard
# ----------------------------------------------------------------------
@dataclass
class ReleaseOutcome:
    """The result of one release preparation."""

    release: Release
    token_map: dict[str, str] = field(default_factory=dict)
    drift: str | None = None
    reused: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation for the ledger."""
        return {
            "release_id": self.release.release_id,
            "root": str(self.release.root),
            "files": [entry.to_dict() for entry in self.release.entries],
            "token_map": dict(self.token_map),
            "drift": self.drift,
            "reused": self.reused,
        }


class ReleaseGuard:
    """Pins the executor into an immutable release.

    The release is content addressed: unchanged live files map to the
    already published release, changed files produce a **new** release.
    A running order keeps its own release for its whole life, so a
    version switch during the copy, during the run or before the finalize
    never changes the code of that order.
    """

    def __init__(self, settings: GuardSettings) -> None:
        self.settings = settings

    @property
    def enabled(self) -> bool:
        """Whether the release pinning is active."""
        return self.settings.release_enabled

    def prepare(self) -> ReleaseOutcome:
        """Resolve, verify and pin the release.

        Returns:
            The outcome with the token map for the argv.

        Raises:
            GuardError: The release is missing, unverifiable or the run
                package drifted — the dispatch must be refused.
        """
        if not self.enabled:
            raise GuardError("release_not_configured")
        try:
            release = resolve_release(
                str(self.settings.release_root),
                list(self.settings.release_sources),
                package=self.settings.release_package,
                rewrite_paths=self.settings.release_rewrite_paths,
            )
        except ReleaseError as exc:
            raise GuardError(f"release_build_failed:{exc}") from exc
        problems = verify_release(release)
        if problems:
            raise GuardError("release_invalid:" + ",".join(problems))
        if self.settings.release_package is not None:
            drift = package_drift(release, self.settings.release_package.path)
            if drift:
                raise GuardError(f"release_drift:{drift}")
        return ReleaseOutcome(release=release, token_map=release.token_map())

    def check_drift(self, outcome: ReleaseOutcome) -> str | None:
        """Whether the live run package changed since the release.

        The order itself is **not** affected (it runs the pinned copies and
        the plane runs the code it imported), so the drift is reported as
        evidence instead of failing the verdict.
        """
        if self.settings.release_package is None:
            return None
        return package_drift(outcome.release, self.settings.release_package.path)


def running_package_digest() -> str:
    """Digest of the **running** plane package (the imported code)."""
    try:
        return hash_tree(Path(__file__).resolve().parent)
    except OSError:
        return ""


# ----------------------------------------------------------------------
# task id guard
# ----------------------------------------------------------------------
@dataclass
class TaskIdOutcome:
    """The result of the task-number checks."""

    registry: TaskIdRegistry
    owner: str | None = None
    final_number: str | None = None
    registered: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation for the ledger."""
        return {
            "idmap_source": self.registry.source,
            "owner": self.owner,
            "final_number": self.final_number,
            "registered": self.registered,
            "reserved_ranges": self.registry.reserved_ranges(),
        }


class TaskIdGuard:
    """Checks the ownership of a task number and registers the final one."""

    def __init__(self, settings: GuardSettings) -> None:
        self.settings = settings
        self._registry: TaskIdRegistry | None = None

    @property
    def enabled(self) -> bool:
        """Whether the task-number checks are active."""
        return self.settings.task_ids_enabled

    def registry(self) -> TaskIdRegistry:
        """The validated registry (loaded once per plane instance).

        Raises:
            GuardError: Neither the idmap nor the validated copy is
                usable — the plane must **stop dispatching**.
        """
        if self._registry is None:
            try:
                self._registry = load_registry(
                    str(self.settings.idmap_path),
                    str(self.settings.validated_idmap_path)
                    if self.settings.validated_idmap_path
                    else None,
                )
            except TaskIdRegistryError as exc:
                raise GuardError(f"idmap_unusable:{exc}") from exc
        return self._registry

    def admit(
        self,
        task_id: str | None,
        agent: str,
        *,
        slot: int | None = None,
        attempt_id: str | None = None,
    ) -> TaskIdOutcome:
        """Admit a dispatch and register its final number.

        Raises:
            GuardError: The agent does not own the number, or the number
                is already registered by somebody else.
        """
        if not self.enabled:
            raise GuardError("task_ids_not_configured")
        registry = self.registry()
        if not task_id:
            return TaskIdOutcome(registry=registry)
        reason = check_owner(registry, task_id, agent)
        if reason:
            raise GuardError(reason)
        owner = registry.owner_of(task_id)
        outcome = TaskIdOutcome(registry=registry, owner=owner)
        finals = FinalNumberRegistry(str(self.settings.final_number_dir), registry=registry)
        try:
            record = finals.claim(task_id, agent, slot=slot, attempt_id=attempt_id)
        except FinalNumberConflict as exc:
            raise GuardError(str(exc)) from exc
        outcome.final_number = record.task_id
        outcome.registered = True
        return outcome


# ----------------------------------------------------------------------
# resource guard
# ----------------------------------------------------------------------
class ResourceGuard:
    """Makes the production writes mutually exclusive per resource.

    A *resource* is the artefact the card writes (the acceptance path).
    Two instances that dispatch the same card compete for the same lock;
    the loser is refused instead of writing the same file.
    """

    def __init__(self, settings: GuardSettings, *, stale_after_s: int = 3600) -> None:
        self.settings = settings
        self.stale_after_s = stale_after_s
        self._held: list[Path] = []

    @property
    def enabled(self) -> bool:
        """Whether the resource locks are active."""
        return bool(self.settings.lock_dir)

    def _lock_path(self, key: str) -> Path:
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]
        return Path(str(self.settings.lock_dir)) / f"resource-{digest}.lock"

    def _is_stale(self, path: Path) -> bool:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        pid = payload.get("pid")
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except OSError as exc:
                if exc.errno == errno.ESRCH:
                    return True
            else:
                return False
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return True
        return age > self.stale_after_s

    def acquire(self, resource: str) -> Path | None:
        """Acquire the lock of one resource.

        Returns:
            The lock path, or ``None`` when the resource is not locked
            (guards disabled).

        Raises:
            GuardError: Another instance holds the lock.
        """
        if not self.enabled or not resource:
            return None
        path = self._lock_path(resource)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"resource": str(resource), "pid": os.getpid(), "at": time.time()},
            ensure_ascii=False,
        )
        for _attempt in range(2):
            try:
                handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                if self._is_stale(path):
                    try:
                        path.unlink()
                    except OSError:
                        pass
                    continue
                raise GuardError(f"resource_busy:{resource}") from None
            else:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                self._held.append(path)
                return path
        raise GuardError(f"resource_busy:{resource}")

    def release(self) -> None:
        """Release every lock this instance holds."""
        while self._held:
            path = self._held.pop()
            try:
                path.unlink()
            except OSError:
                pass

    def __enter__(self) -> "ResourceGuard":
        """Enter the context (the locks are released on exit)."""
        return self

    def __exit__(self, *_exc: Any) -> None:
        """Release the locks."""
        self.release()


class AttemptClaim:
    """An atomic claim of one attempt directory.

    The claim file is created with ``O_EXCL``: the first instance wins,
    every other instance sees the file and refuses the dispatch.  Two
    planes that compete for the same task id therefore cannot both run
    it.
    """

    CLAIM_NAME = ".claim"

    def __init__(self, attempt_dir: str | os.PathLike[str]) -> None:
        self.attempt_dir = Path(attempt_dir)
        self.path = self.attempt_dir / self.CLAIM_NAME
        self.claimed = False

    def acquire(self, task_id: str | None, agent: str) -> None:
        """Claim the attempt.

        Raises:
            GuardError: The attempt was already claimed.
        """
        try:
            self.attempt_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GuardError(f"attempt_dir_not_writable:{exc}") from exc
        payload = json.dumps(
            {
                "task_id": task_id,
                "agent": agent,
                "pid": os.getpid(),
                "at": time.time(),
            },
            ensure_ascii=False,
        )
        try:
            handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            raise GuardError("attempt_already_claimed") from None
        except OSError as exc:
            raise GuardError(f"attempt_claim_failed:{exc}") from exc
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
        self.claimed = True

    def release(self) -> None:
        """Give the claim back (the attempt is over)."""
        if not self.claimed:
            return
        try:
            self.path.unlink()
        except OSError:
            pass
        self.claimed = False
