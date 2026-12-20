"""Execution bodies and the dispatch orchestration (SPEC §6).

``Runner`` adapts a generic CLI agent to a uniform call.  ``Dispatcher``
wires contract -> gate -> ledger -> runner -> acceptance and is shared by
the CLI and the MCP server so that both front-ends behave identically.

Keeping the orchestration here avoids adding a module outside the layout
mandated by SPEC §1.

Step 2a adds two preflight layers between the gate and ``Runner.run``:
a permission admission check and a snapshot hook.  Both start in the
"grey / record-only" mode (只记不拦) — they append fields to the ledger
events but never refuse a dispatch by default, so a card without the new
markers behaves exactly as before.  ``PERMISSION_GATE_ENFORCED`` is the
switch reserved for tightening: ``False`` (default) records an undeclared
high-risk permission in the ``dispatch`` event and carries on; ``True``
turns it into a fail-closed ``permission_not_declared`` refusal.  The
snapshot hook only ever *writes* ``manifest.json`` + ``rollback.sh``; the
script requires explicit human confirmation and is never executed by the
dispatcher (不自动回滚).

Step 2b keeps the same additive grey-mode style and adds two more things:

* a concurrency gate right after the gate (and after permission
  admission), backed by lock files under ``<home>/locks/concurrency/``.
  ``CONCURRENCY_GATE_ENFORCED=False`` (default) only records
  ``concurrency_active`` / ``concurrency_limit`` / ``concurrency_observed``
  in the ``dispatch`` event and adds a note; ``True`` fails closed with
  ``reason=concurrency_limit``.  Locks are released in ``finally`` so an
  exception in the middle of a dispatch can never leave a permanent slot.
* the ``fail_alert`` event contract: one event appended right after a
  ``done`` whose verdict is ``fail`` (or whose acceptance is red), deduped
  on ``task_id + acceptance_reason`` over a 24h window read back from the
  ledger.  A passing acceptance never alerts; nothing is ever delivered
  outside the ledger (纯记录).

Step 3 keeps the same additive grey-mode style and adds the **model
override evidence**: when a card declares ``[model]`` (or the agent spec
declares an applied model, or the accepted artefact carries an
``actual_model``), the ``dispatch`` / ``done`` events and the receipt get
an additive ``model_evidence`` object with ``requested`` / ``applied`` /
``actual`` / ``verified`` / ``reason``.  ``MODEL_EVIDENCE_ENFORCED=False``
(default) only records the fields plus a note — a mismatch or a missing
readback **never** fails the dispatch; ``True`` is the reserved fail-closed
switch.  No model related field at all means no new field, no note and no
behaviour change whatsoever (旧路径不变).

Step 3 also **writes down the idempotency spec** in the docstrings of
:meth:`Dispatcher.dispatch` and :meth:`Ledger.is_already_dispatched`: the
0.3.0 state-based rule, the fact that the plane does **not** introduce the
bypass ledger's ``run_seq`` (its counterpart is attempt/epoch), and the
relationship between ``--force`` and attempt/epoch.  No runtime behaviour
of the idempotency check is changed.

M4 (2026-12-20) makes the four grey switches **configurable** instead of
module constants:  ``PERMISSION_GATE_ENFORCED`` /
``CONCURRENCY_GATE_ENFORCED`` / ``FAIL_ALERT_ENFORCED`` /
``MODEL_EVIDENCE_ENFORCED`` keep their meaning and their ``False`` default,
but the effective value is read from the home settings
(``{"enforced": {"permission": false, "concurrency": false,
"fail_alert": false, "model_evidence": false}}``) — a switch that is not
configured falls back to the module constant, so a home without any
``enforced`` block behaves **exactly** as before.  Every dispatch records
the effective snapshot in the ``dispatch`` event, and a flip between two
snapshots appends a ``gate_switch_changed`` audit event, so "who switched
what and when" is answerable from the ledger alone.

M4 also (a) puts the **failure reason** into the ``fail_alert`` event
(``stderr_tail`` — at most 800 characters — plus ``failure_reason`` and a
non-empty ``acceptance_reason``), and (b) puts the attempt directory at
one single place:  ``<home>/attempts/<attempt_id>`` (before: it followed
the workdir, which scattered empty ``attempts/`` folders over the
workspace).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .acceptance import AcceptanceResult, parse_acceptance, verify
from .config import (
    ForemanConfig,
    ensure_dirs,
    load_config,
    resolve_actor,
    resolve_default_agent,
)
from .contract import TaskCard, parse_task_card
from .errors import UnknownTaskError
from .exec_snapshot import (
    HARNESS_RULES_LABEL,
    ROUTER_LABEL,
    ExecutorSnapshot,
    snapshot_executor,
)
from .gate import GateDecision, evaluate_gate
from .guards import (
    AttemptClaim,
    GuardError,
    ReleaseGuard,
    ResourceGuard,
    TaskIdGuard,
    running_package_digest,
)
from .ledger import (
    Ledger,
    annotate_state,
    infer_attempt_state,
    iso,
    lease_expired,
    lease_remaining_s,
    parse_timestamp,
    utcnow,
)

__all__ = [
    "RunResult",
    "RetryPolicy",
    "Runner",
    "Dispatcher",
    "PERMISSION_GATE_ENFORCED",
    "SNAPSHOT_BACKUP_MAX_BYTES",
    "CONCURRENCY_GATE_ENFORCED",
    "CONCURRENCY_LOCK_STALE_S",
    "FAIL_ALERT_ENFORCED",
    "FAIL_ALERT_WINDOW_S",
    "FAIL_ALERT_QUEUE_FILE",
    "MODEL_EVIDENCE_ENFORCED",
    "MODEL_EVIDENCE_ACTUAL_KEYS",
    "MODEL_EVIDENCE_MAX_BYTES",
]

#: Step 2a — permission admission switch.  ``False`` = grey mode: the
#: parsed scope/permission are recorded truthfully in the ``dispatch``
#: event, but nothing is refused.  ``True`` = fail closed: a card whose
#: effective scope is ``system`` (or whose permission is
#: ``danger-full-access``) without an explicit ``[permission]`` marker is
#: blocked with ``reason=permission_not_declared``.  Keep ``False`` until
#: the six cron cards and the legacy ledger have been shadow-compared.
PERMISSION_GATE_ENFORCED = False

#: Upper bound of one regular file copied into a snapshot backup directory.
SNAPSHOT_BACKUP_MAX_BYTES = 8 * 1024 * 1024

#: Step 2b — concurrency admission switch.  ``False`` = grey mode: the
#: observed active locks, the effective limits and any stale locks are
#: recorded as additive fields of the ``dispatch`` event, but nothing is
#: refused.  ``True`` = fail closed with ``reason=concurrency_limit``.
CONCURRENCY_GATE_ENFORCED = False

#: A lock whose pid is gone, or whose timestamp is older than this, counts
#: as stale and is cleaned up (and reported in the event).
CONCURRENCY_LOCK_STALE_S = 3600

#: Step 2b — fail_alert switch.  ``False`` = pure record-only (the event
#: plus an append-only local queue line); no message is sent anywhere.
#: Reserved for a future delivery layer, never used to skip the event or
#: its 24h dedup.
FAIL_ALERT_ENFORCED = False

#: Dedup window of a fail_alert on ``task_id + acceptance_reason``.
FAIL_ALERT_WINDOW_S = 24 * 3600

#: Append-only, machine readable copy of emitted alerts under ``<home>``.
FAIL_ALERT_QUEUE_FILE = "fail_alert_queue.jsonl"

#: Step 3 — model override evidence switch.  ``False`` = grey mode: the
#: evidence is recorded truthfully as an additive ``model_evidence`` field
#: of the dispatch / done events and the receipt, and an unverified or
#: mismatching readback only adds a note — it never fails the dispatch.
#: ``True`` = reserved fail-closed tightening: an evidence whose
#: ``verified`` is not ``True`` turns the verdict into ``fail``.  Keep
#: ``False`` until the harness readback (``actual_model``) is proven on the
#: cron cards; the same style as step 2a's ``PERMISSION_GATE_ENFORCED``.
MODEL_EVIDENCE_ENFORCED = False

#: Step 3 — keys read from the accepted artefact JSON for ``actual``.  A
#: missing/unreadable/non-JSON artefact simply yields ``None`` (拿不到 →
#: null), it never breaks the dispatch.
MODEL_EVIDENCE_ACTUAL_KEYS = ("actual_model", "applied_model", "model_id")

#: Upper bound of an artefact JSON inspected for the model readback.
MODEL_EVIDENCE_MAX_BYTES = 1024 * 1024

#: M4 — the names of the four grey switches and the event that records a
#: flip between two snapshots of them.
ENFORCED_SWITCH_NAMES = ("permission", "concurrency", "fail_alert", "model_evidence")
GATE_SWITCH_EVENT = "gate_switch_changed"

#: M4 — upper bound of the stderr tail carried by a ``fail_alert``.
FAIL_ALERT_STDERR_MAX_CHARS = 800


@dataclass
class RunResult:
    """Outcome of one execution body run (SPEC §6)."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0

    def to_dict(self) -> dict:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "duration_s": self.duration_s,
        }


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff policy of one execution body (v0.3.0).

    ``max_attempts`` counts the **total** number of attempts, the first run
    included: ``1`` means "no retry" (the 0.2.x behaviour), ``3`` means "run
    at most three times".  The delay before the n-th retry is
    ``base_delay_s * 2 ** (n - 1)``.
    """

    max_attempts: int = 1
    base_delay_s: float = 5.0
    retry_on_exit_codes: tuple[int, ...] = (124,)

    @classmethod
    def from_spec(cls, spec: Any) -> "RetryPolicy | None":
        """Read the ``retry`` block of an agent spec — ``None`` when absent."""
        block = spec.get("retry") if isinstance(spec, dict) else None
        if not isinstance(block, dict):
            return None
        max_attempts = block.get("max_attempts", 1)
        try:
            max_attempts = int(max_attempts)
        except (TypeError, ValueError):
            max_attempts = 1
        base = block.get("base_delay_s", 5.0)
        try:
            base = float(base)
        except (TypeError, ValueError):
            base = 5.0
        codes = block.get("retry_on_exit_codes", [124])
        if not isinstance(codes, (list, tuple)):
            codes = [124]
        parsed: list[int] = []
        for code in codes:
            try:
                parsed.append(int(code))
            except (TypeError, ValueError):
                continue
        return cls(
            max_attempts=max(1, max_attempts),
            base_delay_s=max(0.0, base),
            retry_on_exit_codes=tuple(parsed),
        )


def _sha256_text(text: str) -> str | None:
    """Digest of a task card — lets a later retry prove it used the same card."""
    try:
        return hashlib.sha256((text or "").encode("utf-8")).hexdigest()
    except Exception:  # pragma: no cover - defensive
        return None


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _tail(text: str, limit: int = 2000) -> str:
    """Last ``limit`` characters of ``text`` — enough to diagnose, small enough
    to carry in a receipt and in the ledger."""
    stripped = (text or "").strip()
    if len(stripped) <= limit:
        return stripped
    return "..." + stripped[-limit:]


def _module_switch_default(name: str) -> bool:
    """The module level default of one grey switch.

    Read **at call time** (not at import time) so that a test — or an
    operator that patches ``runner.CONCURRENCY_GATE_ENFORCED`` — still
    sees the patched value.  This keeps the historical contract of the
    constants: they are the *fallback* for a home that does not configure
    the switch.
    """
    defaults = {
        "permission": PERMISSION_GATE_ENFORCED,
        "concurrency": CONCURRENCY_GATE_ENFORCED,
        "fail_alert": FAIL_ALERT_ENFORCED,
        "model_evidence": MODEL_EVIDENCE_ENFORCED,
    }
    return bool(defaults[name])


def _failure_evidence(
    result: Any | None,
    limit: int = FAIL_ALERT_STDERR_MAX_CHARS,
) -> tuple[str, str]:
    """``(stderr_tail, failure_reason)`` of a failed execution body.

    ``stderr_tail`` is the tail of the body's stderr and never longer than
    ``limit`` characters.  A body that failed **without saying anything on
    stderr** falls back to its stdout — an execution body that fails
    loudly on stdout must not leave the alert without a reason.

    ``failure_reason`` is the first line of that tail that looks like an
    error (``error`` / ``exception`` / ``failed`` / ``fatal`` / ``denied``
    / ``no credits`` …).  A line that looks like nothing in particular is
    **not** promoted to a reason — the acceptance category stays the
    better answer than an arbitrary ``ok`` on stdout.
    """
    if result is None:
        return "", ""
    stderr = _as_text(getattr(result, "stderr", "")).strip()
    stdout = _as_text(getattr(result, "stdout", "")).strip()
    text = stderr or stdout
    if not text:
        return "", ""
    tail = text[-limit:] if len(text) > limit else text
    needles = ("error", "exception", "failed", "fatal", "denied", "no credit", "refused")
    reason = ""
    for line in tail.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if any(needle in lowered for needle in needles):
            reason = stripped[:200]
            break
    return tail, reason


def _has_model_slot(template: str) -> bool:
    """Whether an agent command template has a model injection slot.

    Same structural test as the harness launcher's ``_has_argv_slot``:
    ``--model <val>``, ``--model=<val>`` or a ``{model}`` placeholder.  The
    plane never *invents* an applied model — it only recognises that the
    launcher can inject one.
    """
    try:
        tokens = shlex.split(template)
    except ValueError:
        tokens = template.split()
    return any(token == "--model" or token.startswith("--model=") or "{model}" in token for token in tokens)


def _read_actual_model(path: str | os.PathLike[str] | None) -> str | None:
    """Read the ``actual`` model back from the accepted artefact JSON.

    Only the explicit keys of :data:`MODEL_EVIDENCE_ACTUAL_KEYS` (top level,
    or nested under ``evidence`` / ``model_evidence``) are trusted.  A
    missing artefact, an oversized file, non-JSON content or any OSError
    yields ``None`` — 拿不到就 null, never an exception, never a guess.
    """
    if not path:
        return None
    try:
        target = Path(path).expanduser()
        if not target.is_file() or target.stat().st_size > MODEL_EVIDENCE_MAX_BYTES:
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    blocks = [data]
    for name in ("evidence", "model_evidence"):
        nested = data.get(name)
        if isinstance(nested, dict):
            blocks.append(nested)
    for block in blocks:
        for key in MODEL_EVIDENCE_ACTUAL_KEYS + ("actual",):
            value = block.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


class Runner:
    """Runs a CLI agent as a subprocess."""

    def __init__(self, config: ForemanConfig | None = None, agent: str | None = None) -> None:
        self.config = config or load_config()
        self.agent = agent or resolve_default_agent()

    # ------------------------------------------------------------------
    def command_for(
        self,
        agent: str,
        task: str,
        workdir: str | os.PathLike[str] | None = None,
        completed_steps: list[str] | None = None,
        attempt_dir: str | os.PathLike[str] | None = None,
        token_map: dict[str, str] | None = None,
    ) -> list[str] | None:
        """Split the agent command template into argv, or ``None`` if unusable.

        Placeholders: ``{task}`` (mandatory), ``{workdir}`` (optional),
        ``{completed_steps}`` (optional, since v0.3.0) and ``{attempt_dir}``
        (optional, since v0.3.0 batch B).  ``{completed_steps}`` is
        replaced by the JSON array of the steps the task already
        checkpointed, so a re-dispatch can skip the finished work.
        ``{attempt_dir}`` is the directory of the current attempt — the
        execution body writes its artefacts there, so two attempts of the
        same task never overwrite each other.  A template without a
        placeholder keeps working exactly as before.

        ``token_map`` (R2-FIX · P0-2) replaces a token of the argv with
        another path — it is how an attempt runs its **own snapshot** of
        the executor wrapper instead of the live file that another task
        may rewrite while this attempt is still running.
        """
        spec = self.config.agents.get(agent)
        if not isinstance(spec, dict):
            return None
        template = str(spec.get("command") or "")
        if not template.strip():
            return None
        try:
            tokens = shlex.split(template)
        except ValueError:
            tokens = template.split()
        if not tokens:
            return None
        if not any("{task}" in token for token in tokens):
            return None
        workdir_text = str(Path(workdir).expanduser()) if workdir else str(Path.cwd())
        attempt_text = str(Path(attempt_dir).expanduser()) if attempt_dir else ""
        completed_json = json.dumps(
            [str(step) for step in (completed_steps or [])],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        resolved: list[str] = []
        for token in tokens:
            token = token.replace("{workdir}", workdir_text)
            token = token.replace("{task}", task)
            token = token.replace("{completed_steps}", completed_json)
            token = token.replace("{attempt_dir}", attempt_text)
            resolved.append(token)
        if token_map:
            resolved = [token_map.get(token, token) for token in resolved]
        return resolved

    def timeout_for(self, agent: str, timeout_s: int | None = None) -> int:
        if timeout_s:
            return int(timeout_s)
        spec = self.config.agents.get(agent) or {}
        value = spec.get("timeout_s")
        if isinstance(value, (int, float)) and int(value) > 0:
            return int(value)
        return int(self.config.timeout_s)

    # ------------------------------------------------------------------
    def run(
        self,
        task: str,
        workdir: str | os.PathLike[str] | None = None,
        timeout_s: int | None = None,
        agent: str | None = None,
        task_id: str | None = None,
        completed_steps: list[str] | None = None,
        attempt_id: str | None = None,
        attempt_dir: str | os.PathLike[str] | None = None,
        token_map: dict[str, str] | None = None,
    ) -> RunResult:
        """Run one task.  Never raises: failures become exit codes.

        The attempt context is handed to the execution body twice: through
        the environment (``FOREMAN_ATTEMPT_ID``, ``FOREMAN_ATTEMPT_DIR``,
        ``FOREMAN_WORKDIR``) and through the ``{attempt_dir}`` placeholder
        of the command template.

        ``token_map`` (R2-FIX · P0-2) points the execution at the
        **snapshot** of the executor wrapper that belongs to this attempt,
        so a live rewrite of the wrapper cannot break a running attempt.
        """
        agent_name = agent or self.agent
        spec = self.config.agents.get(agent_name)
        tokens: list[str] | None = None
        problem = ""
        if not isinstance(spec, dict) or not str(spec.get("command") or "").strip():
            problem = (
                f"agent not found: {agent_name} "
                "(no such agent, or its command template is empty)"
            )
        else:
            tokens = self.command_for(
                agent_name, task, workdir, completed_steps, attempt_dir, token_map
            )
            if tokens is None:
                problem = (
                    f"agent not found: {agent_name} "
                    "(command template has no {task} placeholder)"
                )
        if tokens is None:
            result = RunResult(exit_code=127, stdout="", stderr=problem)
            self._write_log(task_id, agent_name, result, attempt_id)
            return result
        executable = tokens[0]
        if shutil.which(executable) is None:
            result = RunResult(
                exit_code=127,
                stdout="",
                stderr=f"agent not found: {executable} (executable is not on PATH)",
            )
            self._write_log(task_id, agent_name, result, attempt_id)
            return result
        timeout = self.timeout_for(agent_name, timeout_s)
        env = os.environ.copy()
        env["FOREMAN_ATTEMPT_ID"] = str(attempt_id or "")
        env["FOREMAN_ATTEMPT_DIR"] = (
            str(Path(attempt_dir).expanduser()) if attempt_dir else ""
        )
        env["FOREMAN_WORKDIR"] = str(Path(workdir).expanduser()) if workdir else str(Path.cwd())
        started = time.monotonic()
        try:
            completed = subprocess.run(  # noqa: S603 - argv list, no shell
                tokens,
                cwd=str(workdir) if workdir else None,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            duration = time.monotonic() - started
            result = RunResult(
                exit_code=124,
                stdout=_as_text(exc.stdout),
                stderr=_as_text(exc.stderr) or f"timeout after {timeout}s",
                timed_out=True,
                duration_s=duration,
            )
            self._write_log(task_id, agent_name, result, attempt_id)
            return result
        except OSError as exc:
            duration = time.monotonic() - started
            result = RunResult(
                exit_code=127,
                stdout="",
                stderr=f"agent not found: {executable}: {exc}",
                duration_s=duration,
            )
            self._write_log(task_id, agent_name, result, attempt_id)
            return result
        duration = time.monotonic() - started
        result = RunResult(
            exit_code=int(completed.returncode),
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            duration_s=duration,
        )
        self._write_log(task_id, agent_name, result, attempt_id)
        return result

    # ------------------------------------------------------------------
    def _write_log(
        self,
        task_id: str | None,
        agent: str,
        result: RunResult,
        attempt_id: str | None = None,
    ) -> None:
        """Best effort run log inside ``${FOREMAN_HOME}/runs``.

        The name is ``{task_id}-{YYYYmmdd-HHMMSS}.log``.  Two runs of the
        same task inside the same second used to overwrite each other, so
        a name that is already taken gets a numeric suffix (``-2``, ``-3``,
        ...).  The file is created exclusively, so a log is never lost.
        """
        try:
            ensure_dirs(self.config)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            stem = f"{task_id or 'task'}-{stamp}"
            body = (
                f"# agent: {agent}\n"
                f"# attempt_id: {attempt_id or '-'}\n"
                f"# exit_code: {result.exit_code}\n"
                f"# duration_s: {result.duration_s:.3f}\n"
                f"# timed_out: {result.timed_out}\n\n"
                f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n"
            )
            for counter in range(1, 1000):
                name = f"{stem}.log" if counter == 1 else f"{stem}-{counter}.log"
                try:
                    with open(self.config.runs_dir / name, "x", encoding="utf-8") as handle:
                        handle.write(body)
                    break
                except FileExistsError:
                    continue
                except OSError:
                    break
        except OSError:
            pass


class Dispatcher:
    """Full dispatch flow: contract -> duplicate check -> gate -> run -> accept."""

    def __init__(
        self,
        config: ForemanConfig | None = None,
        agent: str | None = None,
        ledger: Ledger | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.config = config or load_config()
        ensure_dirs(self.config)
        self.ledger = ledger or Ledger(self.config.ledger_path)
        self.runner = runner or Runner(self.config, agent=agent)
        # R3-FIX — the dispatch guards (release pinning, task numbers,
        # resource locks).  Without configuration every guard is inert.
        self.release_guard = ReleaseGuard(self.config.guards)
        self.task_id_guard = TaskIdGuard(self.config.guards)
        self.resource_guard = ResourceGuard(self.config.guards)

    # ------------------------------------------------------------------
    def gate(self, card: TaskCard, workdir: str | os.PathLike[str] | None = None) -> GateDecision:
        return evaluate_gate(card, self.ledger, base_dir=workdir)

    # ------------------------------------------------------------------
    # M4 — the four grey switches: configuration driven + audited
    # ------------------------------------------------------------------
    def _enforced(self, name: str) -> bool:
        """The effective value of one grey switch.

        The home settings win **when they say something**
        (``enforced.<name>``); otherwise the module constant is the
        fallback.  With no configuration at all every switch is ``False``,
        i.e. the grey mode the plane has always had (默认行为与现状完全
        等价).
        """
        enforced = getattr(self.config, "enforced", None)
        configured = enforced.get(name) if isinstance(enforced, dict) else None
        if configured is None:
            return bool(_module_switch_default(name))
        return bool(configured)

    def _enforced_snapshot(self) -> dict[str, bool]:
        """The effective value of the four switches, as a plain dict."""
        return {name: self._enforced(name) for name in ENFORCED_SWITCH_NAMES}

    def _last_enforced_snapshot(self) -> dict[str, Any] | None:
        """The newest ``enforced`` snapshot the ledger knows — or ``None``.

        Only the events that carry an ``enforced`` field are considered
        (the ``dispatch`` events and the ``gate_switch_changed`` audits).
        """
        found: dict[str, Any] | None = None
        for record in self.ledger.events():
            candidate = record.get("enforced")
            if not isinstance(candidate, dict):
                detail = record.get("detail")
                candidate = detail.get("enforced") if isinstance(detail, dict) else None
            if isinstance(candidate, dict):
                found = candidate
        return found

    def _audit_gate_switch(self, moment: datetime, who: str) -> dict[str, Any] | None:
        """Append a ``gate_switch_changed`` event when a switch flipped.

        The reference is the **last snapshot the ledger knows**.  The very
        first snapshot is only a baseline — nothing changed yet, so no
        event is written and a plane whose configuration is never touched
        behaves exactly as before (no new event, no new noise).

        A flip writes one event with the new snapshot, the previous one and
        the per-switch ``before`` / ``after`` — so "who switched what and
        when" is answerable from the ledger alone.
        """
        snapshot = self._enforced_snapshot()
        previous = self._last_enforced_snapshot()
        if previous is None:
            return None
        changed = {
            name: {"before": bool(previous.get(name)), "after": bool(value)}
            for name, value in snapshot.items()
            if bool(previous.get(name)) != bool(value)
        }
        if not changed:
            return None
        return self.ledger.append(
            GATE_SWITCH_EVENT,
            None,
            enforced=snapshot,
            previous_enforced={name: bool(previous.get(name)) for name in snapshot},
            changed=changed,
            detected_at=moment.isoformat(),
            actor=who,
        )

    # ------------------------------------------------------------------
    # step 2a preflight layers (gate -> here -> Runner.run)
    # ------------------------------------------------------------------
    def _permission_admission(self, card: TaskCard) -> tuple[dict[str, Any], list[str], bool]:
        """Layer 1 — permission admission, grey mode by default.

        The parsed ``scope`` / ``permission`` and the honest
        ``permission_declared`` flag are returned as **additive** fields of
        the ``dispatch`` event.  When ``scope=system`` (or the permission is
        ``danger-full-access``) yet the card did not explicitly declare a
        permission, ``permission_declared=false`` plus an explicit
        ``permission_reason`` are recorded and a note is added — the
        dispatch still proceeds.  ``PERMISSION_GATE_ENFORCED`` is the switch
        reserved for later tightening: with ``False`` (default) this layer
        is "只记不拦"; with ``True`` the third return value flips to
        ``True`` and the caller fails closed with
        ``reason=permission_not_declared``.  A card with none of the new
        markers returns ``({}, [], False)`` — no event field, no note, no
        behaviour change at all.
        """
        declared = bool(card.scope_declared or card.permission_declared)
        if not declared:
            return {}, [], False
        enforced = self._enforced("permission")
        high_risk = card.scope == "system" or card.permission == "danger-full-access"
        undeclared_high_risk = high_risk and not card.permission_declared
        reason = "high_risk_without_explicit_permission" if undeclared_high_risk else None
        fields: dict[str, Any] = {
            "scope": card.scope,
            "permission": card.permission,
            "permission_declared": card.permission_declared,
            "scope_declared": card.scope_declared,
            "scope_unparsed": card.scope_unparsed,
            "permission_unparsed": card.permission_unparsed,
            "permission_high_risk": high_risk,
            "permission_undeclared_high_risk": undeclared_high_risk,
            "permission_admission": "enforced" if enforced else "record_only",
            "permission_gate_enforced": enforced,
            "permission_reason": reason,
        }
        notes: list[str] = []
        if undeclared_high_risk:
            notes.append(
                "high-risk scope without an explicit [permission] marker — "
                "recorded, not blocked (grey mode)"
            )
        return fields, notes, bool(enforced and undeclared_high_risk)

    def _snapshot_hook(
        self, card: TaskCard, attempt_id: str, moment: datetime
    ) -> dict[str, Any]:
        """Layer 2 — snapshot hook, record-only, never auto-rollback.

        A ``[snapshot]`` / ``【快照】`` declaration produces
        ``<runs_dir>/snapshots/<attempt_id>/manifest.json`` and a
        ``rollback.sh`` with mode 0755.  The script is meant for a human to
        review and run *after* explicit confirmation; the dispatcher never
        executes it.  Non-absolute paths are not blocked: they are listed
        in ``snapshot_invalid_paths`` and explained by ``snapshot_reason``
        (只记不拦).  Returns additive event fields, or ``{}`` when the card
        declares no snapshot at all so legacy events stay byte-identical.
        """
        if not card.snapshot_declared:
            return {}
        invalid = list(card.snapshot_invalid)
        reason: str | None = None
        if invalid:
            reason = "snapshot_path_not_absolute"
        elif card.snapshot_unparsed:
            reason = "snapshot_unparsed"
        fields: dict[str, Any] = {
            "snapshot_dir": None,
            "rollback_script": None,
            "snapshot_paths": list(card.snapshot),
            "snapshot_invalid_paths": invalid,
            "snapshot_unparsed": card.snapshot_unparsed,
            "snapshot_reason": reason,
            "snapshot_auto_rollback": False,
        }
        if not card.snapshot:
            return fields
        directory = self.config.runs_dir / "snapshots" / attempt_id
        try:
            directory.mkdir(parents=True, exist_ok=True)
            files: list[dict[str, Any]] = []
            for index, raw_path in enumerate(card.snapshot):
                source = Path(raw_path)
                entry: dict[str, Any] = {
                    "path": raw_path,
                    "exists": source.exists(),
                    "backup": None,
                }
                if source.is_file() and source.stat().st_size <= SNAPSHOT_BACKUP_MAX_BYTES:
                    backup_dir = directory / "backup" / f"{index:03d}"
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    target = backup_dir / source.name
                    shutil.copy2(source, target)
                    entry["backup"] = str(target)
                files.append(entry)
            manifest = {
                "task_id": card.task_id,
                "attempt_id": attempt_id,
                "created_at": iso(moment),
                "paths": list(card.snapshot),
                "invalid_paths": invalid,
                "files": files,
                "rollback_script": "rollback.sh",
                "requires_manual_confirmation": True,
                "auto_rollback": False,
            }
            (directory / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            script = directory / "rollback.sh"
            script.write_text(self._rollback_script(card.snapshot), encoding="utf-8")
            script.chmod(0o755)
            fields["snapshot_dir"] = str(directory)
            fields["rollback_script"] = str(script)
        except OSError as exc:  # a read-only runs dir must not break dispatch
            fields["snapshot_reason"] = f"snapshot_dir_unwritable: {exc}"
        return fields

    @staticmethod
    def _rollback_script(paths: list[str]) -> str:
        """Body of rollback.sh: manual confirmation guard + best-effort copy.

        The generated script is never called by the plane.  Paths are
        single-quote escaped, so a declared path can never inject shell
        commands into the script.
        """
        lines = [
            "#!/bin/sh",
            "# foreman-plane snapshot rollback — MANUAL CONFIRMATION ONLY.",
            "# The dispatcher never executes this script. Review manifest.json,",
            "# then set FOREMAN_SNAPSHOT_CONFIRM=YES and run it by hand.",
            "set -eu",
            'if [ "${FOREMAN_SNAPSHOT_CONFIRM:-}" != "YES" ]; then',
            '  echo "refusing rollback: review manifest.json, then set FOREMAN_SNAPSHOT_CONFIRM=YES" >&2',
            "  exit 2",
            "fi",
            'snapshot_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)',
            'echo "manual rollback confirmed for $snapshot_dir"',
        ]
        for index, path in enumerate(paths):
            quoted = "'" + path.replace("'", "'\\''") + "'"
            lines.extend(
                [
                    f"target={quoted}",
                    f'backup="$snapshot_dir/backup/{index:03d}/$(basename -- "$target")"',
                    'if [ -f "$backup" ]; then',
                    '  echo "restoring $target"',
                    '  cp -p "$backup" "$target"',
                    "else",
                    '  echo "no backup for $target — restore by hand" >&2',
                    "fi",
                ]
            )
        lines.append('echo "review the restored paths before continuing"')
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------
    # step 2b: concurrency gate (grey: 只记不拦)
    # ------------------------------------------------------------------
    @property
    def _concurrency_lock_dir(self) -> Path:
        """Directory of the one-file-per-dispatch concurrency locks."""
        return self.config.home / "locks" / "concurrency"

    @staticmethod
    def _pid_alive(pid: Any) -> bool:
        """Whether ``pid`` still exists — never raises, never signals."""
        try:
            value = int(pid)
        except (TypeError, ValueError):
            return False
        if value <= 0:
            return False
        try:
            os.kill(value, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # alive, just owned by somebody else
        except OSError:
            return False
        return True

    def _lock_stale_reason(self, payload: dict, moment: datetime) -> str | None:
        """``pid_gone`` / ``lock_timeout`` / ``lock_unreadable``, or ``None``."""
        if not payload:
            return "lock_unreadable"
        if not self._pid_alive(payload.get("pid")):
            return "pid_gone"
        ts = parse_timestamp(payload.get("ts"))
        if ts is None:
            return "lock_timeout"  # a lock of unknown age cannot be trusted
        if (moment - ts).total_seconds() > CONCURRENCY_LOCK_STALE_S:
            return "lock_timeout"
        return None

    def _observe_concurrency_locks(
        self, directory: Path, agent_name: str, moment: datetime
    ) -> tuple[dict[str, Any], list[dict]]:
        """Count live locks, clean stale ones, and describe both.

        Stale locks are unlinked so a dead worker can never hold a slot
        forever; the removal is reported in the event, never hidden.
        """
        observed: dict[str, Any] = {
            "active_global": 0,
            "active_agent": 0,
            "stale_locks": 0,
            "active_lock_files": [],
        }
        stale: list[dict] = []
        for path in sorted(directory.glob("*.lock")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            reason = self._lock_stale_reason(payload, moment)
            if reason is not None:
                stale.append(
                    {
                        "lock": path.name,
                        "reason": reason,
                        "task_id": payload.get("task_id"),
                        "pid": payload.get("pid"),
                    }
                )
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            observed["active_global"] += 1
            observed["active_lock_files"].append(path.name)
            if payload.get("agent") == agent_name:
                observed["active_agent"] += 1
        observed["stale_locks"] = len(stale)
        return observed, stale

    def _acquire_concurrency_lock(
        self, card: TaskCard, agent_name: str, moment: datetime, directory: Path
    ) -> Path | None:
        """Write one lock file whose content carries pid/task_id/agent/ts."""
        label = str(card.task_id or "task").replace("/", "_")
        path = directory / f"{label}-{os.getpid()}-{time.time_ns()}.lock"
        payload = {
            "pid": os.getpid(),
            "task_id": card.task_id,
            "agent": agent_name,
            "ts": iso(moment),
        }
        try:
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            return None
        return path

    @staticmethod
    def _release_concurrency_lock(path: Path | None) -> None:
        """Best effort release — a missing lock is already released."""
        if path is None:
            return
        try:
            path.unlink()
        except OSError:
            pass

    def _concurrency_check(
        self, card: TaskCard, agent_name: str, moment: datetime
    ) -> tuple[dict[str, Any], list[str], bool, Path | None]:
        """Step 2b — concurrency gate, grey mode by default.

        Reads ``config.concurrency`` (``max_global`` / ``max_per_agent``,
        default 1), counts live lock files, cleans and reports stale ones,
        then records ``concurrency_active`` / ``concurrency_limit`` /
        ``concurrency_observed`` as **additive** fields of the ``dispatch``
        event.  With ``CONCURRENCY_GATE_ENFORCED=False`` nothing is refused;
        with ``True`` an oversubscribed dispatch fails closed with
        ``reason=concurrency_limit`` (and its ``blocked`` event carries the
        very same fields).
        """
        directory = self._concurrency_lock_dir
        limits = self.config.concurrency
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        enforced = self._enforced("concurrency")
        observed, stale = self._observe_concurrency_locks(directory, agent_name, moment)
        over_global = observed["active_global"] >= limits["max_global"]
        over_agent = observed["active_agent"] >= limits["max_per_agent"]
        reasons = [name for name, over in (("max_global", over_global), ("max_per_agent", over_agent)) if over]
        limit_reason = "+".join(reasons) or None
        notes: list[str] = []
        if stale:
            notes.append(f"{len(stale)} stale concurrency lock(s) cleaned up — recorded, not blocked")
        if limit_reason:
            if enforced:
                notes.append(f"concurrency limit reached ({limit_reason}) — dispatch blocked")
            else:
                notes.append(
                    f"concurrency limit reached ({limit_reason}) — recorded, not blocked (grey mode)"
                )
        blocked = bool(enforced and limit_reason)
        lock_path = None
        if not blocked:
            lock_path = self._acquire_concurrency_lock(card, agent_name, moment, directory)
        fields: dict[str, Any] = {
            "concurrency_active": observed["active_global"],
            "concurrency_active_agent": observed["active_agent"],
            "concurrency_limit": dict(limits),
            "concurrency_limit_global": limits["max_global"],
            "concurrency_limit_agent": limits["max_per_agent"],
            "concurrency_observed": observed,
            "concurrency_over_limit": bool(limit_reason),
            "concurrency_limit_reason": limit_reason,
            "concurrency_stale_locks": stale,
            "concurrency_admission": "enforced" if enforced else "record_only",
            "concurrency_gate_enforced": enforced,
            "concurrency_lock_acquired": lock_path is not None,
            "concurrency_notes": notes,
        }
        return fields, notes, blocked, lock_path

    # ------------------------------------------------------------------
    # step 3: model override evidence (grey: 只记不拦)
    # ------------------------------------------------------------------
    def _model_applied(self, agent_name: str, requested: str | None) -> str | None:
        """The model actually passed to the harness, or ``None`` (不猜).

        Ordered, honest sources — nothing is derived from prose:

        1. an explicit ``cli_model`` / ``applied_model`` / ``model`` value
           of the agent spec in ``agents.json`` (a concrete injected value);
        2. when the agent's command template (``cli_command`` or
           ``command``) has a ``--model`` / ``{model}`` slot, the launcher
           injects the card's ``[model]`` value into it, so ``applied`` is
           ``requested``;
        3. no observable injection channel → ``None`` (拿不到就 null).

        The plane cannot see the launcher's role-based selection or its
        ``--dump-config`` readback; those live outside the plane and are
        deliberately not guessed here.
        """
        spec = self.config.agents.get(agent_name)
        if not isinstance(spec, dict):
            return None
        for key in ("cli_model", "applied_model", "model"):
            value = spec.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        template = str(spec.get("cli_command") or spec.get("command") or "")
        if _has_model_slot(template) and requested:
            return requested
        return None

    def _model_evidence(
        self,
        card: TaskCard,
        agent_name: str,
        acceptance: AcceptanceResult | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Step 3 — additive model override evidence, grey mode by default.

        ``requested`` is the card's ``[model]``, ``applied`` is what the
        plane can observe was injected into the harness, ``actual`` is the
        readback from the accepted artefact JSON (``actual_model`` & friends).
        ``verified`` / ``reason`` follow a fixed rule:

        ==============================================  ==========  ==========================
        condition                                       verified    reason
        ==============================================  ==========  ==========================
        requested and applied disagree                  False       model_override_mismatch
        applied unobservable, or no actual readback      None        model_override_unverified
        actual disagrees with the expected model         False       model_override_mismatch
        everything agrees                               True        None
        ==============================================  ==========  ==========================

        Call with ``acceptance=None`` before the run (dispatch event: the
        readback is not available yet) and with the acceptance result after
        the run (done event + receipt).  When **none** of the three model
        fields is available, ``({}, [])`` is returned — no event field, no
        note, no receipt key, i.e. the legacy path is byte-identical.
        A problem only adds a note with ``MODEL_EVIDENCE_ENFORCED=False``;
        ``True`` is the reserved fail-closed switch exercised in
        :meth:`dispatch`.
        """
        enforced = self._enforced("model_evidence")
        requested = card.model
        applied = self._model_applied(agent_name, requested)
        actual = _read_actual_model(acceptance.path) if acceptance is not None else None
        if requested is None and applied is None and actual is None:
            return {}, []
        expected = applied if applied is not None else requested
        reason: str | None = None
        if requested and applied and requested != applied:
            reason = "model_override_mismatch"
        elif applied is None or actual is None:
            reason = "model_override_unverified"
        elif actual != expected:
            reason = "model_override_mismatch"
        verified = (
            True
            if reason is None
            else (False if reason == "model_override_mismatch" else None)
        )
        evidence = {
            "requested": requested,
            "applied": applied,
            "actual": actual,
            "verified": verified,
            "reason": reason,
            "admission": "enforced" if enforced else "record_only",
            "model_evidence_enforced": enforced,
        }
        notes: list[str] = []
        if reason and acceptance is not None:
            if enforced:
                notes.append(f"model override {reason} — failed closed (enforced)")
            else:
                notes.append(f"model override {reason} — recorded, not failed (grey mode)")
        return {"model_evidence": evidence}, notes

    # ------------------------------------------------------------------
    # step 2b: fail_alert event contract + 24h dedup
    # ------------------------------------------------------------------
    @staticmethod
    def _fail_alert_dedup_key(task_id: str | None, acceptance_reason: str | None) -> str:
        """The 24h dedup key: ``task_id + acceptance_reason``."""
        return f"{task_id or ''}|{acceptance_reason or ''}"

    def _recent_fail_alert(self, key: str, now: datetime) -> dict | None:
        """A fail_alert with the same key inside the 24h window, or ``None``.

        The history lives in the ledger itself — no new dependency and no
        side file is needed to decide the dedup.
        """
        cutoff = now - timedelta(seconds=FAIL_ALERT_WINDOW_S)
        for record in self.ledger.events():
            if record.get("event") != "fail_alert":
                continue
            detail = record.get("detail") or {}
            candidate = record.get("dedup_key") or detail.get("dedup_key")
            if candidate is None:
                # a pre-2b alert had no explicit key — derive it honestly
                candidate = self._fail_alert_dedup_key(
                    record.get("task_id"),
                    record.get("acceptance_reason") or detail.get("acceptance_reason"),
                )
            if candidate != key:
                continue
            ts = parse_timestamp(record.get("ts"))
            if ts is not None and cutoff <= ts <= now:
                return record
        return None

    def _append_fail_alert_queue(self, record: dict) -> None:
        """Append-only machine readable copy of one emitted alert."""
        payload = {
            "task_id": record.get("task_id"),
            "verdict": record.get("verdict"),
            "acceptance_reason": record.get("acceptance_reason"),
            "acceptance_reason_category": record.get("acceptance_reason_category"),
            "agent": record.get("agent"),
            "ts": record.get("ts"),
            "dedup_key": record.get("dedup_key"),
            # M4: the *why* of the failure travels with the alert
            "failure_reason": record.get("failure_reason"),
            "stderr_tail": record.get("stderr_tail"),
            "exit_code": record.get("exit_code"),
        }
        try:
            with open(self.config.home / FAIL_ALERT_QUEUE_FILE, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _fail_alert(
        self,
        card: TaskCard,
        agent_name: str,
        verdict: str,
        acceptance: AcceptanceResult,
        moment: datetime,
        who: str,
        attempt_id: str,
        result: Any | None = None,
    ) -> dict | None:
        """Append one ``fail_alert`` after a red ``done``, deduped 24h.

        Only ``verdict=fail`` (or an acceptance that explicitly went red)
        alerts; **验收合格绝不告警**.  The dedup key is
        ``task_id + acceptance_reason`` and the 24h history is read back
        from the ledger.  Nothing is sent to any external system: the
        ledger event and an append-only queue line are the whole contract.

        M4 — the alert carries the **why**, not only the *what*:

        * ``acceptance_reason`` — the **why**, never empty: the failure
          reason read out of the execution body wins, then the acceptance
          category, then the verdict itself.  The old classification stays
          visible in ``acceptance_reason_category``.
        * ``stderr_tail`` — the tail of the execution body's stderr, at
          most :data:`FAIL_ALERT_STDERR_MAX_CHARS` characters.  A body
          that failed without writing to stderr falls back to its stdout.
        * ``failure_reason`` — the first error-looking line of that tail.
        * ``exit_code`` / ``timed_out`` — the raw facts of the run.

        The 24h **dedup key** stays the stable category
        (``task_id + acceptance_reason_category``) — a noisy stderr must
        not break the dedup.

        Without a ``result`` (a red acceptance without a body) the new
        fields are simply empty — the event keeps its old shape.
        """
        if verdict != "fail" and acceptance.ok is not False:
            return None
        stderr_tail, failure_reason = _failure_evidence(result)
        # The *category* of the failure (artifact_missing / …) stays the
        # stable dedup key; the *reason* the body died is what the alert
        # has to carry (M4 — 告警链必须看得见失败原因).
        category_reason = acceptance.reason
        acceptance_reason = failure_reason or category_reason or f"verdict_{verdict}"
        key = self._fail_alert_dedup_key(card.task_id, category_reason)
        now = utcnow()
        if self._recent_fail_alert(key, now) is not None:
            return None
        enforced = self._enforced("fail_alert")
        record = self.ledger.append(
            "fail_alert",
            card.task_id,
            verdict=verdict,
            acceptance_reason=acceptance_reason,
            acceptance_reason_category=category_reason,
            acceptance_ok=acceptance.ok,
            acceptance_path=acceptance.path,
            agent=agent_name,
            alert_ts=iso(moment),
            dedup_key=key,
            window_s=FAIL_ALERT_WINDOW_S,
            attempt_id=attempt_id,
            fail_alert_enforced=enforced,
            stderr_tail=stderr_tail,
            failure_reason=failure_reason,
            exit_code=getattr(result, "exit_code", None),
            timed_out=getattr(result, "timed_out", None),
            actor=who,
        )
        self._append_fail_alert_queue(record)
        return record

    def dispatch(
        self,
        task_text: str,
        agent: str | None = None,
        workdir: str | os.PathLike[str] | None = None,
        force: bool = False,
        actor: str | None = None,
        now: datetime | None = None,
        card_path: str | os.PathLike[str] | None = None,
    ) -> dict:
        """Dispatch one task and return the receipt.

        Every dispatch allocates an **attempt**: an ``attempt_id``, an
        ``epoch`` and a directory ``<home>/attempts/<attempt_id>/`` (M4 —
        always under the foreman home, never under the workdir) the
        execution body can write into.  A re-dispatch of the same task id
        allocates a *new* attempt, so the artefacts of two attempts never
        mix and a receipt can always be traced back to one attempt.

        Idempotency spec (0.3.0, step 3 written down; unchanged runtime):
        the duplicate check is :meth:`Ledger.is_already_dispatched` and is
        **state based**, not history based — ``blocked`` / ``stale`` (and a
        ``running`` task with an expired lease) may be dispatched again,
        ``running`` / ``dispatched`` with a live lease may not, and
        ``done`` / ``cancelled`` need ``--force``.  A refused dispatch writes
        no ``dispatch`` event.  ``--force`` (CLI) / ``force=True`` (API)
        only *bypasses that check*: it never resets, reuses or invents an
        attempt/epoch.  The very next step is always
        :meth:`Ledger.next_attempt_id`, which allocates ``epoch + 1`` and a
        fresh ``attempt_id`` from the ``attempt`` events, and writes an
        ``attempt`` event with ``previous_attempt_id``.  Consequences:
        ``--force`` on a ``done`` task starts attempt 2 (not a replay of
        attempt 1); ``--force`` on a live ``running`` task makes the old
        receipt superseded (:meth:`_superseded` sees the epoch moved on);
        ``replan`` instead allocates a fresh task id.  A retry inside one
        attempt never writes a second ``dispatch`` event.

        **No bypass ``run_seq`` is introduced.**  ``run_seq`` only exists in
        the bypass ledger's history; the plane's counterpart is the
        ``attempt`` / ``epoch`` pair.  One-step comparison: where the bypass
        ledger increments ``run_seq`` per run to attribute a late receipt,
        the plane increments ``epoch`` per re-dispatch via
        ``next_attempt_id()``, writes an ``attempt`` event and lets
        ``_is_superseded`` compare the epoch of a receipt with the current
        one.  Semantics stay **at-least-once with the idempotency key
        ``(task_id, attempt_id)``**, never exactly-once.
        """
        who = actor or resolve_actor()
        card = parse_task_card(task_text)
        agent_name = agent or self.runner.agent
        moment = now or utcnow()

        # --- M4: did a grey switch flip since the last dispatch? ---
        # The audit runs before every early return, so a switch that was
        # flipped while the plane was idle is still recorded.
        self._audit_gate_switch(moment, who)

        # --- step 3: evidence known before the run (grey: 只记不拦) ---
        model_fields, _ = self._model_evidence(card, agent_name)

        # --- idempotency / duplicate check (before anything is written)
        if card.task_id and not force and self.ledger.is_already_dispatched(card.task_id, moment):
            state = self.ledger.state_of(card.task_id) or {}
            remaining = lease_remaining_s(state, moment)
            status = state.get("status")
            notes = [f"task {card.task_id} was already dispatched"]
            if status in ("running", "dispatched"):
                if remaining is None:
                    notes.append("the task still holds the plane")
                elif remaining > 0:
                    notes.append(f"lease still held, {remaining:.0f}s left")
                else:
                    notes.append(
                        "the lease expired — run `foreman-plane reclaim` and dispatch again"
                    )
            return {
                "ok": False,
                "blocked": True,
                "dispatched": False,
                "reason": "duplicate_task",
                "task_id": card.task_id,
                "missing": [],
                "needs_api_pending": False,
                "notes": notes,
                "status": status,
                "lease_expires_at": state.get("lease_expires_at"),
                "lease_remaining_s": remaining,
            }

        # --- gate
        decision = self.gate(card, workdir)
        if not decision.allowed:
            self.ledger.append(
                "blocked",
                card.task_id,
                reason=decision.reason,
                missing=decision.missing,
                notes=decision.notes,
                depends_on=card.depends_on,
                depends_on_unparsed=card.depends_on_unparsed,
                needs_api=card.needs_api,
                needs_api_unparsed=card.needs_api_unparsed,
                acceptance=card.acceptance,
                acceptance_unparsed=card.acceptance_unparsed,
                actor=who,
            )
            return {
                "ok": False,
                "blocked": True,
                "dispatched": False,
                "reason": decision.reason,
                "task_id": card.task_id,
                "missing": list(decision.missing),
                "needs_api_pending": decision.needs_api_pending,
                "notes": list(decision.notes),
            }

        # --- step 2a, layer 1: permission admission (grey: 只记不拦)
        permission_fields, permission_notes, permission_block = self._permission_admission(card)
        if permission_block:
            self.ledger.append(
                "blocked",
                card.task_id,
                reason="permission_not_declared",
                notes=permission_notes,
                actor=who,
                **permission_fields,
            )
            return {
                "ok": False,
                "blocked": True,
                "dispatched": False,
                "reason": "permission_not_declared",
                "task_id": card.task_id,
                "missing": [],
                "needs_api_pending": False,
                "notes": permission_notes,
            }

        # --- step 2b: concurrency gate (grey: 只记不拦)
        concurrency_fields, concurrency_notes, concurrency_block, lock_path = (
            self._concurrency_check(card, agent_name, moment)
        )
        if concurrency_block:
            self.ledger.append(
                "blocked",
                card.task_id,
                reason="concurrency_limit",
                notes=concurrency_notes,
                actor=who,
                **concurrency_fields,
            )
            return {
                "ok": False,
                "blocked": True,
                "dispatched": False,
                "reason": "concurrency_limit",
                "task_id": card.task_id,
                "missing": [],
                "needs_api_pending": False,
                "notes": concurrency_notes,
            }

        # --- allowed: dispatch, run, accept
        # Every exit from here (normal return or exception) releases the
        # concurrency lock, so a failed dispatch cannot occupy a slot.
        try:
            completed = self.ledger.completed_steps(card.task_id) if card.task_id else []

            # A previous worker died with an expired lease: record the recovery
            # before the new attempt so the trail shows why we run again.
            previous = self.ledger.state_of(card.task_id) if card.task_id else None
            recovered = False
            if (
                previous
                and previous.get("status") in ("running", "dispatched")
                and lease_expired(previous, moment)
            ):
                self.ledger.append(
                    "stale",
                    card.task_id,
                    reason="lease_expired",
                    lease_expires_at=previous.get("lease_expires_at"),
                    previous_status=previous.get("status"),
                    evaluated_at=iso(moment),
                    actor=who,
                )
                recovered = True

            lease_expires_at = iso(moment + timedelta(seconds=self.config.lease_s))

            # --- v0.3.0 (batch B): the attempt dimension -------------------
            attempt_id, epoch = self.ledger.next_attempt_id(card.task_id)
            attempt_dir = self._attempt_dir(workdir, attempt_id)
            previous_attempt_id = (previous or {}).get("attempt_id")

            # --- R3-FIX · P0-1 / P0-2: the dispatch guards ----------------
            # The order is admitted only when
            #   * it owns its task number (reserved slots are exclusive),
            #   * its final number is registered exactly once,
            #   * the executor is pinned into a verified release,
            #   * the attempt is claimed atomically, and
            #   * the production resource it writes is free.
            # A refusal writes a ``blocked`` event and **no** dispatch
            # event — and never falls back to the live files.
            guard_fields: dict[str, Any] = {}
            release_outcome = None
            claim = AttemptClaim(attempt_dir)
            guard_block: str | None = None
            try:
                if self.task_id_guard.enabled:
                    outcome = self.task_id_guard.admit(
                        card.task_id, agent_name, attempt_id=attempt_id
                    )
                    guard_fields["task_ids"] = outcome.to_dict()
                if self.release_guard.enabled:
                    release_outcome = self.release_guard.prepare()
                    guard_fields["exec_release"] = release_outcome.to_dict()
                    guard_fields["plane_package_sha256"] = running_package_digest()
                claim.acquire(card.task_id, agent_name)
                resource_key = self._resource_key(card, workdir)
                if resource_key:
                    self.resource_guard.acquire(resource_key)
                    guard_fields["resource_key"] = resource_key
            except GuardError as exc:
                guard_block = str(exc)
            if guard_block:
                claim.release()
                self.ledger.append(
                    "blocked",
                    card.task_id,
                    reason=guard_block,
                    notes=[
                        "the dispatch was refused by a guard — "
                        "nothing was executed and the live files were not used"
                    ],
                    agent=agent_name,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=who,
                    **guard_fields,
                )
                self._fail_alert(
                    card,
                    agent_name,
                    "fail",
                    AcceptanceResult(ok=False, reason=guard_block),
                    moment,
                    who,
                    attempt_id,
                    None,
                )
                return {
                    "ok": False,
                    "blocked": True,
                    "dispatched": False,
                    "reason": guard_block,
                    "task_id": card.task_id,
                    "missing": [],
                    "needs_api_pending": False,
                    "notes": ["guard refused the dispatch"],
                    "attempt_id": attempt_id,
                    "epoch": epoch,
                    **guard_fields,
                }

            # --- R2-FIX · P0-2: release isolation -----------------------
            # The attempt runs its **own copy** of the executor wrapper.
            # A task that rewrites the live wrapper while this attempt is
            # running can no longer break it (incident T-916/T-917).
            exec_snapshot = self._exec_snapshot(agent_name, attempt_dir)
            exec_fields: dict[str, Any] = {
                "wrapper_sha256": exec_snapshot.wrapper_sha256,
                "wrapper_snapshot_path": exec_snapshot.wrapper_snapshot,
                "router_sha256": exec_snapshot.fingerprint(ROUTER_LABEL),
                "harness_rules_sha256": exec_snapshot.fingerprint(HARNESS_RULES_LABEL),
                "exec_snapshot": exec_snapshot.to_dict(),
            }
            # The pinned release wins over the per-attempt copy: the
            # release is immutable and shared by every order of that
            # version, the attempt copy is only a fallback.
            token_map = dict(exec_snapshot.token_map)
            if release_outcome is not None:
                token_map.update(release_outcome.token_map)

            # --- step 2a, layer 2: snapshot hook (still before Runner.run)
            snapshot_fields = self._snapshot_hook(card, attempt_id, moment)

            self.ledger.append(
                "attempt",
                card.task_id,
                attempt_id=attempt_id,
                epoch=epoch,
                reason="recovered" if recovered else "dispatch",
                previous_attempt_id=previous_attempt_id,
                attempt_dir=str(attempt_dir),
                lease_expires_at=lease_expires_at,
                lease_s=self.config.lease_s,
                actor=who,
            )
            self.ledger.append(
                "dispatch",
                card.task_id,
                depends_on=list(card.depends_on),
                needs_api=list(card.needs_api),
                acceptance=card.acceptance,
                needs_api_pending=decision.needs_api_pending,
                agent=agent_name,
                workdir=str(workdir) if workdir else None,
                force=bool(force),
                lease_expires_at=lease_expires_at,
                lease_s=self.config.lease_s,
                completed_steps=list(completed),
                recovered=recovered,
                attempt_id=attempt_id,
                epoch=epoch,
                attempt_dir=str(attempt_dir),
                card_path=str(card_path) if card_path else None,
                card_sha256=_sha256_text(task_text),
                # M4: the effective grey switches of this dispatch
                enforced=self._enforced_snapshot(),
                actor=who,
                **permission_fields,
                **snapshot_fields,
                **concurrency_fields,
                **model_fields,
                **exec_fields,
                **guard_fields,
            )
            self.ledger.append(
                "running",
                card.task_id,
                agent=agent_name,
                lease_expires_at=lease_expires_at,
                lease_s=self.config.lease_s,
                attempt_id=attempt_id,
                epoch=epoch,
                actor=who,
            )
            result, attempts = self._run_with_retries(
                card.task_id,
                agent_name,
                task_text,
                workdir,
                completed,
                attempt_id=attempt_id,
                attempt_dir=attempt_dir,
                token_map=token_map,
            )

            # The acceptance reads the artefact of **this** attempt: a relative
            # path is looked up in the attempt directory first, the base
            # directory is only the fallback for bodies that predate it.
            acceptance: AcceptanceResult = verify(
                card.acceptance,
                exit_code=result.exit_code,
                base_dir=workdir,
                attempt_dir=attempt_dir,
            )
            acceptance_ok: bool | None = None if card.acceptance is None else acceptance.ok
            verdict = self._verdict(card, result, acceptance_ok)

            # --- step 3: final evidence (with the artefact readback) ---
            model_fields_done, model_notes = self._model_evidence(
                card, agent_name, acceptance
            )
            if self._enforced("model_evidence") and (
                model_fields_done.get("model_evidence", {}).get("verified") is not True
            ):
                # reserved fail-closed switch: with the default False this
                # branch is dead and no verdict is ever changed
                verdict = "fail"

            # The race: the task was cancelled (or a newer attempt took over)
            # while the worker was still running.  The receipt must not be
            # taken for the success of the current attempt.
            superseded, superseded_reason = self._superseded(card.task_id, epoch)

            # --- R3-FIX: did the live run package change under us? ------
            # The order itself is unaffected (it runs the pinned copies
            # and the plane runs the code it imported), so the drift is
            # reported as evidence instead of failing the verdict.
            release_drift = None
            if release_outcome is not None:
                release_drift = self.release_guard.check_drift(release_outcome)
                if release_drift:
                    guard_fields["release_drift"] = release_drift

            self.ledger.append(
                "done",
                card.task_id,
                verdict=verdict,
                acceptance_ok=acceptance_ok,
                exit_code=result.exit_code,
                duration_s=round(result.duration_s, 3),
                timed_out=result.timed_out,
                agent=agent_name,
                acceptance_reason=acceptance.reason,
                acceptance_path=acceptance.path,
                acceptance_sha256=acceptance.sha256,
                acceptance_size=acceptance.size_bytes,
                acceptance_checks=acceptance.checks,
                stderr_tail=_tail(result.stderr, 500),
                attempts=attempts,
                completed_steps=list(completed),
                attempt_id=attempt_id,
                epoch=epoch,
                attempt_dir=str(attempt_dir),
                superseded=superseded,
                superseded_reason=superseded_reason,
                actor=who,
                **snapshot_fields,
                **model_fields_done,
                **guard_fields,
            )
            # --- step 2b: fail_alert right after a red done (24h dedup) ---
            self._fail_alert(
                card, agent_name, verdict, acceptance, moment, who, attempt_id, result
            )
            notes = list(decision.notes)
            notes.extend(permission_notes)
            notes.extend(concurrency_notes)
            notes.extend(model_notes)
            if snapshot_fields.get("snapshot_reason"):
                notes.append(f"snapshot: {snapshot_fields['snapshot_reason']} — recorded, not blocked")
            if completed:
                notes.append(
                    "re-dispatch: "
                    + ", ".join(completed)
                    + " already done — handed to the execution body as {completed_steps}"
                )
            if superseded:
                notes.append(
                    f"the receipt was discarded ({superseded_reason}) — it does not "
                    "close the task"
                )
            return {
                "ok": verdict == "pass" and not superseded,
                "blocked": False,
                "dispatched": True,
                "task_id": card.task_id,
                "verdict": None if superseded else verdict,
                "raw_verdict": verdict,
                "acceptance_ok": acceptance_ok,
                "acceptance_reason": acceptance.reason,
                "acceptance_path": acceptance.path,
                "acceptance_sha256": acceptance.sha256,
                "acceptance_size": acceptance.size_bytes,
                "needs_api_pending": decision.needs_api_pending,
                "exit_code": result.exit_code,
                "duration_s": round(result.duration_s, 3),
                "timed_out": result.timed_out,
                "stderr": _tail(result.stderr),
                "notes": notes,
                # --- v0.3.0 ---
                "completed_steps": list(completed),
                "skipped_steps": list(completed),
                "resumed": bool(completed),
                "attempts": attempts,
                "retries": max(0, attempts - 1),
                "recovered": recovered,
                "lease_expires_at": lease_expires_at,
                "lease_remaining_s": float(self.config.lease_s),
                # --- v0.3.0 (batch B): attempt dimension ---
                "attempt_id": attempt_id,
                "epoch": epoch,
                "attempt_dir": str(attempt_dir),
                "previous_attempt_id": previous_attempt_id,
                # --- R2-FIX · P0-2: which wrapper really ran ---
                **exec_fields,
                **guard_fields,
                "superseded": superseded,
                "superseded_reason": superseded_reason,
                # --- step 2a (only present when the card declares a snapshot) ---
                **(
                    {
                        "snapshot_dir": snapshot_fields.get("snapshot_dir"),
                        "rollback_script": snapshot_fields.get("rollback_script"),
                    }
                    if snapshot_fields
                    else {}
                ),
                # --- step 3 (only present with model related evidence) ---
                **model_fields_done,
            }
        finally:
            self._release_concurrency_lock(lock_path)
            # R3-FIX: the production resource is free again.
            self.resource_guard.release()

    # ------------------------------------------------------------------
    # R3-FIX — the resource key of a card (the artefact it writes)
    # ------------------------------------------------------------------
    def _resource_key(
        self,
        card: TaskCard,
        workdir: str | os.PathLike[str] | None,
    ) -> str | None:
        """The production resource a card writes.

        The acceptance artefact of the card is the file the execution
        body writes.  Two dispatches of the same card compete for the
        same key, so the second one is refused instead of writing the
        same file.

        Args:
            card: The parsed card.
            workdir: The working directory of the dispatch.

        Returns:
            The absolute path of the artefact (``None`` when the card has
            no acceptance path).
        """
        path, _checks = parse_acceptance(card.acceptance)
        if not path:
            return None
        if os.path.isabs(path):
            return os.path.normpath(path)
        base = Path(workdir) if workdir else Path(self.config.home)
        return os.path.normpath(str(base / path))

    # ------------------------------------------------------------------
    def retry_policy(self, agent: str) -> RetryPolicy | None:
        """Backoff policy of an execution body — ``None`` means "no retry"."""
        return RetryPolicy.from_spec(self.config.agents.get(agent))

    def _runner_takes(self, keyword: str) -> bool:
        """True when the runner accepts ``keyword``.

        Custom runners written for 0.2.x do not know the new keywords; they
        keep working, they simply do not receive the extra context.
        """
        try:
            parameters = inspect.signature(self.runner.run).parameters
        except (TypeError, ValueError):  # pragma: no cover - exotic runners
            return False
        if keyword in parameters:
            return True
        return any(
            item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
        )

    def _runner_takes_completed_steps(self) -> bool:
        """True when the runner accepts the ``completed_steps`` keyword."""
        return self._runner_takes("completed_steps")

    def _run_once(
        self,
        task_text: str,
        workdir: str | os.PathLike[str] | None,
        agent_name: str,
        task_id: str | None,
        completed: list[str],
        attempt_id: str | None = None,
        attempt_dir: str | os.PathLike[str] | None = None,
        token_map: dict[str, str] | None = None,
    ) -> RunResult:
        kwargs: dict[str, Any] = {
            "workdir": workdir,
            "agent": agent_name,
            "task_id": task_id,
        }
        if self._runner_takes_completed_steps():
            kwargs["completed_steps"] = list(completed)
        if self._runner_takes("attempt_id"):
            kwargs["attempt_id"] = attempt_id
        if self._runner_takes("attempt_dir"):
            kwargs["attempt_dir"] = attempt_dir
        if self._runner_takes("token_map"):
            kwargs["token_map"] = token_map
        return self.runner.run(task_text, **kwargs)

    def _run_with_retries(
        self,
        task_id: str | None,
        agent_name: str,
        task_text: str,
        workdir: str | os.PathLike[str] | None,
        completed: list[str],
        attempt_id: str | None = None,
        attempt_dir: str | os.PathLike[str] | None = None,
        token_map: dict[str, str] | None = None,
    ) -> tuple[RunResult, int]:
        """Run the execution body, retrying with exponential backoff.

        A retry never writes a second ``dispatch`` event: the task stays
        idempotent and the dependency graph counts it once.  Every retry
        writes a ``retry`` event and refreshes the lease.
        """
        policy = self.retry_policy(agent_name)
        attempts = 0
        result: RunResult | None = None
        while True:
            attempts += 1
            result = self._run_once(
                task_text,
                workdir,
                agent_name,
                task_id,
                completed,
                attempt_id=attempt_id,
                attempt_dir=attempt_dir,
                token_map=token_map,
            )
            if policy is None or attempts >= policy.max_attempts:
                break
            if result.exit_code not in policy.retry_on_exit_codes:
                break
            delay = round(policy.base_delay_s * (2 ** (attempts - 1)), 3)
            self.ledger.append(
                "retry",
                task_id,
                attempt=attempts,
                mode="backoff",
                attempt_id=attempt_id,
                max_attempts=policy.max_attempts,
                delay_s=delay,
                exit_code=result.exit_code,
                agent=agent_name,
                stderr=_tail(result.stderr, 300),
            )
            # the worker is alive: it just failed — move the lease forward
            self.ledger.append(
                "heartbeat",
                task_id,
                lease_expires_at=iso(utcnow() + timedelta(seconds=self.config.lease_s)),
                lease_s=self.config.lease_s,
                reason="retry",
                attempt=attempts,
            )
            if delay > 0:
                time.sleep(delay)
        assert result is not None  # the loop always runs at least once
        return result, attempts

    # ------------------------------------------------------------------
    @staticmethod
    def _verdict(card: TaskCard, result: RunResult, acceptance_ok: bool | None) -> str:
        if acceptance_ok is False:
            return "fail"
        if result.exit_code == 0:
            return "pass"
        # a failing exit code is expected when the acceptance string pins it
        if card.acceptance and "exit_code=" in card.acceptance:
            return "pass"
        return "fail"

    # ------------------------------------------------------------------
    def status(self, task_id: str | None = None) -> dict:
        """Ledger summary, optionally for one task.

        Since v0.3.0 every task also carries the observability fields of the
        failure & recovery machinery: ``lease_expires_at``,
        ``lease_remaining_s``, ``age_s``, ``completed_steps`` /
        ``completed_steps_count``, ``recoveries`` and ``retries``.  No
        existing field changed its meaning — the new ones are additions.
        """
        states = self.ledger.states()
        moment = utcnow()
        for state in states.values():
            annotate_state(state, moment)
        if task_id is not None:
            state = states.get(task_id)
            return {
                "ok": True,
                "home": str(self.config.home),
                "ledger_path": str(self.config.ledger_path),
                "task_id": task_id,
                "task": state,
                "known": state is not None,
            }
        counts: dict[str, int] = {}
        for state in states.values():
            status = str(state.get("status"))
            counts[status] = counts.get(status, 0) + 1
        return {
            "ok": True,
            "home": str(self.config.home),
            "ledger_path": str(self.config.ledger_path),
            "counts": counts,
            "tasks": states,
        }

    # ------------------------------------------------------------------
    # failure & recovery operations (v0.3.0)
    # ------------------------------------------------------------------
    def heartbeat(self, task_id: str, now: datetime | None = None) -> dict:
        """Refresh the lease of a running task."""
        state = self.ledger.state_of(task_id)
        if state is None:
            raise UnknownTaskError(task_id)
        status = state.get("status")
        if status not in ("running", "dispatched"):
            return {
                "ok": False,
                "task_id": task_id,
                "status": status,
                "reason": "task_not_running",
                "notes": [f"only a running task holds a lease, this one is {status}"],
            }
        moment = now or utcnow()
        expiry = iso(moment + timedelta(seconds=self.config.lease_s))
        was_expired = lease_expired(state, moment)
        record = self.ledger.append(
            "heartbeat",
            task_id,
            lease_expires_at=expiry,
            lease_s=self.config.lease_s,
            previous_lease_expires_at=state.get("lease_expires_at"),
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": status,
            "lease_expires_at": expiry,
            "lease_remaining_s": float(self.config.lease_s),
            "lease_was_expired": was_expired,
            "event": record,
        }

    def checkpoint(self, task_id: str, step: str, artifact: str | None = None) -> dict:
        """Record that one step of a task is done."""
        state = self.ledger.state_of(task_id)
        if state is None:
            raise UnknownTaskError(task_id)
        name = (step or "").strip()
        if not name:
            return {
                "ok": False,
                "task_id": task_id,
                "reason": "step_missing",
                "notes": ["a checkpoint needs a step name"],
            }
        record = self.ledger.append("checkpoint", task_id, step=name, artifact=artifact)
        return {
            "ok": True,
            "task_id": task_id,
            "step": name,
            "artifact": artifact,
            "completed_steps": self.ledger.completed_steps(task_id),
            "event": record,
        }

    def reclaim(
        self,
        task_id: str | None = None,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """Mark tasks whose lease expired as ``stale`` — they can run again."""
        moment = now or utcnow()
        states = self.ledger.states()
        if task_id is not None and task_id not in states:
            raise UnknownTaskError(task_id)
        marked: list[dict] = []
        active: list[dict] = []
        skipped: list[dict] = []
        targets = [task_id] if task_id is not None else sorted(states)
        for tid in targets:
            state = states.get(tid)
            if state is None:
                skipped.append({"task_id": tid, "status": None, "reason": "unknown_task"})
                continue
            status = state.get("status")
            if status not in ("running", "dispatched"):
                skipped.append({"task_id": tid, "status": status, "reason": "not_running"})
                continue
            expiry = state.get("lease_expires_at")
            if not expiry:
                # a ledger written before v0.3.0 has no lease at all — such a
                # task is never reclaimed automatically
                skipped.append({"task_id": tid, "status": status, "reason": "no_lease"})
                continue
            remaining = lease_remaining_s(state, moment)
            if remaining is not None and remaining > 0:
                active.append(
                    {
                        "task_id": tid,
                        "status": status,
                        "lease_expires_at": expiry,
                        "lease_remaining_s": remaining,
                    }
                )
                continue
            marked.append(
                {
                    "task_id": tid,
                    "status": status,
                    "lease_expires_at": expiry,
                    "lease_remaining_s": remaining,
                }
            )
            if not dry_run:
                self.ledger.append(
                    "stale",
                    tid,
                    reason="lease_expired",
                    lease_expires_at=expiry,
                    previous_status=status,
                    evaluated_at=iso(moment),
                )
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "now": iso(moment),
            "marked": marked,
            "active": active,
            "skipped": skipped,
            "marked_count": len(marked),
            "active_count": len(active),
            "skipped_count": len(skipped),
        }

    # ------------------------------------------------------------------
    # the attempt dimension (v0.3.0, batch B)
    # ------------------------------------------------------------------
    def _attempt_dir(
        self, workdir: str | os.PathLike[str] | None, attempt_id: str
    ) -> Path:
        """The artefact directory of one attempt: ``<home>/attempts/<id>``.

        M4 — the attempt directory has **one** place: the foreman home.
        Before, it followed the *workdir* of the dispatch, so an
        interactive dispatch scattered empty ``attempts/`` folders over
        the workspace (and the cron dispatch used another one).  The
        artefacts of a run therefore always live next to the ledger that
        describes them.

        ``workdir`` is still accepted (and ignored) so that the calling
        code and the tests keep their signature.  The directory is created
        best effort — a read only home must not break the dispatch, the
        execution body then simply cannot use it.
        """
        path = self.config.home / "attempts" / attempt_id
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return path

    # ------------------------------------------------------------------
    def _exec_snapshot(
        self, agent_name: str, attempt_dir: str | os.PathLike[str]
    ) -> ExecutorSnapshot:
        """Snapshot the executor of one attempt (R2-FIX · P0-2).

        The wrapper of the agent is found in its command template — no
        path is hardcoded.  The extra files to fingerprint (router,
        harness rules, ...) come from the agent registry key
        ``exec_fingerprint_files`` (``{path: label}`` or a list of
        paths).  A failure is never fatal: the attempt then runs against
        the live file and the reason is recorded.
        """
        spec = self.config.agents.get(agent_name)
        if not isinstance(spec, dict):
            spec = {}
        template = str(spec.get("command") or "")
        sources = spec.get("exec_fingerprint_files")
        try:
            return snapshot_executor(template, attempt_dir, fingerprint_sources=sources)
        except Exception as exc:  # pragma: no cover - defensive
            return ExecutorSnapshot(
                applied=False,
                reason=f"snapshot_error:{exc}",
                package_version=ExecutorSnapshot().package_version,
            )

    def _superseded(self, task_id: str | None, epoch: int) -> tuple[bool, str | None]:
        """Did the task move on while the worker was running?

        Two cases make the receipt of this attempt worthless as a result of
        *this* task:

        * the task was cancelled while the worker ran;
        * a newer attempt was started meanwhile (the epoch moved on).

        In both cases the receipt is written to the ledger but the fold
        refuses to take it for the current state — the late receipt is
        counted instead.
        """
        if not task_id:
            return False, None
        state = self.ledger.state_of(task_id)
        if not state:
            return False, None
        if state.get("status") == "cancelled":
            return True, "cancelled_during_run"
        current = state.get("epoch")
        try:
            current_int = int(current) if current is not None else None
        except (TypeError, ValueError):
            current_int = None
        if current_int is not None and current_int != int(epoch):
            return True, "superseded_by_new_attempt"
        return False, None

    def attempts(self, task_id: str) -> dict:
        """Every attempt of a task plus the state of the current one."""
        state = self.ledger.state_of(task_id)
        if state is None:
            raise UnknownTaskError(task_id)
        return {
            "ok": True,
            "task_id": task_id,
            "attempt_state": infer_attempt_state(state),
            "current_attempt_id": state.get("attempt_id"),
            "epoch": state.get("epoch"),
            "attempts": self.ledger.attempts(task_id),
            "late_receipts": int(state.get("late_receipts") or 0),
            "acceptance_evidence": state.get("acceptance_evidence"),
        }

    def retry(
        self,
        task_id: str,
        card_text: str | None = None,
        card_path: str | os.PathLike[str] | None = None,
        agent: str | None = None,
        workdir: str | os.PathLike[str] | None = None,
        reason: str = "",
        force: bool = False,
        dry_run: bool = False,
        actor: str | None = None,
    ) -> dict:
        """Run a task again — an explicit, **new** attempt.

        The difference to ``reclaim`` is the whole point:

        * ``reclaim`` is **passive** — it only marks a task whose lease
          expired as ``stale``; nothing is executed;
        * ``retry`` is **active** — it allocates a new attempt, runs the
          execution body again and accepts the artefact of *that* attempt.

        The card of the task is taken from ``card_text``, from
        ``card_path`` or from the path the last dispatch recorded.
        """
        state = self.ledger.state_of(task_id)
        if state is None:
            raise UnknownTaskError(task_id)
        text = self._card_text_for(task_id, card_text, card_path, workdir)
        if text is None:
            return {
                "ok": False,
                "task_id": task_id,
                "reason": "card_unavailable",
                "notes": [
                    "the card of the task is unknown — pass --card with the card file",
                ],
            }
        current = self.ledger.attempt_of(task_id) or {}
        attempt_state = infer_attempt_state(state)
        if not force and attempt_state == "still_running":
            return {
                "ok": False,
                "task_id": task_id,
                "reason": "attempt_still_running",
                "attempt_state": attempt_state,
                "notes": [
                    "the current attempt still holds a lease — "
                    "use --force to run it anyway"
                ],
            }
        attempt_id, epoch = self.ledger.next_attempt_id(task_id)
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "epoch": epoch,
                "previous_attempt_id": current.get("attempt_id"),
                "attempt_state": attempt_state,
                "notes": ["dry run — nothing was written, nothing was executed"],
            }
        self.ledger.append(
            "retry",
            task_id,
            mode="explicit",
            attempt_id=attempt_id,
            epoch=epoch,
            previous_attempt_id=current.get("attempt_id"),
            reason=reason,
            actor=actor or resolve_actor(),
        )
        receipt = self.dispatch(
            text,
            agent=agent,
            workdir=workdir,
            force=True,
            actor=actor,
            card_path=card_path,
        )
        receipt["retry_mode"] = "explicit"
        receipt["previous_attempt_id"] = current.get("attempt_id")
        receipt.setdefault("attempt_id", attempt_id)
        receipt.setdefault("epoch", epoch)
        return receipt

    def _card_text_for(
        self,
        task_id: str,
        card_text: str | None,
        card_path: str | os.PathLike[str] | None,
        workdir: str | os.PathLike[str] | None,
    ) -> str | None:
        """The card of a task: explicit text, explicit path or the
        path the last dispatch recorded."""
        if card_text:
            return card_text
        candidates: list[Path] = []
        if card_path:
            candidates.append(Path(card_path).expanduser())
        for record in reversed(self.ledger.events(task_id)):
            if record.get("event") != "dispatch":
                continue
            detail = record.get("detail") or {}
            recorded = record.get("card_path") or detail.get("card_path")
            if recorded:
                path = Path(str(recorded)).expanduser()
                if not path.is_absolute():
                    base = Path(workdir).expanduser() if workdir else self.config.home
                    path = base / path
                candidates.append(path)
            break
        for path in candidates:
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                continue
        return None

    def cancel(self, task_id: str, reason: str = "") -> dict:
        """Cancel a task; unknown ids raise ``UnknownTaskError``."""
        record = self.ledger.cancel(task_id, reason)
        return {"ok": True, "task_id": task_id, "event": record}

    def replan(self, task_id: str, reason: str = "", new_task_id: str | None = None) -> dict:
        """Re-plan a task; unknown ids raise ``UnknownTaskError``."""
        record = self.ledger.replan(task_id, reason, new_task_id)
        return {"ok": True, "task_id": task_id, "event": record}

    def ready_tasks(self) -> list[dict]:
        """Tasks that are not finished but whose dependencies are satisfied now."""
        states = self.ledger.states()
        out: list[dict] = []
        for task_id, state in states.items():
            if state.get("status") not in ("dispatched", "blocked", "stale"):
                continue
            missing = [
                dep
                for dep in (state.get("depends_on") or [])
                if not self.ledger.is_dependency_satisfied(dep)
            ]
            if not missing:
                out.append({"task_id": task_id, "status": state.get("status"), "missing": []})
        return out

    def blocked_tasks(self) -> list[dict]:
        """Tasks currently blocked, with the reason recorded in the ledger."""
        out: list[dict] = []
        for task_id, state in self.ledger.states().items():
            if state.get("status") != "blocked":
                continue
            out.append(
                {
                    "task_id": task_id,
                    "reason": state.get("reason"),
                    "missing": list(state.get("missing") or []),
                    "ts": state.get("last_ts"),
                }
            )
        return out
