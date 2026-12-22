"""Objective artefact acceptance (SPEC §5).

The acceptance string is ``path`` or ``path::key=value::key=value``.

Supported criteria:

* ``min_bytes=N``    file size >= N
* ``sha256=<hex>``   sha256 of the file content equals the digest
* ``contains=<sub>`` file content contains the substring
* ``exit_code=N``    execution body exit code equals N

Criteria are ANDed.  An unknown criterion fails closed.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from .contract import ACCEPT_PATH_RE, split_acceptance

__all__ = ["AcceptanceResult", "verify", "parse_acceptance"]


@dataclass
class AcceptanceResult:
    """Result of one acceptance verification (SPEC §5).

    Since v0.3.0 (batch B) the result also carries the **evidence** of the
    verification: the digest and the size of the file that was actually
    read.  The ledger records them, so a receipt proves *which* file was
    accepted and not only that some file matched.
    """

    ok: bool
    path: str | None = None
    checks: list[dict] = field(default_factory=list)
    reason: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "path": self.path,
            "checks": list(self.checks),
            "reason": self.reason,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
        }


def parse_acceptance(value: str | None) -> tuple[str | None, list[tuple[str, str]]]:
    """Public alias of the acceptance string parser."""
    return split_acceptance(value)


def _as_int(value: str) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def resolve_target(
    raw_path: str,
    base_dir: str | os.PathLike[str] | None = None,
    attempt_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve the artefact path of an acceptance string.

    A relative path is looked up **first** inside the attempt directory
    (``<workdir>/attempts/<attempt_id>``) and only then in the base
    directory.  That is what makes the acceptance accept *this* attempt's
    artefact and not the one a previous attempt left behind.  A template or
    a card that predates the attempt directories keeps working: the base
    directory is the fallback and nothing else changes.
    """
    target = Path(raw_path).expanduser()
    if target.is_absolute():
        return target
    if attempt_dir:
        candidate = Path(attempt_dir).expanduser() / target
        if candidate.exists():
            return candidate
    base = Path(base_dir).expanduser() if base_dir else Path.cwd()
    return base / target


def verify(
    acceptance: str | None,
    exit_code: int | None = None,
    base_dir: str | os.PathLike[str] | None = None,
    attempt_dir: str | os.PathLike[str] | None = None,
    direct_final_path: str | os.PathLike[str] | None = None,
    direct_final_authorized: bool = False,
    direct_final_sha256: str | None = None,
) -> AcceptanceResult:
    """Verify an artefact against an acceptance string.

    ``direct_final_path`` is the *final* (production) path of the artefact.
    When the staged copy is missing but the caller proved (``direct_final_authorized``)
    that a write to that final belongs to this attempt, the acceptance reads
    the final bytes instead. Without that proof a missing staged copy is
    still missing. Dispatch pins the fallback to the witnessed digest.
    """
    if acceptance is None or not str(acceptance).strip():
        return AcceptanceResult(ok=True, path=None, checks=[], reason=None)

    raw_path, criteria = split_acceptance(acceptance)
    if not raw_path or not ACCEPT_PATH_RE.match(raw_path):
        return AcceptanceResult(
            ok=False,
            path=raw_path,
            checks=[],
            reason="acceptance_invalid",
        )

    target = resolve_target(raw_path, base_dir=base_dir, attempt_dir=attempt_dir)

    # A declared, authorised direct write to the final target leaves the
    # staged copy absent.  Verify those bytes instead of calling the
    # artefact missing; the caller's authorisation is evidence-based and
    # never applies to an undeclared (unauthorised) final.
    if (
        not target.exists()
        and direct_final_authorized
        and direct_final_path
        and Path(direct_final_path).expanduser().is_file()
    ):
        target = Path(direct_final_path).expanduser()

    checks: list[dict] = []
    if not target.exists():
        checks.append({"name": "exists", "expected": True, "actual": False, "ok": False})
        return AcceptanceResult(ok=False, path=str(target), checks=checks, reason="artifact_missing")
    checks.append({"name": "exists", "expected": True, "actual": True, "ok": True})
    if not target.is_file():
        return AcceptanceResult(
            ok=False,
            path=str(target),
            checks=checks,
            reason="artifact_not_a_file",
        )

    try:
        data = target.read_bytes()
    except OSError:
        return AcceptanceResult(
            ok=False,
            path=str(target),
            checks=checks,
            reason="artifact_unreadable",
        )
    text = data.decode("utf-8", errors="replace")
    digest = hashlib.sha256(data).hexdigest()
    size = len(data)

    if (direct_final_sha256 is not None and direct_final_path
            and target == Path(direct_final_path).expanduser() and digest != direct_final_sha256):
        return AcceptanceResult(ok=False, path=str(target), checks=checks,
                                reason="direct_bytes_changed", sha256=digest, size_bytes=size)
    ok = True
    reason: str | None = None
    for name, expected in criteria:
        key = name.strip().lower()
        if key == "min_bytes":
            wanted = _as_int(expected)
            actual = len(data)
            passed = wanted is not None and actual >= wanted
            record_expected = wanted
        elif key == "sha256":
            actual = digest
            passed = actual.lower() == str(expected).strip().lower()
            record_expected = str(expected).strip().lower()
        elif key == "contains":
            actual = None
            passed = str(expected) in text
            record_expected = str(expected)
        elif key == "exit_code":
            wanted = _as_int(expected)
            actual = exit_code
            passed = wanted is not None and exit_code is not None and int(exit_code) == wanted
            record_expected = wanted
        else:
            checks.append(
                {"name": key, "expected": str(expected), "actual": None, "ok": False}
            )
            ok = False
            reason = reason or "acceptance_unknown_criterion"
            continue
        checks.append(
            {"name": key, "expected": record_expected, "actual": actual, "ok": bool(passed)}
        )
        if not passed:
            ok = False
            reason = reason or "acceptance_criterion_failed"

    return AcceptanceResult(
        ok=ok,
        path=str(target),
        checks=checks,
        reason=reason,
        sha256=digest,
        size_bytes=size,
    )
