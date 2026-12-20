"""Immutable, content-addressed release pinning for the executor code.

R3-FIX · P0-1 (2026-12-20)
===========================

Why
---
Before this module the plane copied the executor wrapper into the attempt
directory *best effort*: a failed copy silently fell back to the live
file, the copy was writable and shared between attempts, and the router /
decision scripts were only *fingerprinted* (never pinned).  A task that
rewrote the live executor while an attempt was running could therefore
still change what that attempt executed (incident T-916/T-917).

What
----
A **release** is a content addressed, read-only directory::

    <home>/releases/rel-<release_id>/
        manifest.json          # schema, release_id, per-file digests
        files/<label>...       # the pinned copies (files and trees)

``release_id`` is the sha256 over the sorted ``(relpath, sha256)`` pairs of
the **sources**, therefore:

* the same live files always map to the same release id → the same
  directory is reused (and verified) instead of piling up copies;
* switching the live files creates a *new* release id → a new directory.
  An attempt that already started keeps executing the old directory from
  beginning to end; a new attempt gets the new directory.

Guarantees
----------
* **Atomic publication** — the release is staged in a temporary directory
  and published with a single ``rename``; a half-written release is never
  visible under its final name.
* **No mixed version** — every source is hashed before the copy and again
  after it.  A source that changed while it was copied aborts the whole
  build (which is then retried); a published release therefore always
  contains one coherent version.
* **Read only** — files are 0444/0555, directories 0555: nothing can
  edit a published release in place.
* **Verifiable** — :func:`verify_release` re-hashes every file against the
  manifest and reports permission / path problems.  The caller (the
  runner) treats any problem as *refuse to run* — never as a silent
  fallback to the live files.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

#: Schema marker of the manifest written next to every release.
RELEASE_SCHEMA = "foreman-plane/release-manifest-v1"

#: Prefix of a release directory name (``rel-<16 hex chars>``).
RELEASE_DIR_PREFIX = "rel-"

#: Directory (inside a release) holding the pinned copies.
RELEASE_FILES_DIRNAME = "files"

#: Name of the manifest file.
RELEASE_MANIFEST_NAME = "manifest.json"

#: Permissions of a published release: nobody may write into it.
RELEASE_DIR_MODE = 0o555
RELEASE_FILE_MODE = 0o444
RELEASE_EXEC_MODE = 0o555

#: Number of build attempts before a release is declared unbuildable.
RELEASE_BUILD_RETRIES = 3

#: Names / patterns that are never pinned (build noise, backups).
RELEASE_EXCLUDES: tuple[str, ...] = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    ".pytest_cache",
    ".mypy_cache",
    "*.bak",
    "*.bak-*",
    "*.log",
)


class ReleaseError(RuntimeError):
    """Raised when a release cannot be built or does not verify."""


@dataclass(frozen=True)
class ReleaseSource:
    """One file or directory tree that has to be pinned into a release.

    Attributes:
        label: Name of the entry inside the release (``files/<label>``).
        path: Absolute path of the live file or directory.
        executable: Keep the executable bit on the copies.
        kind: ``"file"`` or ``"dir"``.
    """

    label: str
    path: str
    executable: bool = False
    kind: str = "file"

    @property
    def is_dir(self) -> bool:
        """Whether the source is a directory tree."""
        return self.kind == "dir"


@dataclass
class ReleaseFile:
    """One pinned file of a release."""

    label: str
    relpath: str
    source: str
    sha256: str
    size: int
    mode: int

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation for the manifest / ledger."""
        return {
            "label": self.label,
            "relpath": self.relpath,
            "source": self.source,
            "sha256": self.sha256,
            "size": self.size,
            "mode": self.mode,
        }


