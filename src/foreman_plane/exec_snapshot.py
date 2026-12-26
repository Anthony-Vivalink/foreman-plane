"""Executor snapshot isolation (R2-FIX · P0-2).

The problem
-----------
A dispatch executes a wrapper that lives on a **shared, mutable** path
(``<HOME>/foreman-tasks/agents/run_cli_agent.sh``).  ``bash`` reads a
script file *incrementally*, so a task that rewrites the wrapper while
another task is still executing it makes the running task read the first
half of the old file and the second half of the new one — a syntax error
in the middle of the run (incident T-916 / T-917, 2026-12-20 19:00).
The same hazard exists for the router (``skill_router.py``), for the
harness rules (``harness_rules.py``) and for the installed package
(``foreman_plane`` in the venv): whoever changes them next changes the
behaviour of the tasks that are already running.

The fix
-------
Every attempt gets its **own copy** of the executor wrapper inside the
attempt directory (``<home>/attempts/<attempt_id>/exec/``).  The copy is
made *before* the execution body starts and the copy — never the live
file — is what the attempt runs.  A later change of the live wrapper
therefore only affects *new* attempts; an attempt that already started
keeps running the bytes it was started with.

The snapshot doubles as a fingerprint: the dispatch event records the
sha256 of the wrapper (and of the optional router / harness-rules
files) as they were at the moment the attempt started, so an audit can
prove which version really ran.

Design rules
------------
* **Nothing is hardcoded.**  The wrapper is found in the agent's command
  template; the extra files to fingerprint come from the agent registry
  (``exec_fingerprint_files``), never from a constant in this module.
* **Never fatal.**  If the snapshot cannot be made (read-only home,
  missing file, permission error) the attempt still runs — against the
  live file — and the reason is recorded in the dispatch event.
* **Standard library only.**  The plane has no third-party dependency.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

#: Name of the directory inside an attempt directory that holds the
#: snapshots of the executor files.
SNAPSHOT_DIRNAME = "exec"

#: Labels that get their own top-level field in the dispatch event.
ROUTER_LABEL = "router"
HARNESS_RULES_LABEL = "harness_rules"


# ----------------------------------------------------------------------
# fingerprints
# ----------------------------------------------------------------------
def sha256_file(path: str | os.PathLike[str]) -> str | None:
    """sha256 of a file, or ``None`` when it cannot be read."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def package_version(distribution: str = "foreman-plane") -> str | None:
    """Version of the installed plane package (``None`` when unknown)."""
    try:
        from importlib.metadata import PackageNotFoundError, version
    except Exception:  # pragma: no cover - python < 3.8
        return None
    for name in (distribution, distribution.replace("-", "_")):
        try:
            return version(name)
        except PackageNotFoundError:
            continue
        except Exception:
            return None
    return None


