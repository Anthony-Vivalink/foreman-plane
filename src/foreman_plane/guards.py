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
import fcntl
import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .isolation import paths_overlap
from .release_pin import (
    Release,
    ReleaseError,
    ReleaseSource,
    dependencies_from_mapping,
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
    #: Dependency groups (the configuration files / shared helper modules).
    release_dependencies: list[ReleaseSource] = field(default_factory=list)
    #: The labels a usable release has to provide.
    release_required_labels: list[str] = field(default_factory=list)
    #: Whether the real probes (import / model / reject / finalize) run.
    #: The production configuration turns them on — a release that does
    #: not work is not a usable release.
    release_probes: bool = False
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
              "root": "<HOME>/foreman-tasks/releases",
              "sources": {"wrapper": "<HOME>/foreman-tasks/agents/run_cli_agent.sh"},
              "package": "<HOME>/foreman-tasks/venv/.../foreman_plane",
              "rewrite_paths": true
            },
            "task_ids": {
              "idmap": "<HOME>/foreman-tasks/idmap.json",
              "validated": "<HOME>/foreman-tasks/idmap.validated.json",
              "final_dir": "<HOME>/foreman-tasks/home/final_numbers"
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
            out.release_dependencies = dependencies_from_mapping(
                release.get("dependencies")
            )
            required = release.get("required_labels")
            if isinstance(required, (list, tuple, set)):
                out.release_required_labels = [str(item) for item in required]
            out.release_probes = bool(release.get("probes", False))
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
        required = list(
            dict.fromkeys(
                list(self.settings.release_required_labels)
                + [source.label for source in self.settings.release_dependencies]
            )
        )
        root = Path(str(self.settings.release_root))
        published = (
            {path.name for path in root.iterdir() if path.is_dir()}
            if root.is_dir()
            else set()
        )
        try:
            release = resolve_release(
                str(self.settings.release_root),
                list(self.settings.release_sources),
                package=self.settings.release_package,
                dependencies=list(self.settings.release_dependencies),
                rewrite_paths=self.settings.release_rewrite_paths,
                required_labels=required,
                probes=self.settings.release_probes,
            )
        except ReleaseError as exc:
            message = str(exc)
            if message.startswith("release_invalidated"):
                raise GuardError(message) from exc
            raise GuardError(f"release_build_failed:{exc}") from exc
        problems = verify_release(release, required_labels=required)
        if problems:
            raise GuardError("release_invalid:" + ",".join(problems))
        if self.settings.release_package is not None:
            drift = package_drift(release, self.settings.release_package.path)
            if drift:
                raise GuardError(f"release_drift:{drift}")
        return ReleaseOutcome(
            release=release,
            token_map=release.token_map(),
            reused=release.release_id in published,
        )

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


def _create_lock_file(path: Path, payload: bytes) -> bool:
    """Publish a complete lock file atomically, or report it exists.

    R9-FIX (§3.3) — the old code created the lock with ``O_EXCL`` and
    then wrote its payload; a failed write left a half-written lock and
    the cleanup unlinked the path unconditionally (possibly a successor's
    fresh lock).  Here the payload is written and synced to a private
    temporary file and linked into place atomically: the lock only ever
    appears with its complete payload.
    """
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    )
    fd = -1
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _unlink_if_same(path: Path, raw: bytes | None) -> None:
    """Remove ``path`` only when it still holds the exact stale bytes.

    R8-FIX (M5) — compare-then-unlink was a TOCTOU race: another guard
    could replace the stale file between ``read_bytes`` and ``unlink``
    and lose its fresh lock.  R9-FIX (§3.3) — serialise the cleanup with
    an advisory lock, re-check the bytes under it, rename the inspected
    file aside, and restore a successor's lock with an atomic ``link``
    (never deleting it when a third lock appeared).
    """
    if raw is None:
        return
    cleanup = path.with_name(f".{path.name}.cleanup-lock")
    cfd = -1
    try:
        cfd = os.open(cleanup, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            # R10-FIX (§3.3) — cleanup must not silently give up on
            # contention (that leaked the stale lock and the cleanup
            # fd forever).  The critical section is a few syscalls.
            fcntl.flock(cfd, fcntl.LOCK_EX)
        except OSError:
            return
        try:
            current = path.read_bytes()
        except OSError:
            return
        if current != raw:
            return
        tmp = path.with_name(
            f".{path.name}.stale-{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
        )
        try:
            os.rename(path, tmp)
        except OSError:
            return
        try:
            moved = tmp.read_bytes()
        except OSError:
            moved = None
        if moved == raw:
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        # A successor slipped in between the re-check and the rename.
        # Restore it atomically if nobody else took the path meanwhile;
        # otherwise leave the moved file in place as evidence.
        try:
            os.link(tmp, path)
        except OSError:
            pass
        else:
            try:
                tmp.unlink()
            except OSError:
                pass
    finally:
        if cfd >= 0:
            try:
                fcntl.flock(cfd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(cfd)
            except OSError:
                pass


# ----------------------------------------------------------------------
# resource guard
# ----------------------------------------------------------------------
class ResourceGuard:
    """Makes the production writes mutually exclusive per resource.

    A *resource* is the artefact the card writes (the acceptance path and
    every path of the write set of the card).  Two instances that
    dispatch the same card compete for the same lock; the loser is
    refused instead of writing the same file.

    R6-FIX (M5) — three properties of the lock:

    * **per dispatch** — the locks a dispatch takes are tracked *per
      dispatch*, so a refused dispatch releases **its own** locks only.
      The old code kept one table per instance and released the whole
      table in a ``finally``: a refusal (or the end of a second
      dispatch) unlocked the resources of the first one, and a third
      dispatch (C) could take a resource while its holder (A) was still
      running;
    * **ownership checked** — a lock is only removed when it still
      belongs to the owner that took it;
    * **directory overlap** — a card that writes ``/srv/app`` and a card
      that writes ``/srv/app/report.json`` compete for the same lock:
      the parent directory and the child path are mutually exclusive.
    """

    def __init__(self, settings: GuardSettings, *, stale_after_s: int = 3600) -> None:
        self.settings = settings
        self.stale_after_s = stale_after_s
        # resource key -> lock path (the locks this instance holds)
        self._held: dict[str, Path] = {}
        # R8-FIX (M5) — the namespace lock is held per **thread**, not per
        # guard instance.  ``ResourceGuard`` is shared by every dispatch of
        # the plane; an instance-level depth let a second thread of the
        # same process believe it already held the namespace and enter
        # while the first thread was between the scan and the creation.
        self._local = threading.local()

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

    def _overlapping_lock(
        self,
        resource: str,
        own: Path | None = None,
        owner: str | None = None,
    ) -> str | None:
        """The resource of a held lock that overlaps ``resource``.

        The lock files carry the resource they guard, so a directory and
        a path inside it can be recognised as the same production
        resource (R6-FIX · M5).
        """
        lock_dir = Path(str(self.settings.lock_dir))
        if not lock_dir.is_dir():
            return None
        try:
            candidates = sorted(lock_dir.glob("resource-*.lock"))
        except OSError:  # pragma: no cover - defensive
            return None
        for candidate in candidates:
            if own is not None and candidate == own:
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = None
            if not isinstance(payload, dict):
                # R7-FIX (M5) — a lock file we cannot read is an unknown
                # holder, not an absent one: fail closed unless it is
                # stale.  Skipping it let a half-written lock (or a
                # corrupt file) be ignored and two instances enter.
                if not self._is_stale(candidate):
                    return str(candidate)
                continue
            other = str(payload.get("resource") or "")
            if not other:
                if not self._is_stale(candidate):
                    return str(candidate)
                continue
            if owner is not None and str(payload.get("owner") or "") == str(owner):
                # our own lock — the same dispatch may write a directory
                # and a file inside it
                continue
            # R7-FIX (M5) — the staleness has to be checked **before**
            # the conflict check: a lock of an instance that died keeps
            # its resource locked for ever otherwise (the old code never
            # reached ``_is_stale`` from this scan).
            if self._is_stale(candidate):
                continue
            if paths_overlap(other, resource):
                return other
        return None

    @contextmanager
    def _namespace(self, timeout_s: float = 5.0):
        """Serialise the scan-and-create of the resource locks.

        Scanning the overlapping locks and creating the lock file with
        ``O_EXCL`` are two steps; between them another instance can take
        a parent directory (or a child path) and both instances end up
        holding a lock for the same production tree (R7-FIX · M5).

        Every instance of the guard takes this short lived namespace lock
        around the scan **and** the creation, so the two steps happen as
        one.  The namespace lock is re-entrant inside one guard (the
        batch acquisition calls the single acquisition).
        """
        if not self.enabled:
            yield False
            return
        depth = getattr(self._local, "namespace_depth", 0)
        if depth:
            # this **thread** already holds the namespace — the scan and
            # the creation are atomic with respect to other guards
            self._local.namespace_depth = depth + 1
            try:
                yield True
            finally:
                self._local.namespace_depth = depth
            return
        lock_dir = Path(str(self.settings.lock_dir))
        path = lock_dir / ".resource-namespace.lock"
        deadline = time.monotonic() + timeout_s
        acquired = False
        token = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
        payload = json.dumps(
            {"pid": os.getpid(), "token": token, "at": time.time()},
            ensure_ascii=False,
        ).encode("utf-8")
        while True:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if _create_lock_file(path, payload):
                    acquired = True
                    break
                raw = None
                try:
                    raw = path.read_bytes()
                except OSError:
                    raw = None
                if self._is_stale(path):
                    _unlink_if_same(path, raw)
                    continue
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            except OSError:
                break
        self._local.namespace_depth = 1
        try:
            yield acquired
        finally:
            self._local.namespace_depth = 0
            if acquired:
                try:
                    raw = path.read_bytes()
                    content = json.loads(raw.decode("utf-8"))
                    if content.get("token") == token:
                        _unlink_if_same(path, raw)
                except (OSError, ValueError):
                    pass

    def acquire(self, resource: str, *, owner: str | None = None) -> Path | None:
        """Acquire the lock of one resource.

        Returns:
            The lock path, or ``None`` when the resource is not locked
            (guards disabled).

        Raises:
            GuardError: Another instance holds the lock (or a lock of a
                resource that overlaps it — a parent directory or a path
                inside it).
        """
        if not self.enabled or not resource:
            return None
        path = self._lock_path(resource)
        # R7-FIX (M5) — the scan of the overlapping locks and the
        # ``O_EXCL`` creation of the lock file happen **inside** the
        # namespace lock: without it another instance can take a parent
        # directory (or a child path) between the two steps and both
        # instances end up writing the same production tree.
        with self._namespace() as namespace_ok:
            if not namespace_ok:
                raise GuardError("resource_namespace_busy") from None
            # R6-FIX (M5) — a directory and a path inside it are the same
            # production resource: the lock of the parent directory blocks
            # the file inside it and the other way round.  The old code
            # compared only the exact key, so two cards could write the
            # same bytes of the production tree at the same time.
            overlapping = self._overlapping_lock(resource, own=path, owner=owner)
            if overlapping is not None:
                raise GuardError(f"resource_busy:{resource}") from None
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {
                    "resource": str(resource),
                    "pid": os.getpid(),
                    "owner": str(owner or ""),
                    "at": time.time(),
                },
                ensure_ascii=False,
            )
            raw_payload = payload.encode("utf-8")
            for _attempt in range(2):
                try:
                    created = _create_lock_file(path, raw_payload)
                except OSError:
                    raise GuardError(f"resource_lock_failed:{resource}") from None
                if created:
                    self._held[str(resource)] = path
                    return path
                if self._is_stale(path):
                    try:
                        raw = path.read_bytes()
                    except OSError:
                        raw = None
                    _unlink_if_same(path, raw)
                    continue
                raise GuardError(f"resource_busy:{resource}") from None
            raise GuardError(f"resource_busy:{resource}")

    def acquire_many(
        self, resources: Iterable[str], *, owner: str | None = None
    ) -> list[Path]:
        """Acquire the locks of **every** resource of one dispatch.

        The locks are taken one after the other; when one of them is
        busy, the locks this call already took are given back — and
        **only** those: the locks of another dispatch that runs in the
        same process stay untouched (R6-FIX · M5).

        Raises:
            GuardError: One of the resources is busy.
        """
        taken: list[Path] = []
        if not self.enabled:
            return taken
        resources = [resource for resource in resources if resource]
        if not resources:
            return taken
        # R7-FIX (M5) — the **whole** write set is reserved inside one
        # namespace critical section.  The previous code scanned outside
        # the lock and then acquired one by one, so another instance could
        # slip in between two items of the same batch.  The namespace lock
        # is re-entrant, so the per-item ``acquire`` below stays cheap.
        with self._namespace() as namespace_ok:
            if not namespace_ok:
                raise GuardError("resource_namespace_busy") from None
            try:
                for resource in resources:
                    path = self.acquire(resource, owner=owner)
                    if path is not None:
                        taken.append(path)
            except BaseException:
                # R7-FIX (M5) — an I/O error (not only GuardError) must
                # not leave the locks of the previous resources behind:
                # the caller never got the list.
                self.release_paths(taken, owner=owner)
                raise
        return taken

    def release_paths(
        self, paths: Iterable[Path], *, owner: str | None = None
    ) -> list[Path]:
        """Give the given locks back — and only those.

        A lock whose payload belongs to another owner is **not**
        removed: the release checks the ownership of the lock file
        before it unlinks it (R6-FIX · M5).
        """
        released: list[Path] = []
        for path in paths:
            key = self._key_of(path)
            try:
                raw = Path(path).read_bytes()
            except OSError:
                raw = None
            try:
                payload = json.loads(raw.decode("utf-8")) if raw is not None else {}
            except (ValueError, UnicodeDecodeError):
                payload = {}
            if owner is not None and str(payload.get("owner") or "") != str(owner):
                # not our lock — leave it alone
                continue
            # R7-FIX (M5) — the lock file carries the pid of the instance
            # that created it: when our lock was taken over (a stale lock
            # is removed and created again) the file on disk belongs to
            # somebody else now and must not be unlinked by us.
            pid = payload.get("pid")
            try:
                foreign = pid is not None and int(pid) != os.getpid()
            except (TypeError, ValueError):
                foreign = False
            if foreign:
                continue
            _unlink_if_same(Path(path), raw)
            if Path(path).exists():
                continue
            if key is not None:
                self._held.pop(key, None)
            released.append(Path(path))
        return released

    @staticmethod
    def _key_of(path: Path) -> str | None:
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        key = payload.get("resource")
        return str(key) if key else None

    def release(self) -> None:
        """Release every lock this instance holds."""
        for path in list(self._held.values()):
            try:
                raw = Path(path).read_bytes()
            except OSError:
                continue
            _unlink_if_same(Path(path), raw)
        self._held.clear()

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
        ).encode("utf-8")
        # R10-FIX (§3.3) — the claim is published with its complete
        # payload atomically (temp + fsync + link), never O_EXCL + write.
        if not _create_lock_file(self.path, payload):
            raise GuardError("attempt_already_claimed")
        self._payload = payload
        self.claimed = True

    def release(self) -> None:
        """Give the claim back (the attempt is over)."""
        if not self.claimed:
            return
        _unlink_if_same(self.path, getattr(self, "_payload", None))
        self.claimed = False