@dataclass
class Release:
    """A published, immutable release."""

    release_id: str
    root: Path
    entries: list[ReleaseFile] = field(default_factory=list)
    manifest: dict[str, Any] = field(default_factory=dict)

    @property
    def files(self) -> dict[str, ReleaseFile]:
        """The pinned files by label (the first entry wins per label)."""
        out: dict[str, ReleaseFile] = {}
        for entry in self.entries:
            out.setdefault(entry.label, entry)
        return out

    def path_for(self, label: str) -> str | None:
        """Absolute path of one pinned file (``None`` when absent)."""
        entry = self.files.get(label)
        if entry is None:
            return None
        return str(self.root / entry.relpath)

    def token_map(self) -> dict[str, str]:
        """``{live path: release path}`` — applied to the command argv.

        The live path of a pinned file is replaced by its copy inside the
        release, so the attempt never reads the live file again.  A pinned
        directory contributes one entry per file *and* one entry for the
        directory itself (references to the directory follow it).
        """
        out: dict[str, str] = {}
        for entry in self.entries:
            out[entry.source] = str(self.root / entry.relpath)
        for dir_path, dir_target in (self.manifest.get("dir_map") or {}).items():
            out[str(dir_path)] = str(dir_target)
        return out

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation for the ledger."""
        return {
            "release_id": self.release_id,
            "root": str(self.root),
            "files": [entry.to_dict() for entry in self.entries],
            "package": self.manifest.get("package"),
            "rewrite_paths": self.manifest.get("rewrite_paths"),
        }


# ----------------------------------------------------------------------
# hashing helpers
# ----------------------------------------------------------------------
def sha256_file(path: str | os.PathLike[str]) -> str:
    """sha256 of one file (streamed, never loads the whole file)."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _excluded(relpath: str) -> bool:
    """Whether a tree entry is build noise and must not be pinned."""
    parts = Path(relpath).parts
    for part in parts:
        for pattern in RELEASE_EXCLUDES:
            if fnmatch.fnmatch(part, pattern):
                return True
    return False


def tree_entries(root: str | os.PathLike[str]) -> list[tuple[str, Path]]:
    """``[(relative path, absolute path)]`` of a tree, sorted and filtered."""
    base = Path(root)
    out: list[tuple[str, Path]] = []
    for path in sorted(p for p in base.rglob("*") if p.is_file()):
        rel = str(path.relative_to(base))
        if _excluded(rel):
            continue
        out.append((rel, path))
    return out


def hash_tree(root: str | os.PathLike[str]) -> str:
    """Digest of a directory tree (relative path + file digest per file).

    Build noise (``__pycache__``, ``*.pyc``, backups) is excluded, so the
    digest only changes when the *content* changes.
    """
    base = Path(root)
    if not base.is_dir():
        return ""
    digest = hashlib.sha256()
    for rel, path in tree_entries(base):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _safe_label(label: str) -> str:
    """Turn a label into a safe file name (no path traversal)."""
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(label))
    cleaned = cleaned.strip("._") or "file"
    return cleaned


def _is_text(path: Path) -> bool:
    """Whether the file can be decoded as UTF-8 text (for rewriting)."""
    try:
        with open(path, "rb") as handle:
            chunk = handle.read(4096)
    except OSError:
        return False
    if b"\0" in chunk:
        return False
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _rewrite_paths(path: Path, mapping: dict[str, str]) -> bool:
    """Rewrite absolute source paths inside a copied text file.

    Args:
        path: The copy inside the release.
        mapping: ``{live absolute path: release absolute path}``.

    Returns:
        True when the file was rewritten.
    """
    if not mapping or not _is_text(path):
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    original = text
    for live, pinned in sorted(mapping.items(), key=lambda kv: len(kv[0]), reverse=True):
        if live and live in text:
            text = text.replace(live, pinned)
    if text == original:
        return False
    path.write_text(text, encoding="utf-8")
    return True


# ----------------------------------------------------------------------
# building
# ----------------------------------------------------------------------
def _plan(source: ReleaseSource) -> list[tuple[str, Path]]:
    """``[(relpath inside the release, live path)]`` of one source.

    .. deprecated::
        Use :func:`_plan_all` — the plan of a single source cannot know
        whether another source claims the same name.
    """
    return [(relpath, live) for _index, _source, relpath, live in _plan_all([source])]


def _plan_all(
    sources: Sequence[ReleaseSource],
) -> list[tuple[int, ReleaseSource, str, Path]]:
    """The deterministic plan of every source.

    Returns ``[(index, source, relpath inside the release, live path)]``.

    A **file keeps its original name** (``files/skill_router.py``) and a
    **directory keeps its original name** as well
    (``files/foreman_plane/...``).  The *label* is metadata only — it is
    recorded in the manifest, it is never used as a file name.

    Why it matters (2026-12-21 hotfix): with the label as the file name
    the pinned copy of ``skill_router.py`` was published as
    ``files/skill_router_py`` — the extension was gone, so
    ``import harness_rules`` (the sibling module) and ``import
    skill_router`` could not work, and every dispatch died in the first
    0.15 s with ``ModuleNotFoundError``.  The original names keep the
    snapshot importable and keep the wrapper's absolute references
    (``…/agents/skill_router.py``) pointing at a file that really exists.

    Two sources with the same name are disambiguated with the label
    (``files/<label>__<name>``), so a clash can never overwrite a pinned
    file.
    """
    used: set[str] = set()
    plan: list[tuple[int, ReleaseSource, str, Path]] = []
    for index, source in enumerate(sources):
        base = Path(source.path)
        name = base.name or _safe_label(source.label)
        if name in used:
            name = f"{_safe_label(source.label)}__{name}"
        used.add(name)
        if source.is_dir:
            for rel, path in tree_entries(base):
                plan.append(
                    (index, source, f"{RELEASE_FILES_DIRNAME}/{name}/{rel}", path)
                )
        else:
            plan.append((index, source, f"{RELEASE_FILES_DIRNAME}/{name}", base))
    return plan