# ----------------------------------------------------------------------
# wrapper discovery
# ----------------------------------------------------------------------
def _looks_like_script(path: Path) -> bool:
    """True for a text file that can be executed as a script.

    A compiled binary (``/bin/bash``) is *not* a script: the wrapper of
    an agent is a shell/python file, the interpreter is not.
    """
    try:
        if not path.is_file():
            return False
        if path.suffix in {".sh", ".bash"}:
            return True
        with path.open("rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


def script_tokens(command_template: str) -> list[str]:
    """Absolute script paths of a command template.

    ``"/bin/bash <HOME>/foreman-tasks/agents/run_cli_agent.sh dsh {task}"``
    yields ``['<HOME>/foreman-tasks/agents/run_cli_agent.sh']`` — the
    interpreter ``/bin/bash`` is a binary and therefore not a script.
    """
    try:
        tokens = shlex.split(command_template or "")
    except ValueError:
        tokens = (command_template or "").split()
    found: list[str] = []
    for token in tokens:
        if not token.startswith("/"):
            continue
        if "{" in token:  # a placeholder inside a path — not resolvable
            continue
        try:
            candidate = Path(token)
        except OSError:  # pragma: no cover - defensive
            continue
        if _looks_like_script(candidate):
            found.append(token)
    return found


# ----------------------------------------------------------------------
# the snapshot
# ----------------------------------------------------------------------
@dataclass
class ExecutorSnapshot:
    """The result of one snapshot round."""

    #: True when the attempt runs a snapshot instead of the live file.
    applied: bool = False
    #: Why the snapshot was (not) applied — always recorded.
    reason: str = ""
    #: Live path of the executor wrapper.
    wrapper_path: str | None = None
    #: Path of the copy the attempt executes.
    wrapper_snapshot: str | None = None
    #: sha256 of the wrapper at snapshot time.
    wrapper_sha256: str | None = None
    #: ``{live token: snapshot token}`` — applied to the argv.
    token_map: dict[str, str] = field(default_factory=dict)
    #: Every file that was copied, with its digest.
    files: list[dict[str, Any]] = field(default_factory=list)
    #: ``{label: {"path": ..., "sha256": ...}}`` — the extra fingerprints.
    fingerprints: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Version of the installed plane package.
    package_version: str | None = None

    def fingerprint(self, label: str) -> str | None:
        """sha256 of one labelled fingerprint (``None`` when absent)."""
        entry = self.fingerprints.get(label) or {}
        value = entry.get("sha256")
        return str(value) if value else None

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation for the ledger."""
        return {
            "applied": self.applied,
            "reason": self.reason,
            "wrapper_path": self.wrapper_path,
            "wrapper_snapshot": self.wrapper_snapshot,
            "wrapper_sha256": self.wrapper_sha256,
            "token_map": dict(self.token_map),
            "files": list(self.files),
            "fingerprints": {k: dict(v) for k, v in self.fingerprints.items()},
            "package_version": self.package_version,
        }


def _normalise_sources(sources: Any) -> list[tuple[str, str]]:
    """``{path: label}`` or ``[path, ...]`` → ``[(path, label), ...]``."""
    items: Iterable[tuple[Any, Any]]
    if isinstance(sources, Mapping):
        items = sources.items()
    elif isinstance(sources, (list, tuple, set)):
        items = [(item, None) for item in sources]
    else:
        return []
    out: list[tuple[str, str]] = []
    for path, label in items:
        text = str(path or "").strip()
        if not text:
            continue
        name = str(label).strip() if label else ""
        if not name:
            name = Path(text).name
        out.append((text, name))
    return out


def snapshot_executor(
    command_template: str,
    attempt_dir: str | os.PathLike[str],
    fingerprint_sources: Any = None,
) -> ExecutorSnapshot:
    """Copy the executor of one attempt into the attempt directory.

    The copy is what the attempt runs; the live file may change freely
    afterwards.  Extra files (router, harness rules, ...) are copied as
    well and fingerprinted, so the attempt directory holds the exact
    versions the attempt started with.
    """
    snap = ExecutorSnapshot(package_version=package_version())

    # --- fingerprints first: they are cheap and always recorded -------
    for path, label in _normalise_sources(fingerprint_sources):
        digest = sha256_file(path)
        if digest:
            snap.fingerprints[label] = {"path": path, "sha256": digest}

    tokens = script_tokens(command_template or "")
    if not tokens:
        snap.reason = "no_script_in_command_template"
        return snap

    target_dir = Path(attempt_dir).expanduser() / SNAPSHOT_DIRNAME
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        snap.reason = f"attempt_dir_not_writable:{exc}"
        return snap

    wrapper = tokens[0]
    for token in tokens:
        source = Path(token)
        destination = target_dir / source.name
        try:
            shutil.copy2(source, destination)
            mode = destination.stat().st_mode & 0o777
            if not mode & 0o100:  # the copy must be executable
                os.chmod(destination, mode | 0o100)
        except OSError as exc:
            snap.reason = f"snapshot_failed:{exc}"
            return snap
        digest = sha256_file(destination)
        snap.token_map[token] = str(destination)
        snap.files.append(
            {
                "role": "wrapper" if token == wrapper else "helper",
                "source": str(source),
                "snapshot": str(destination),
                "sha256": digest,
                "size": destination.stat().st_size,
            }
        )
        if token == wrapper:
            snap.wrapper_path = str(source)
            snap.wrapper_snapshot = str(destination)
            snap.wrapper_sha256 = digest

    # --- the fingerprint files travel with the attempt -----------------
    for path, _label in _normalise_sources(fingerprint_sources):
        source = Path(path)
        if not source.is_file():
            continue
        destination = target_dir / source.name
        if destination.exists():
            continue
        try:
            shutil.copy2(source, destination)
        except OSError:
            continue

    snap.applied = bool(snap.token_map)
    if snap.applied and not snap.reason:
        snap.reason = "ok"
    return snap