def _dir_name(
    plan: Sequence[tuple[int, ReleaseSource, str, Path]], index: int
) -> str:
    """The directory name a source got inside ``files/``."""
    for _index, source, relpath, _live in plan:
        if _index != index or not source.is_dir:
            continue
        parts = Path(relpath).parts
        if len(parts) >= 2:
            return parts[1]
    return _safe_label("dir")


def _release_id(entries: dict[str, str]) -> str:
    """Content address of a release: sha256 over sorted (relpath, digest)."""
    digest = hashlib.sha256()
    for relpath in sorted(entries):
        digest.update(relpath.encode("utf-8"))
        digest.update(b"\0")
        digest.update(entries[relpath].encode("ascii"))
        digest.update(b"\n")
    return RELEASE_DIR_PREFIX + digest.hexdigest()[:16]


def _remove_tree(path: Path) -> None:
    """Remove a tree even when it is read only (chmod first)."""
    if not path.exists():
        return
    for child in path.rglob("*"):
        try:
            os.chmod(child, 0o700)
        except OSError:
            pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)


def _build_once(
    release_root: Path,
    sources: Sequence[ReleaseSource],
    package: ReleaseSource | None,
    rewrite_paths: bool,
) -> Release:
    """Build one release (single attempt)."""
    if not sources:
        raise ReleaseError("no_sources")

    all_sources = list(sources) + ([package] if package is not None else [])
    plan: list[tuple[int, ReleaseSource, str, Path]] = _plan_all(all_sources)
    before: dict[int, str] = {}
    digests_by_label: dict[str, str] = {}
    for index, source in enumerate(all_sources):
        base = Path(source.path)
        if source.is_dir:
            if not base.is_dir():
                raise ReleaseError(f"missing_source:{source.label}:{source.path}")
            before[index] = hash_tree(base)
        else:
            if not base.is_file():
                raise ReleaseError(f"missing_source:{source.label}:{source.path}")
            before[index] = sha256_file(base)
        digests_by_label[source.label] = before[index]

    entry_digests: dict[str, str] = {}
    for _index, _source, relpath, live in plan:
        entry_digests[relpath] = sha256_file(live)
    release_id = _release_id(entry_digests)
    target = release_root / release_id

    # An existing release with the same id is reused — but only after it
    # verified.  A corrupt one is rebuilt (it is read-only, so it has to be
    # unlocked first).
    if target.exists():
        try:
            existing = load_release(release_root, release_id)
            if not verify_release(existing):
                return existing
        except (ReleaseError, OSError, ValueError):
            pass
        _remove_tree(target)

    staging = release_root / f".staging-{os.getpid()}-{time.time_ns()}"
    staging.mkdir(parents=True, exist_ok=False)
    files_dir = staging / RELEASE_FILES_DIRNAME
    files_dir.mkdir(parents=True, exist_ok=False)

    entries: list[ReleaseFile] = []
    try:
        for index, source, relpath, live in plan:
            target_file = staging / relpath
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(live, target_file)
            mode = RELEASE_EXEC_MODE if source.executable else RELEASE_FILE_MODE
            os.chmod(target_file, mode)
            digest = sha256_file(target_file)
            if digest != entry_digests[relpath]:
                # The live file changed while it was copied — refuse to
                # publish a mixed release.
                raise ReleaseError(f"source_changed_during_copy:{live}")
            entries.append(
                ReleaseFile(
                    label=source.label,
                    relpath=relpath,
                    source=str(live),
                    sha256=digest,
                    size=target_file.stat().st_size,
                    mode=mode,
                )
            )

        # The live tree must not have changed while it was copied.
        for index, source in enumerate(all_sources):
            base = Path(source.path)
            now = hash_tree(base) if source.is_dir else sha256_file(base)
            if now != before[index]:
                raise ReleaseError(f"source_changed_during_copy:{source.label}")

        dir_map: dict[str, str] = {}
        for index, source in enumerate(all_sources):
            if not source.is_dir:
                continue
            dir_map[str(Path(source.path))] = str(
                staging / RELEASE_FILES_DIRNAME / _dir_name(plan, index)
            )

        if rewrite_paths:
            # The copies must call *each other*, not the live files.
            mapping = {
                entry.source: str(target / entry.relpath)
                for entry in entries
            }
            mapping.update(dir_map)
            for entry in entries:
                _rewrite_paths(staging / entry.relpath, mapping)
            # The rewrite changes the content of the copy — the manifest
            # must record the digest of the *published* file, otherwise
            # the verification of the release would fail.
            for entry in entries:
                published = staging / entry.relpath
                entry.sha256 = sha256_file(published)
                entry.size = published.stat().st_size

        package_info: dict[str, Any] = {}
        if package is not None:
            package_info = {
                "label": package.label,
                "path": str(package.path),
                "sha256": digests_by_label.get(package.label, ""),
            }

        manifest = {
            "schema": RELEASE_SCHEMA,
            "release_id": release_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "rewrite_paths": bool(rewrite_paths),
            "files": [entry.to_dict() for entry in entries],
            "package": package_info,
            "source_digests": digests_by_label,
        }
        # the dir_map has to point at the *published* location, not the staging one
        manifest["dir_map"] = {
            key: str(target / Path(value).relative_to(staging))
            for key, value in dir_map.items()
        }
        manifest_path = staging / RELEASE_MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(manifest_path, RELEASE_FILE_MODE)

        for child in sorted(staging.rglob("*")):
            if child.is_dir():
                os.chmod(child, RELEASE_DIR_MODE)
        os.chmod(staging, RELEASE_DIR_MODE)

        try:
            os.rename(staging, target)
        except OSError:
            # Somebody published the same content first — theirs is the
            # release, ours is dropped (identical content by construction).
            _remove_tree(staging)
            existing = load_release(release_root, release_id)
            problems = verify_release(existing)
            if problems:
                raise ReleaseError("release_conflict:" + ",".join(problems))
            return existing
    except Exception:
        _remove_tree(staging)
        raise

    release = load_release(release_root, release_id)
    problems = verify_release(release)
    if problems:
        raise ReleaseError("release_invalid:" + ",".join(problems))
    return release


def build_release(
    release_root: str | os.PathLike[str],
    sources: Sequence[ReleaseSource],
    *,
    package: ReleaseSource | None = None,
    rewrite_paths: bool = True,
    retries: int = RELEASE_BUILD_RETRIES,
) -> Release:
    """Build (or reuse) a release and return it.

    Args:
        release_root: Directory holding the published releases.
        sources: Files / trees that have to be pinned.
        package: The run package (pinned like a source, reported apart).
        rewrite_paths: Rewrite absolute source paths inside the copies so
            the pinned wrapper calls the pinned helpers.
        retries: How often a copy race is retried.

    Returns:
        The published :class:`Release`.

    Raises:
        ReleaseError: The release could not be built or does not verify.
    """
    root = Path(release_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ReleaseError(f"release_root_not_writable:{root}:{exc}") from exc

    last: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            return _build_once(root, list(sources), package, rewrite_paths)
        except ReleaseError as exc:
            # A race with the operator (the live files changed while they
            # were copied) or a missing source is **not** a transient error:
            # retrying would publish a *different* version than the one the
            # caller snapshotted.  The caller decides what to do next.
            if str(exc).startswith(("source_changed_during_copy", "missing_source")):
                raise
            last = exc
            time.sleep(0.05 * attempt)
    raise ReleaseError(f"release_build_failed:{last}")


def load_release(release_root: str | os.PathLike[str], release_id: str) -> Release:
    """Load a published release from disk.

    Raises:
        ReleaseError: The release or its manifest is missing / unreadable.
    """
    root = Path(release_root) / release_id
    manifest_path = root / RELEASE_MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"manifest_unreadable:{manifest_path}:{exc}") from exc
    entries: list[ReleaseFile] = []
    for item in manifest.get("files") or []:
        try:
            entries.append(
                ReleaseFile(
                    label=str(item["label"]),
                    relpath=str(item["relpath"]),
                    source=str(item["source"]),
                    sha256=str(item["sha256"]),
                    size=int(item["size"]),
                    mode=int(item["mode"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReleaseError(f"manifest_invalid:{manifest_path}:{exc}") from exc
    return Release(
        release_id=str(manifest.get("release_id") or release_id),
        root=root,
        entries=entries,
        manifest=manifest,
    )


def verify_release(release: Release) -> list[str]:
    """Check a release against its own manifest.

    Returns:
        A list of problems; empty means the release may be executed.
    """
    problems: list[str] = []
    manifest = release.manifest or {}
    if manifest.get("schema") != RELEASE_SCHEMA:
        problems.append(f"schema_mismatch:{manifest.get('schema')}")
    if manifest.get("release_id") != release.release_id:
        problems.append("release_id_mismatch")
    try:
        dir_mode = release.root.stat().st_mode & 0o777
    except OSError as exc:
        problems.append(f"release_dir_unreadable:{exc}")
        return problems
    if dir_mode & 0o022:
        problems.append(f"release_dir_writable:{oct(dir_mode)}")
    for item in manifest.get("files") or []:
        relpath = str(item.get("relpath") or "")
        path = release.root / relpath
        label = str(item.get("label") or relpath)
        if not path.is_file():
            problems.append(f"file_missing:{label}")
            continue
        try:
            mode = path.stat().st_mode & 0o777
        except OSError as exc:
            problems.append(f"file_unreadable:{label}:{exc}")
            continue
        if mode & 0o222:
            problems.append(f"file_writable:{label}:{oct(mode)}")
        try:
            digest = sha256_file(path)
        except OSError as exc:
            problems.append(f"file_unreadable:{label}:{exc}")
            continue
        if digest != str(item.get("sha256")):
            problems.append(f"digest_mismatch:{label}")
    return problems


def package_drift(release: Release, package_path: str | os.PathLike[str]) -> str | None:
    """Whether the live run package differs from the pinned one.

    Returns:
        ``None`` when the package still matches the release, otherwise a
        short reason (e.g. ``run_package_drift``).
    """
    info = release.manifest.get("package") or {}
    pinned = str(info.get("sha256") or "")
    if not pinned:
        return None
    live = hash_tree(package_path)
    if live != pinned:
        return "run_package_drift"
    return None


def resolve_release(
    release_root: str | os.PathLike[str],
    sources: Sequence[ReleaseSource],
    *,
    package: ReleaseSource | None = None,
    rewrite_paths: bool = True,
) -> Release:
    """Load the release matching the sources, building it when needed.

    The release id is content addressed, so an unchanged live tree maps to
    the already published release (which is verified again before use).
    """
    if not sources:
        raise ReleaseError("no_sources")
    all_sources = list(sources) + ([package] if package is not None else [])
    entry_digests: dict[str, str] = {}
    for index, source, relpath, live in _plan_all(all_sources):
        base = Path(source.path)
        if source.is_dir:
            if not base.is_dir():
                raise ReleaseError(f"missing_source:{source.label}:{source.path}")
        else:
            if not base.is_file():
                raise ReleaseError(f"missing_source:{source.label}:{source.path}")
        entry_digests[relpath] = sha256_file(live)
    release_id = _release_id(entry_digests)
    root = Path(release_root)
    if (root / release_id).is_dir():
        try:
            existing = load_release(root, release_id)
            problems = verify_release(existing)
            if not problems:
                return existing
        except (ReleaseError, OSError, ValueError):
            pass
    return build_release(
        root,
        sources,
        package=package,
        rewrite_paths=rewrite_paths,
    )


def sources_from_mapping(mapping: Any) -> list[ReleaseSource]:
    """``{label: path}`` (or a list of paths) → :class:`ReleaseSource` list.

    A label of the form ``name@dir`` marks the source as a directory
    tree; a plain path is pinned as a single file.
    """
    items: Iterable[tuple[Any, Any]]
    if isinstance(mapping, dict):
        items = mapping.items()
    elif isinstance(mapping, (list, tuple, set)):
        items = [(item, None) for item in mapping]
    else:
        return []
    out: list[ReleaseSource] = []
    for label, path in items:
        text = str(path or "").strip()
        if not text:
            continue
        raw_label = str(label).strip() if label else ""
        kind = "file"
        if "@" in raw_label:
            raw_label, kind = raw_label.split("@", 1)
            kind = "dir" if kind == "dir" else "file"
        elif Path(text).is_dir():
            kind = "dir"
        name = raw_label or Path(text).name
        executable = False
        if kind == "file":
            try:
                executable = os.access(text, os.X_OK)
            except OSError:
                executable = False
        out.append(ReleaseSource(label=name, path=text, kind=kind, executable=executable))
    return out
