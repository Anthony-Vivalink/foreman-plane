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
import signal
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .acceptance import AcceptanceResult, parse_acceptance, verify
from .config import (
    ForemanConfig,
    ensure_dirs,
    load_config,
    load_settings,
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
    _create_lock_file,
    _unlink_if_same,
    running_package_digest,
)
from .ledger import (
    DecisionSnapshot,
    Ledger,
    LedgerUnreadable,
    ReceiptState,
    annotate_state,
    infer_attempt_state,
    iso,
    lease_expired,
    lease_remaining_s,
    parse_timestamp,
    utcnow,
)
from .isolation import (
    Isolation,
    WriteSet,
    build_write_set,
    is_managed_rel,
    parse_acceptance_path,
)
from .accepted import (
    AcceptedRegistry,
    canonical_resource,
    fold_source_proof,
    is_under,
    normalise_resource,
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

#: R5-FIX — the exit code of a worker that was stopped because the plane
#: (the lease of the attempt) was lost while it was still running.
LEASE_LOST_EXIT_CODE = 143

#: R5-FIX — how long the plane waits for the lock of a task.  The same
#: lock serialises the renewal, the takeover, the reclaim and the commit
#: endpoint, so a short wait is enough to serialise them without
#: blocking the plane for long.
LEASE_LOCK_WAIT_S = float(os.environ.get("FOREMAN_LEASE_LOCK_WAIT_S", "2.0") or 2.0)


# R9-FIX (§3.3) — in-process fallback for a revocation whose durable
# marker could not be persisted (e.g. os.replace fails).  Keyed by home so
# another Dispatcher instance sharing the same home in this process still
# fails closed.
_LEASE_LOSS_FALLBACK: set[tuple[str, str, int]] = set()

# Missing proof blocks an action; it does not prove a competing winner.
_LEASE_UNCERTAIN = frozenset({
    "unknown_state", "owner_unknown", "epoch_unknown", "epoch_invalid",
    "lease_unknown", "lease_invalid", "task_lock_busy", "closure_pending",
})


@dataclass
class RunResult:
    """Outcome of one execution body run (SPEC §6)."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0
    #: pids of the process group that survived the cleanup (R7-FIX · M2)
    residual_pids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "duration_s": self.duration_s,
            "residual_pids": list(self.residual_pids),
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
        tick: Callable[[], None] | None = None,
        tick_interval_s: float = 30.0,
        lease_state: dict | None = None,
        write_receipt_fd: int | None = None,
    ) -> RunResult:
        """Run one task.  Never raises: failures become exit codes.

        The attempt context is handed to the execution body twice: through
        the environment (``FOREMAN_ATTEMPT_ID``, ``FOREMAN_ATTEMPT_DIR``,
        ``FOREMAN_WORKDIR``) and through the ``{attempt_dir}`` placeholder
        of the command template.

        ``token_map`` (R2-FIX · P0-2) points the execution at the
        **snapshot** of the executor wrapper that belongs to this attempt,
        so a live rewrite of the wrapper cannot break a running attempt.

        ``tick`` (R4-FIX) is called while the worker is still alive: the
        plane uses it to renew the lease of the attempt, so a task that
        runs longer than the lease (9652 ran 1108s against a 900s lease)
        never loses the plane while it is still working.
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
        env.pop("FOREMAN_WRITE_RECEIPT_FD", None)
        if write_receipt_fd is not None:
            env["FOREMAN_WRITE_RECEIPT_FD"] = str(write_receipt_fd)
        started = time.monotonic()
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
                tokens,
                pass_fds=() if write_receipt_fd is None else (write_receipt_fd,),
                cwd=str(workdir) if workdir else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                # R5-FIX: the worker gets its own process group, so the
                # plane can stop the **whole tree** (the body, the agent,
                # the tools it spawned) instead of one process only.
                start_new_session=True,
            )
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
        # R4-FIX: wait in slices instead of one blocking call, so the
        # lease of the attempt can be renewed while the worker runs.
        deadline = started + timeout
        interval = max(0.05, float(tick_interval_s or 30.0))
        stdout_text = ""
        stderr_text = ""
        timed_out = False
        lease_lost = False
        tick_error = ""
        survivors: list[int] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                survivors = self._stop_process_tree(proc)
                try:
                    stdout_text, stderr_text = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                    stdout_text, stderr_text = "", ""
                timed_out = True
                break
            if lease_state is not None and lease_state.get("lost"):
                # R5-FIX: the plane was lost (a newer attempt took over).
                # The worker is stopped — a body that keeps running would
                # write into a target that no longer belongs to it.
                lease_lost = True
                survivors = self._stop_process_tree(proc)
                try:
                    stdout_text, stderr_text = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                    stdout_text, stderr_text = "", ""
                break
            try:
                stdout_text, stderr_text = proc.communicate(timeout=min(interval, remaining))
                break
            except subprocess.TimeoutExpired:
                # the worker is alive — let the caller renew its lease
                if tick is not None:
                    try:
                        tick()
                    except Exception as exc:
                        # R6-FIX (M2) — a broken tick is **not** a healthy
                        # lease: the plane does not know any more whether
                        # the lease is still ours.  The old code swallowed
                        # the error (``except Exception: pass``) and kept
                        # the worker running, so a dead heartbeat looked
                        # like a healthy attempt.  Fail closed: the worker
                        # is stopped and the attempt reports the loss of
                        # the lease.
                        lease_lost = True
                        tick_error = f"the heartbeat failed: {exc}"
                        if lease_state is not None:
                            lease_state["lost"] = True
                        survivors = self._stop_process_tree(proc)
                        try:
                            stdout_text, stderr_text = proc.communicate(timeout=10)
                        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                            stdout_text, stderr_text = "", ""
                        break
                continue
        duration = time.monotonic() - started
        if lease_lost:
            result = RunResult(
                exit_code=LEASE_LOST_EXIT_CODE,
                stdout=stdout_text or "",
                stderr=stderr_text
                or tick_error
                or "the lease of the attempt was lost — the worker was stopped",
                duration_s=duration,
                residual_pids=list(survivors),
            )
            self._write_log(task_id, agent_name, result, attempt_id)
            return result
        if timed_out:
            result = RunResult(
                exit_code=124,
                stdout=stdout_text or "",
                stderr=stderr_text or f"timeout after {timeout}s",
                timed_out=True,
                duration_s=duration,
                residual_pids=list(survivors),
            )
            self._write_log(task_id, agent_name, result, attempt_id)
            return result
        # R7-FIX (M2) — a leader that exited normally may still have
        # left children in its process group.  Stop the whole tree and
        # carry the survivors to the commit endpoint.
        survivors = self._stop_process_tree(proc)
        result = RunResult(
            exit_code=int(proc.returncode or 0),
            stdout=stdout_text or "",
            stderr=stderr_text or "",
            duration_s=duration,
            residual_pids=list(survivors),
        )
        self._write_log(task_id, agent_name, result, attempt_id)
        return result

    # ------------------------------------------------------------------
    @staticmethod
    def _process_group_members(pgid: int | None) -> list[int]:
        """The pids that still live in the process group ``pgid``.

        R6-FIX (M2) — the old cleanup only looked at the **leader** of the
        group: as soon as the leader was gone the cleanup returned and
        the children of the body kept running (and kept writing).  The
        group is read from ``/proc`` — the leader is not enough.
        """
        if not pgid or pgid <= 1:
            return []
        members: list[int] = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            # R7-FIX (M2) — an unreadable /proc is not an empty group:
            # return an unknown sentinel so the caller fails closed.
            return [-1]
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/stat", "rb") as handle:
                    raw = handle.read().decode("utf-8", "replace")
            except FileNotFoundError:
                # the process vanished between listdir and open
                continue
            except OSError:
                # an entry we cannot read may still be a member — fail
                # closed instead of reporting an empty group
                return [-1]
            try:
                # the fields after the (comm) field: state ppid pgrp ...
                rest = raw[raw.rindex(")") + 1 :].split()
                group = int(rest[2])
            except (ValueError, IndexError):
                continue
            if group == pgid:
                members.append(int(entry))
        return members

    @classmethod
    def _stop_process_tree(cls, proc: subprocess.Popen, grace_s: float = 5.0) -> list[int]:
        """Stop the worker **and everything it spawned** (R5-FIX / R6-FIX).

        The worker runs in its own process group (``start_new_session``),
        so a signal to the group reaches the body, the agent and every
        tool the body started.  ``SIGTERM`` first, ``SIGKILL`` after the
        grace period.

        R6-FIX (M2): the cleanup waits for the **whole group**, not only
        for the leader — a child that ignores ``SIGTERM`` is killed, and
        the pids that survived are returned as evidence.
        """
        # R8 — the leader may already be reaped when this runs (the
        # normal communicate() path).  It was started with a new session,
        # so its pid is also its process-group id; never fall back to
        # None (which silently skipped killpg and /proc enumeration).
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid if proc.pid > 1 else None
        if pgid is None or pgid <= 1:
            pgid = proc.pid if proc.pid > 1 else None
        own_group = os.getpgid(0) if hasattr(os, "getpgid") else None

        def _signal(sig: int) -> None:
            if pgid is not None and pgid != own_group:
                try:
                    os.killpg(pgid, sig)
                    return
                except OSError:  # pragma: no cover - defensive
                    pass
            try:
                proc.send_signal(sig)
            except OSError:  # pragma: no cover - defensive
                pass

        # R7-FIX (M2) — always signal the group, even when the leader was
        # already polled/reaped: the children of the group are still there
        # and ignoring SIGTERM leaves them running.
        _signal(signal.SIGTERM)
        deadline = time.monotonic() + max(0.1, float(grace_s))
        while time.monotonic() < deadline:
            members = cls._process_group_members(pgid)
            if proc.poll() is not None and members == []:
                return []
            time.sleep(0.05)
        # the leader is gone but the group is not: kill the rest
        _signal(signal.SIGKILL)
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            members = cls._process_group_members(pgid)
            if proc.poll() is not None and members == []:
                return []
            time.sleep(0.05)
        members = cls._process_group_members(pgid) or []
        # consume the leader's exit status as well: a surviving leader is
        # evidence too and must be reported to the commit endpoint.
        if proc.poll() is None and proc.pid not in members:
            members.append(proc.pid)
        return members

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
        # R6-FIX (M2) — the loss of a lease is **irreversible**: the key
        # is the (task, epoch) pair of the generation that lost it.  A
        # later check can never give the lease back to that generation.
        self._lease_lost: dict[tuple[str, int], str] = {}

    # ------------------------------------------------------------------
    def gate(
        self,
        card: TaskCard,
        workdir: str | os.PathLike[str] | None = None,
        snapshot: DecisionSnapshot | None = None,
    ) -> GateDecision:
        return evaluate_gate(card, self.ledger, base_dir=workdir, snapshot=snapshot)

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
            "attempt_id": record.get("attempt_id"),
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
            "timed_out": record.get("timed_out"),
            "commit_reason": record.get("commit_reason"),
        }
        try:
            with open(self.config.home / FAIL_ALERT_QUEUE_FILE, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as exc:
            # R8 — a queue write failure must leave evidence instead of
            # disappearing silently.  The ledger event still exists, and
            # this second event records why the machine copy is missing.
            try:
                self.ledger.append(
                    "fail_alert_queue_error",
                    record.get("task_id"),
                    error=str(exc),
                    alert_ts=record.get("ts"),
                    attempt_id=record.get("attempt_id"),
                    actor=record.get("actor"),
                )
            except Exception:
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
        commit_reason: str | None = None,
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
            **({"commit_reason": commit_reason} if commit_reason else {}),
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
        def reject_duplicate(state: dict) -> dict:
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
            # R4-FIX: the refusal is recorded as a rejection of **this**
            # request; the attempt that holds the task keeps it.
            self.ledger.append(
                "rejected",
                card.task_id,
                reason="duplicate_task",
                notes=notes,
                holder_attempt_id=state.get("attempt_id"),
                holder_epoch=state.get("epoch"),
                holder_status=status,
                actor=who,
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

        if card.task_id and not force and self.ledger.is_already_dispatched(card.task_id, moment):
            # A caller retrying a lost receipt may encounter a live owner
            # or an already-done owner. Help close it, never rerun its body.
            if (self._pending_closure_path(card.task_id).exists()
                    or self._commit_journal_path(card.task_id).exists()):
                self._replay_pending_closures(card.task_id, who)
            return reject_duplicate(self.ledger.state_of(card.task_id) or {})

        # --- gate
        decision = self.gate(card, workdir)
        if not decision.allowed:
            holder = self._live_holder(card.task_id, moment)
            self.ledger.append(
                "rejected" if holder else "blocked",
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
                holder_attempt_id=(holder or {}).get("attempt_id"),
                holder_epoch=(holder or {}).get("epoch"),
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
        # R7-FIX (M5) — the locks of this dispatch are declared **before**
        # the ``try``: the old code initialised them in the middle of the
        # block, so an exception in front of it made the ``finally``
        # raise ``UnboundLocalError`` and hide the real error.
        owned_resource_locks: list[Path] = []
        lock_owner = str("")
        try:
            completed = self.ledger.completed_steps(card.task_id) if card.task_id else []

            # R7-FIX (M1/M5) — stale recovery, attempt selection and the
            # registration of the new generation are one atomic step under
            # the same task lock the renewal and the commit use.
            with self._lease_lock(card.task_id) as lease_locked:
                if not lease_locked:
                    holder = self._live_holder(card.task_id, moment)
                    self.ledger.append(
                        "rejected" if holder else "blocked",
                        card.task_id,
                        reason="task_lock_busy",
                        notes=[
                            "another plane is changing the state of the task — nothing was executed"
                        ],
                        agent=agent_name,
                        actor=who,
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "dispatched": False,
                        "reason": "task_lock_busy",
                        "task_id": card.task_id,
                        "missing": [],
                        "needs_api_pending": False,
                        "notes": ["the task lock is busy — try again"],
                    }
                # Do not let a new dispatch erase the owner needed to
                # resolve a previous publication, even with force=True.
                if not self._recover_closures_locked(card.task_id, who):
                    return {"ok": False, "blocked": True, "dispatched": False,
                            "reason": "closure_pending", "task_id": card.task_id,
                            "missing": [], "needs_api_pending": False,
                            "notes": ["previous publication still needs proof"]}
                # Two requests may both have passed preflight before either
                # owned this lock. Recheck before allocating a generation or
                # taking a claim, including when the first has already ended.
                admission = self.ledger.decision_snapshot()
                if admission.unreadable is not None or admission.has_unproven_operation(card.task_id):
                    return {
                        "ok": False, "blocked": True, "dispatched": False,
                        "reason": "unknown_state", "task_id": card.task_id,
                        "missing": [], "needs_api_pending": False,
                        "notes": ["the current generation could not be verified"],
                    }
                previous = admission.state_of(card.task_id)
                moment = now or utcnow()
                if previous and not force and (
                    previous.get("status") in ("done", "cancelled")
                    or (previous.get("status") in ("running", "dispatched")
                        and not lease_expired(previous, moment))
                ):
                    return reject_duplicate(previous)
                # A previous worker died with an expired lease: record the recovery
                # before the new attempt so the trail shows why we run again.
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
                # R5-FIX: the write set of the card — every resource this
                # attempt may touch (the acceptance artefact, the declared
                # 【可写路径】, the absolute needs_api artefacts).  It is built
                # before the guards, because the guards need its keys, and it
                # is the input of the isolation below.
                write_set = build_write_set(card, workdir)
                # R6-FIX (M5) — the locks of **this** dispatch.  The guard
                # instance is shared by the whole plane, so the release must
                # only give back the locks this dispatch took: the old code
                # released *every* lock of the guard in the ``finally`` of a
                # refused dispatch, and a third dispatch could slip into the
                # gap that the release opened.
                lock_owner = str(attempt_id or "")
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
                    # R5-FIX: the mutual exclusion covers **every** resource
                    # the card may write — the acceptance artefact *and* the
                    # paths it declares in 【可写路径】.  Two different reports
                    # that write the same production file (or into the same
                    # production directory) can no longer run at the same
                    # time: the second one is refused instead of overwriting
                    # the result of the first one.
                    # R6-FIX (M5) — the locks of the whole write set are taken
                    # as **one** block: a parent directory and a path inside it
                    # are the same production resource and are mutually
                    # exclusive, and a busy resource gives the locks of this
                    # dispatch back — and only those.
                    owned_resource_locks = self.resource_guard.acquire_many(
                        write_set.keys(), owner=lock_owner
                    )
                    resource_keys = list(write_set.keys())
                    guard_fields["resource_key"] = resource_keys[0] if resource_keys else None
                    guard_fields["resource_keys"] = resource_keys
                    guard_fields["write_set"] = write_set.describe()
                except GuardError as exc:
                    guard_block = str(exc)
                if guard_block:
                    claim.release()
                    # R5-FIX / R6-FIX (M5): the resource locks acquired before
                    # the refusal must be released — otherwise the refused
                    # dispatch would keep the production resource locked for
                    # ever.  Only the locks of **this** dispatch are given
                    # back: the locks of another dispatch that runs in the
                    # same process stay untouched.
                    self.resource_guard.release_paths(owned_resource_locks, owner=lock_owner)
                    # R4-FIX: a refusal that competes with a running attempt is
                    # recorded as a rejection — the winner keeps the task.
                    holder = self._live_holder(card.task_id, moment)
                    self.ledger.append(
                        "rejected" if holder else "blocked",
                        card.task_id,
                        reason=guard_block,
                        notes=[
                            "the dispatch was refused by a guard — "
                            "nothing was executed and the live files were not used"
                        ],
                        agent=agent_name,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        holder_attempt_id=(holder or {}).get("attempt_id"),
                        holder_epoch=(holder or {}).get("epoch"),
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

                # --- R5-FIX · P0-1: the write isolation --------------------
                # The body of this attempt writes **only** into the isolation
                # area (the attempt directory).  The card text it receives
                # points at the staged copies, and the working directory of the
                # body *is* the isolation area.  The final targets are touched
                # by the commit endpoint below — and only when this attempt is
                # still allowed to write.
                isolation = Isolation(attempt_dir)
                write_set = isolation.bind(write_set)
                isolation_snapshot = isolation.snapshot(write_set)
                # R14-FIX-B (§5-1) — 快照失败即停：读不到的 target 是
                # **未知状态**，不是「空文件」。旧代码把 OSError 吞掉、拿
                # 空串冒充快照，于是「刚被创建的文件」被判成窗内越权写
                # （误指控），还先被覆盖再拒收；读错的修复只落在检测
                # 阶段，快照阶段照样猜。未知状态不能当基线，也不能靠猜
                # 继续 —— 这一批在执行体跑之前就停下。
                if isolation.snapshot_errors:
                    snapshot_reason = "snapshot_unreadable"
                    unreadable = sorted(
                        {
                            str(item.get("final") or "")
                            for item in isolation.snapshot_errors
                            if item.get("final")
                        }
                    )
                    claim.release()
                    self.resource_guard.release_paths(
                        owned_resource_locks, owner=lock_owner
                    )
                    self.ledger.append(
                        "write_rejected",
                        card.task_id,
                        reason=snapshot_reason,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        targets=unreadable,
                        notes=[
                            "the snapshot of a final target could not be read — "
                            "the state is unknown, so it is never a baseline; "
                            "the attempt stopped before the body ran"
                        ],
                        actor=who,
                    )
                    self.ledger.append(
                        "refused",
                        card.task_id,
                        reason=snapshot_reason,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        verdict=None,
                        acceptance_ok=False,
                        notes=[
                            "the snapshot failed — nothing was executed, no "
                            "final target was touched and the task stays open"
                        ],
                        actor=who,
                    )
                    if attempt_id and epoch is not None:
                        self._mark_lease_lost(
                            card.task_id, epoch, "commit_refused:snapshot_unreadable"
                        )
                    self._fail_alert(
                        card,
                        agent_name,
                        "fail",
                        AcceptanceResult(ok=False, reason=snapshot_reason),
                        moment,
                        who,
                        attempt_id,
                        None,
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "dispatched": False,
                        "reason": snapshot_reason,
                        "task_id": card.task_id,
                        "missing": [],
                        "needs_api_pending": False,
                        "commit": "rejected",
                        "commit_reason": snapshot_reason,
                        "published": [],
                        "refused": True,
                        "refused_reason": snapshot_reason,
                        "direct_writes": [],
                        "attempt_id": attempt_id,
                        "epoch": epoch,
                        "attempt_dir": str(attempt_dir),
                        "snapshot_errors": isolation.snapshot_errors,
                        "notes": [
                            "the snapshot of a final target failed — the "
                            "attempt stopped before the body ran; the live "
                            "files were neither read as a baseline nor written"
                        ],
                        **guard_fields,
                    }
                # R17-FIX (R16-EVAL §6-1 第 1 条「严格读账失败在执行前停」)
                # — 读账失败 = 不知道基线 = **缺证**。缺证必须在**执行体跑
                # 之前**停：这一批既不 seed，也不切任何字节，更不能把
                # 「读不到」当成「没有历史」（R16-EVAL §4.1 实测：底层读失败
                # 被吞 → 空账 → 未证明的字节被签进成功清单并满足依赖）。
                # 停在这里的判据和快照失败一样：没跑、没写、任务仍然开着。
                # R17-FIX (§6-1 第 1 条) — **一次**严格读账：登记簿、隔离
                # 标记和「已证明的清单」都来自这一份结论。
                source_proof = self._source_proof()
                ledger_error = source_proof[2]
                if ledger_error:
                    ledger_notes = [
                        "the ledger could not be read strictly — the baseline "
                        "is unknown, so this is missing proof, not an empty "
                        "history; the attempt stopped before the body ran and "
                        "no final target was touched"
                    ]
                    self.ledger.append(
                        "write_rejected",
                        card.task_id,
                        reason=ledger_error,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        notes=ledger_notes,
                        actor=who,
                    )
                    self.ledger.append(
                        "refused",
                        card.task_id,
                        reason=ledger_error,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        verdict=None,
                        acceptance_ok=False,
                        notes=ledger_notes,
                        actor=who,
                    )
                    if attempt_id and epoch is not None:
                        self._mark_lease_lost(
                            card.task_id, epoch, f"commit_refused:{ledger_error}"
                        )
                    self._fail_alert(
                        card,
                        agent_name,
                        "fail",
                        AcceptanceResult(ok=False, reason=ledger_error),
                        moment,
                        who,
                        attempt_id,
                        None,
                    )
                    return {
                        "ok": False,
                        "blocked": True,
                        "dispatched": False,
                        "reason": ledger_error,
                        "task_id": card.task_id,
                        "missing": [],
                        "needs_api_pending": False,
                        "commit": "rejected",
                        "commit_reason": ledger_error,
                        "published": [],
                        "refused": True,
                        "refused_reason": ledger_error,
                        "direct_writes": [],
                        "attempt_id": attempt_id,
                        "epoch": epoch,
                        "attempt_dir": str(attempt_dir),
                        "notes": [
                            "the ledger could not be read strictly — the "
                            "attempt stopped before the body ran; nothing was "
                            "seeded, nothing was written"
                        ],
                        **guard_fields,
                    }
                # The body must be able to **read** the current state of the
                # production files it may touch: their content is copied into
                # the isolation area before the body starts.  The acceptance
                # artefact is never seeded — it is the *output* of the task,
                # and a seeded copy would let a stale artefact pass.
                acceptance_literal = parse_acceptance_path(card.acceptance)
                # R14-FIX-B (§5-1) — 基线是**最近已接受版本**。现物与它
                # 对不上（或者上一次尝试没能证明来源、或者快照读失败）
                # 的 final，它的字节既不能 seed，也不能签进这一代的
                # 清单：要么由这一批自己产出，要么整批冻结。
                untrusted = self._unproven_targets(
                    card.task_id,
                    write_set,
                    isolation_snapshot,
                    # R17-FIX (§6-1 第 2 条) — 同**一次**读账的两个结论：
                    # 未证明的目标和已证明的清单。
                    proof=source_proof,
                )
                # R17-FIX (§6-1 第 2 条「首次使用须显式授权或只接收自产」)
                # — 已经证明过的版本（canonical 路径 -> 摘要）：这一批
                # **没有自己产出**的字节，只有落在这份清单里才算有来源。
                proven_versions = (
                    source_proof[0].prove_map() if not source_proof[2] else {}
                )
                # Only an obligation present before seed can be discharged.
                isolation.seed_marks = {k: m["mark_seq"] for k, m in source_proof[1].items()}
                seeded_copies = isolation.seed(
                    write_set,
                    skip={
                        target.final
                        for target in write_set.targets
                        if target.literal == acceptance_literal
                    },
                    untrusted=untrusted,
                    # R15-FIX (R14-EVAL §6-1) — 只从**验证过的副本** seed：
                    # 快照里那份已经被提交端校验过的副本，而不是现物上的
                    # 第二次读取（两次读取之间现物可能已被换掉）。
                    snapshot=isolation_snapshot,
                    # R18-FIX (R17-EVAL §6-1 第 1 条) — seed 之前先看
                    # **别的**批次正在切换哪些资源：正在被切换的资源不
                    # seed（否则会把别人正在写的字节当成自己的基线）。
                    batch_isolation_dir=self._batch_isolation_dir(),
                )
                body_task_text = isolation.rewrite(task_text, write_set)
                isolation_fields: dict[str, Any] = {
                    "write_set": write_set.describe(),
                    "isolation_dir": str(isolation.attempt_dir),
                    "isolation_stage": str(isolation.stage_root),
                    "isolated": not write_set.empty,
                    "seeded_files": sorted(seeded_copies),
                    # R14-FIX-B (§5-1) — 没能证明来源的 final（不 seed）。
                    "untrusted_targets": dict(untrusted),
                }
                guard_fields.update(isolation_fields)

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
            # R7-FIX (M3): the body always runs inside the isolation area,
            # even when the write set is empty.  Otherwise a card without a
            # declared target got the production cwd back and could write
            # relative paths straight into the workspace.
            body_workdir = str(isolation.attempt_dir)
            # R13-FIX (§5-1) — the **execution window** of this attempt: the
            # only period in which a change of a final target can be the work
            # of the execution body.  A change outside the window is an
            # external conflict, never a violation.
            window_start = time.time()
            result, attempts, lease_lost = self._run_with_retries(
                card.task_id,
                agent_name,
                body_task_text,
                body_workdir,
                completed,
                isolation=isolation,
                write_set=write_set,
                attempt_id=attempt_id,
                attempt_dir=attempt_dir,
                token_map=token_map,
                epoch=epoch,
            )
            window_end = time.time()
            execution_window = (window_start, window_end)

            # --- R7-FIX (M4): acceptance and model evidence BEFORE commit --
            # The acceptance reads the staged copy of **this** attempt.  It
            # is evaluated before the commit so a failed run or a red
            # acceptance never publishes a byte to the production tree.
            acceptance_input = card.acceptance
            if not write_set.empty:
                acceptance_input = isolation.rewrite_acceptance(
                    card.acceptance, write_set
                )
            # R24-FIX — a scope=system / danger-full-access card may write
            # its artefact straight to a declared final path (the card text
            # rewrite is prevention, not the only legal address).  Collect
            # the *evidence* for such a write before the acceptance reads
            # anything: permission basis, snapshot difference, window and
            # stat credential.  Only that evidence lets the acceptance fall
            # back to the final instead of declaring the artefact missing.
            direct_candidates = self._direct_final_candidates(
                card, write_set, isolation, isolation_snapshot, execution_window
            )
            # R29-FIX (M1) — only writer-receipt-proven direct writes are
            # candidates.  CLI bodies without receipts stay unattributed (or
            # use stage / write_direct_bytes); no four-factor fallback.
            direct_candidates = {
                final: dict(
                    basis,
                    attribution_basis=isolation.attribution_basis_for(final, basis),
                )
                for final, basis in direct_candidates.items()
                if isolation.author_proven(final, basis)
            }
            acc_literal = parse_acceptance_path(card.acceptance)
            acc_final = os.path.normpath(str(acc_literal)) if acc_literal else None
            direct_final = (acc_final if direct_candidates.get(acc_final, {}).get("target_kind") == "file"
                            else None)
            acceptance = verify(
                acceptance_input,
                exit_code=result.exit_code,
                base_dir=workdir,
                attempt_dir=attempt_dir,
                direct_final_path=direct_final,
                direct_final_authorized=direct_final is not None,
                direct_final_sha256=(direct_candidates[direct_final]["live_sha256"]
                                     if direct_final is not None else None),
            )
            acceptance_ok: bool | None = None if card.acceptance is None else acceptance.ok
            verdict = self._verdict(card, result, acceptance_ok, acceptance)
            # --- step 3: model evidence is complete before the switch ---
            model_fields_done, model_notes = self._model_evidence(
                card, agent_name, acceptance
            )
            model_gate_ok = True
            if self._enforced("model_evidence") and (
                model_fields_done.get("model_evidence", {}).get("verified") is not True
            ):
                model_gate_ok = False

            # --- R8: freeze the accepted bytes before the switch ------
            # The commit reads the frozen copy, never the staged file that
            # could be changed while the commit is waiting for its lock.
            acceptance_evidence: dict[str, Any] = {
                "path": acceptance.path,
                "sha256": acceptance.sha256,
            }
            if direct_final is not None and acceptance.path == direct_final and acceptance.ok is True:
                acceptance_evidence["source"] = "direct_final"
            frozen_manifest = isolation.freeze(write_set, acceptance=acceptance_evidence)
            commit_fields: dict[str, Any] = {}
            commit_state = ""
            commit_failed_note = ""
            commit_superseded_reason = ""
            superseded = False
            superseded_reason = None
            alert_acceptance = acceptance
            terminal_appended = False

            def append_terminal() -> None:
                self.ledger.append(
                    "superseded" if superseded else "done",
                    card.task_id,
                    verdict=None if superseded else verdict,
                    raw_verdict=verdict,
                    acceptance_ok=acceptance_ok,
                    exit_code=result.exit_code,
                    duration_s=round(result.duration_s, 3),
                    timed_out=result.timed_out,
                    agent=agent_name,
                    acceptance_reason=alert_acceptance.reason,
                    acceptance_path=alert_acceptance.path,
                    acceptance_sha256=alert_acceptance.sha256,
                    acceptance_size=alert_acceptance.size_bytes,
                    acceptance_checks=alert_acceptance.checks,
                    stderr_tail=_tail(result.stderr, 500),
                    residual_pids=list(result.residual_pids),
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

            def settle_commit(values: dict[str, Any]) -> None:
                """R8 — close the receipt under the **same** task lock as the commit."""
                nonlocal acceptance_ok, verdict, alert_acceptance
                nonlocal commit_state, commit_failed_note, commit_superseded_reason
                nonlocal superseded, superseded_reason, terminal_appended
                guard_fields.update(values)
                commit_state = str(values.get("commit") or "")
                commit_failed_note = ""
                commit_superseded_reason = ""
                commit_superseded_reasons = (
                    "lease_lost",
                    "epoch_moved",
                    "not_the_owner",
                    "task_cancelled",
                    "task_done",
                    "task_stale",
                )
                if (
                    commit_state == "rejected"
                    and values.get("commit_reason") in commit_superseded_reasons
                ):
                    commit_superseded_reason = str(
                        values.get("commit_reason") or ""
                    )
                elif commit_state in ("failed", "rejected", "unproven"):
                    acceptance_ok = False
                    verdict = "fail"
                    if commit_state == "failed":
                        commit_failed_note = (
                            f"the commit failed ({values.get('commit_reason')}) — "
                            "the attempt did not write the final target"
                        )
                    elif commit_state == "unproven":
                        # R18-FIX — 字节已经切换，但闭合时**读账失败**：这一代
                        # **没有**登记（缺证即停），所以不能签绿色终态。
                        commit_failed_note = (
                            f"the commit could not be closed "
                            f"({values.get('commit_reason')}) — the published "
                            "bytes are not registered as an accepted version "
                            "and the attempt is not green"
                        )
                    else:
                        commit_failed_note = (
                            f"the write was refused ({values.get('commit_reason')}) — "
                            "nothing was published"
                        )
                refused_isolation = (
                    commit_state == "rejected"
                    and values.get("commit_reason") == "isolation_violation"
                )
                # R13-FIX (§5-1) — **every** refusal ends the attempt without
                # granting a success: the commit endpoint already wrote the
                # ``refused`` event (the attempt-termination event that
                # grants no success), so no ``done`` event may follow.
                refused_commit = bool(values.get("refused")) or refused_isolation
                if refused_commit:
                    # R12-FIX (§5-1) — the refusal says what happened: the
                    # body bypassed the isolation, so this batch never
                    # became the published version of the task.
                    commit_failed_note = (
                        f"the commit was refused ({values.get('commit_reason')}) — "
                        "the attempt ended without publishing anything; the task "
                        "stays open for an authorised attempt and no version of "
                        "this task was accepted"
                    )
                alert_acceptance = acceptance
                if commit_state in ("failed", "rejected", "unproven") and not commit_superseded_reason:
                    alert_acceptance = replace(acceptance, ok=False)
                if release_outcome is not None:
                    release_drift = self.release_guard.check_drift(release_outcome)
                    if release_drift:
                        guard_fields["release_drift"] = release_drift
                if refused_commit:
                    # R12-FIX (§5-1) — a refused commit never closes the task:
                    # no done event, no accepted version, no false pass.  The
                    # refusal itself is recorded by the commit endpoint
                    # (isolation_violation / refused / write_rejected) and the
                    # task stays open for an authorised attempt.
                    terminal_appended = True
                    return
                if commit_state == "published" and not self._guard_direct_closure(
                    card.task_id, attempt_id, epoch, values, isolation.published_manifest, who
                ):
                    guard_fields.update(values)
                    commit_state, verdict, acceptance_ok = "failed", "fail", False
                    alert_acceptance = replace(acceptance, ok=False, reason="direct_version_changed")
                    commit_failed_note = "the direct output changed before terminal closure"

                # Recheck after observation, registration and direct-output
                # validation. Neither an earlier grant nor an unreadable view
                # is proof of who owns the terminal now.
                view = self.ledger.decision_snapshot()
                granted, why, current = self._lease_authority(
                    card.task_id, attempt_id, epoch, utcnow(), action="terminal", snapshot=view
                )
                if why in _LEASE_UNCERTAIN or (
                    commit_state == "rejected" and values.get("commit_reason") in _LEASE_UNCERTAIN
                ):
                    if commit_state == "published":
                        # finish() persists the original evidence for replay.
                        raise OSError(f"terminal lease proof unavailable: {why}")
                    values.update(terminal_deferred=True, terminal_error=why)
                    return
                superseded, superseded_reason = self._superseded(card.task_id, epoch, snapshot=view)
                # Expiry detected on entry still yields the established red
                # receipt, but only for our own, otherwise live generation.
                expired_red = (
                    values.get("commit_reason") == "lease_expired" and verdict == "fail"
                    and current.get("status") in ("running", "dispatched")
                    and current.get("attempt_id") == attempt_id and current.get("epoch") == epoch
                )
                if not granted and not expired_red:
                    self._revoke_lost_lease(card.task_id, attempt_id, epoch, why, current)
                    superseded = True
                    superseded_reason = superseded_reason or f"commit_refused_{why}"
                if lease_lost or commit_superseded_reason:
                    superseded = True
                    superseded_reason = superseded_reason or "lease_lost_to_new_attempt"
                if granted and not superseded and commit_state == "published":
                    record = {"commit_id": values["commit_id"], "manifest": isolation.published_manifest,
                              "task_id": card.task_id, "attempt_id": attempt_id, "epoch": epoch,
                              "version": values["published_version"]}
                    try:
                        matches = self._matches_authority(self._read_authority(card.task_id), record)
                    except ValueError as exc:
                        raise OSError("terminal authority unreadable") from exc
                    if (not matches or not self._registered_publication(view, record)
                            or self._verify_published_bytes(isolation.published_manifest)
                            or not self._still_current(view, record)):
                        raise OSError("terminal publication no longer proven")
                if superseded and commit_state == "published":
                    # Never remove a different winner's sidecar or revoke an
                    # already recorded success for this exact publication.
                    winner = view.effective_operation(card.task_id, "done") or {}
                    if winner.get("commit_id") != values["commit_id"]:
                        self._revoke_published_version(card.task_id, values["commit_id"])
                        self.ledger.append(
                            "accepted_revoked", card.task_id, attempt_id=attempt_id,
                            epoch=epoch, commit_id=values["commit_id"], actor=who,
                            reason=superseded_reason,
                        )
                append_terminal()
                values["terminal_superseded"] = superseded
                terminal_appended = True

            # --- R5-FIX: the commit endpoint --------------------------
            # The only place that writes a final target of the write set.
            # R7-FIX (M4): the execution result, the acceptance verdict and
            # the complete staged deliverable list are passed in; the
            # endpoint publishes only a fully verified batch.
            # R8: commit and terminal receipt share one task-lock hold.
            commit_fields = self._commit_isolation(
                card,
                attempt_id,
                epoch,
                write_set,
                isolation,
                isolation_snapshot,
                utcnow(),
                actor=who,
                seeded=seeded_copies,
                execution=result,
                acceptance=acceptance,
                precheck=(
                    model_gate_ok and not isolation.freeze_errors,
                    "freeze_failed"
                    if isolation.freeze_errors
                    else (
                        "model_evidence_unverified"
                        if not model_gate_ok
                        else "ok"
                    ),
                ),
                frozen=frozen_manifest,
                finalize=settle_commit,
                # R13-FIX (§5-1) — the window in which the body ran: the
                # commit endpoint attributes a change of a final to the body
                # only inside it.
                execution_window=execution_window,
                # R14-FIX-B (§5-1) — the finals whose live bytes are
                # unproven: they are not seeded and they may not enter the
                # manifest of this generation.
                untrusted=untrusted,
                # R17-FIX (§6-1 第 2 条) — 已经证明过的版本：这一批没有
                # 自己产出的字节，只有落在这份清单里才能签进清单。
                proven=proven_versions,
                # R24-FIX — the evidence collected before the acceptance is
                # the input of the commit-side attribution.
                direct_write_candidates=direct_candidates,
                # R11-FIX (§3.4) — the evidence of the terminal event is
                # handed to the commit endpoint: a closure that is replayed
                # later may only carry a proven verdict (E).
                terminal_evidence={
                    "raw_verdict": verdict,
                    "acceptance_ok": acceptance_ok,
                    "acceptance_sha256": alert_acceptance.sha256,
                    "acceptance_reason": alert_acceptance.reason,
                    "agent": agent_name,
                    "exit_code": result.exit_code,
                    "attempt_dir": str(attempt_dir),
                },
            )
            guard_fields.update(commit_fields)
            deferred = bool(commit_fields.get("terminal_deferred"))
            if deferred:
                # A suspended decision is neither a pass nor proof of loss.
                superseded, superseded_reason = False, None
                commit_failed_note = "terminal evidence is incomplete — closure deferred"
            elif (
                commit_fields.get("commit") == "rejected"
                and commit_fields.get("commit_reason") == "task_lock_busy"
            ):
                # R8 — a busy lock never touches final and is not a lease
                # loss; it only means this attempt cannot close the task.
                commit_state = "rejected"
                superseded = True
                superseded_reason = "commit_lock_busy"
                terminal_appended = False
            elif not terminal_appended:
                # Defensive: an un-finalized commit must never publish done.
                superseded = True
                superseded_reason = "commit_lock_busy"

            # --- step 2b: fail_alert right after a red done (24h dedup) ---
            # A receipt of an attempt that lost the plane is not the result
            # of the task — it must not raise a fail alert (R4-FIX).
            if not superseded and not deferred:
                self._fail_alert(
                    card, agent_name, verdict, alert_acceptance, moment, who, attempt_id, result,
                    commit_reason=(
                        commit_fields.get("commit_reason")
                        if commit_state in ("failed", "rejected") else None
                    ),
                )
            notes = list(decision.notes)
            notes.extend(permission_notes)
            notes.extend(concurrency_notes)
            notes.extend(model_notes)
            if commit_failed_note:
                notes.append(commit_failed_note)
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
                "ok": verdict == "pass" and not superseded and not deferred,
                "blocked": False,
                "dispatched": True,
                "task_id": card.task_id,
                "verdict": None if superseded or deferred else verdict,
                "raw_verdict": verdict,
                "acceptance_ok": acceptance_ok,
                "acceptance_reason": alert_acceptance.reason,
                "acceptance_path": alert_acceptance.path,
                "acceptance_sha256": alert_acceptance.sha256,
                "acceptance_size": alert_acceptance.size_bytes,
                "needs_api_pending": decision.needs_api_pending,
                "exit_code": result.exit_code,
                "duration_s": round(result.duration_s, 3),
                "timed_out": result.timed_out,
                "residual_pids": list(result.residual_pids),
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
            # R3-FIX / R6-FIX (M5): the production resources of **this**
            # dispatch are free again — and only those.
            self.resource_guard.release_paths(owned_resource_locks, owner=lock_owner)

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
    # R5-FIX — the commit endpoint (the only writer of a final target)
    # ------------------------------------------------------------------
    def _commit_admission(
        self,
        task_id: str | None,
        attempt_id: str | None,
        epoch: int | None,
        moment: datetime,
    ) -> tuple[bool, str]:
        """May this attempt still write?

        The check happens **inside the task lock** — the same lock the
        renewal, the takeover and the reclaim use — so it can never race
        with the change of the state it reads.

        Returns:
            ``(True, reason)`` when the attempt may publish its writes,
            ``(False, reason)`` when it may not.
        """
        if not task_id:
            # a card without a task number has no lease and no epoch:
            # nothing can supersede it
            return True, "no_task_id"
        with self._lease_lock(task_id) as locked:
            if not locked:
                return False, "task_lock_busy"
            return self._commit_admission_locked(task_id, attempt_id, epoch, moment)

    def _commit_admission_locked(
        self,
        task_id: str | None,
        attempt_id: str | None,
        epoch: int | None,
        moment: datetime,
    ) -> tuple[bool, str]:
        """The admission check of the commit endpoint — **under the lock**.

        The caller holds the task lock; the check is the same conditional
        update the renewal uses (R6-FIX · M2), so the commit endpoint and
        the renewal can never disagree about who owns the task.
        """
        granted, reason, _state = self._lease_authority(
            task_id,
            attempt_id,
            epoch,
            moment,
            action="commit",
            require_live_lease=True,
        )
        if granted and task_id:
            # An unresolved publication is a fence, not proof that the
            # generation lost. Only a strictly newer proven owner may pass
            # this check; the publish endpoint also protects the evidence.
            if self._publication_fenced(task_id, attempt_id, epoch):
                return False, "closure_pending"
            # Both decisions use the full predicate, *each* from a fresh
            # view. 'Not expired' alone would admit an unparseable renewal.
            granted, reason, _state = self._lease_authority(
                task_id, attempt_id, epoch, moment, action="commit_recheck"
            )
        if not granted and not self._revoke_lost_lease(
            task_id, attempt_id, epoch, reason, _state
        ):
            return False, "revocation_persist_failed"
        return granted, reason

    def _publication_fenced(self, task_id: str, attempt_id: str, epoch: int) -> bool:
        """Pending or committed evidence prevents publishing the same generation twice."""
        journal = self._commit_journal_path(task_id)
        for path in (self._pending_closure_path(task_id), journal):
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                continue
            except OSError:
                return True
            try:
                record = json.loads(raw)
                if path == journal:
                    # Prepared is the active batch's own switch-time guard.
                    if record.get("phase") == "prepared":
                        continue
                    if (record.get("phase") != "committed" or record.get("version") != 2
                            or record.get("usable") is False):
                        return True
                    data = record
                    meta, manifest = data["meta"], data["manifest"]
                    version = self._manifest_version(manifest)
                    commit = self._commit_id(task_id, meta["attempt_id"], meta["epoch"], version)
                    record = {**meta, "manifest": manifest, "version": version, "commit_id": commit}
                    if not self._journal_matches(data, record):
                        return True
                if (not self._pending_valid(task_id, record) or epoch <= record["epoch"]
                        or attempt_id == record["attempt_id"]):
                    return True
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                return True
        return False

    def _revoke_lost_lease(
        self, task_id: str | None, attempt_id: str | None, epoch: int | None, reason: str, state: dict
    ) -> bool:
        # Never poison a live or future epoch by requesting the wrong owner
        # or a generation that has not even been issued yet.
        if reason in _LEASE_UNCERTAIN or epoch is None:
            return True
        current = state.get("epoch")
        if current is not None and (
            current < epoch or (current == epoch and state.get("attempt_id") != attempt_id)
        ):
            return True
        return self._mark_lease_lost(task_id, epoch, reason)

    def _commit_journal_path(self, task_id: str) -> Path:
        """R8 — the durable write journal of a task's commit."""
        key = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:24]
        return Path(self.config.home) / "commits" / f"{key}.json"

    def _pending_closure_path(self, task_id: str) -> Path:
        key = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:24]
        return Path(self.config.home) / "pending-closures" / f"{key}.json"

    def _batch_isolation_dir(self) -> Path:
        """R18-FIX — the **shared** directory of the batch isolation marks.

        The commit journal of a task lives under ``home/commits`` and is
        therefore invisible to the other tasks; the isolation of a batch
        has to be visible to *all* of them, so the marks live in their
        own shared directory under the foreman home.
        """
        return Path(self.config.home) / "batch-isolation"

    def _write_pending_closure(
        self,
        task_id: str,
        attempt_id: str | None,
        epoch: int | None,
        commit_id: str,
        version: dict[str, Any],
        manifest: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> bool:
        """R10-FIX (§3.2-4) — persist a replayable closure record.

        Written before/during the terminal append so a crash or an
        ``OSError`` between the sidecar and ``done`` leaves enough durable
        evidence to close the task on the next commit under the lock.

        R11-FIX (§3.4) — the record carries the **evidence** of the
        terminal event (the verdict and the acceptance).  A replay may
        only close a task whose evidence is complete: a record without it
        is deferred, never turned into a ``pass`` (E).
        """
        path = self._pending_closure_path(task_id)
        payload = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "epoch": epoch,
            "commit_id": commit_id,
            "version": version,
            "manifest": manifest or {},
            "evidence": dict(evidence or {}),
            "ts": iso(utcnow()),
        }
        try:
            self._write_json_durable(path, payload)
            return True
        except OSError:
            return False

    @staticmethod
    def _write_json_durable(path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        try:
            with open(tmp, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _consume_closure(path: Path, raw: str) -> None:
        """Caller holds the task lock. Never consume a successor's record."""
        if path.read_text(encoding="utf-8") != raw:
            raise OSError("closure_changed")
        fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            path.unlink()
            try:
                os.fsync(fd)
            except OSError:
                # The removal's durability is unknown. Leave a replayable
                # copy even when the directory cannot currently be synced.
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(fd)
                raise
        finally:
            os.close(fd)

    def _revoke_published_version(self, task_id: str, commit_id: str | None) -> bool:
        """Remove a sidecar that matches a commit we had to roll back.

        R10-FIX (§3.2-2) — never leave a false authority behind.  A
        sidecar belonging to a *different* commit (a newer winner) is
        never touched.

        R11-FIX (§3.4) — the unlink is **conditional**: the sidecar is
        only removed while it is still the exact receipt this commit
        wrote.  A read-then-delete was not a conditional delete: a
        successor that wrote its own receipt in between lost its
        authority (D).  A failed unlink is reported, never silent.
        """
        if not task_id or not commit_id:
            return False
        path = self._authority_path(task_id)
        try:
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(payload, dict) or payload.get("commit_id") != commit_id:
            return False
        # the receipt must still be the one we read — a successor's
        # receipt is never removed by us.
        try:
            current = path.read_bytes()
        except OSError:
            return False
        if current != raw:
            return False
        try:
            path.unlink(missing_ok=True)
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return True
        except OSError:
            return False

    def _defer_closure(
        self,
        task_id: str,
        reason: str,
        actor: str | None = None,
        record: dict | None = None,
    ) -> None:
        """R11-FIX (§3.4) — a closure that cannot be proven is deferred.

        The pending-closure record is **kept**: it is the only evidence of
        the published version.  It is never dropped, and no terminal
        ``done`` is fabricated from an incomplete evidence (E).
        """
        detail = record if isinstance(record, dict) else {}
        try:
            self.ledger.append(
                "closure_deferred",
                task_id,
                reason=reason,
                attempt_id=detail.get("attempt_id"),
                epoch=detail.get("epoch"),
                commit_id=detail.get("commit_id"),
                retryable=True,
                notes=[
                    "the terminal closure was deferred — the pending-closure "
                    "record is kept as evidence and no terminal event was "
                    "written"
                ],
                actor=actor,
            )
        except Exception:
            pass

    def _validate_published_manifest(self, manifest: dict[str, Any]) -> list[str]:
        """R18-FIX — ONE validation set for every closure path.

        R17-EVAL §6-1 第 1 条「常规/日志/挂起三条路径共用一套校验集」：
        正常路径、提交日志恢复路径、挂起回执恢复路径以前各问各的：
        正常路径（``_observe_targets``）核对**完整受管集合**（多一个
        文件也算不符），恢复路径（``_verify_published_bytes``）只核对
        **清单里列出的那几个文件** —— 于是恢复路径上「清单之外的额
        外文件」被忽略（§3.3 的第一条误放行链）。

        这一份校验集包含：**存在性**、**类型**（文件还是目录）、**完整
        受管集合**（一个不多一个不少）、**摘要**、以及目录的排除项
        （嵌套的显式目标本来就不在受管范围里）。三条路径都用它。
        """
        problems = Isolation.direct_mismatches(manifest or {})
        for final, entry in (manifest or {}).items():
            if not isinstance(entry, dict):
                problems.append(str(final))
                continue
            kind = entry.get("kind")
            path = Path(str(final))
            if kind == "dir":
                if not path.is_dir():
                    problems.append(str(final))
                    continue
                excluded = {str(item) for item in (entry.get("excluded") or [])}
                current = Isolation._tree_manifest(
                    path, final_root=str(final), excluded=excluded
                )
                expected_files = {
                    str(rel): str(digest)
                    for rel, digest in (entry.get("files") or {}).items()
                }
                if current == expected_files:
                    continue
                for rel, digest in expected_files.items():
                    if current.get(rel) != digest:
                        problems.append(str(path / rel))
                for rel in current:
                    if rel not in expected_files:
                        problems.append(str(path / rel))
                continue
            if entry.get("exists"):
                if not path.is_file():
                    problems.append(str(final))
                    continue
                try:
                    current = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    current = None
                if current != entry.get("sha256"):
                    problems.append(str(final))
            elif path.exists() or path.is_symlink():
                problems.append(str(final))
        return problems

    def _verify_published_bytes(self, manifest: dict[str, Any]) -> list[str]:
        """R11-FIX (§3.4) — do the live bytes still match the manifest?

        A closure may only be written while the production tree still
        carries the bytes the manifest vouched for.  A target that was
        replaced in the meantime is reported, not closed.

        R18-FIX — the check is now the **shared** validation set
        (``_validate_published_manifest``): the complete managed set,
        not only the files the manifest happens to list.
        """
        return self._validate_published_manifest(manifest)

    @staticmethod
    def _valid_evidence(evidence: Any) -> bool:
        if not isinstance(evidence, dict) or "acceptance_ok" not in evidence:
            return False
        verdict, accepted = evidence.get("raw_verdict"), evidence["acceptance_ok"]
        return (verdict in ("pass", "fail") and (accepted is None or type(accepted) is bool)
                and not (verdict == "pass" and (accepted is False or evidence.get("exit_code", 0) != 0)))

    def _pending_valid(self, task_id: str, record: Any) -> bool:
        """Check the immutable binding without treating a live read as evidence."""
        if not isinstance(record, dict) or record.get("task_id") != task_id:
            return False
        attempt, epoch = record.get("attempt_id"), record.get("epoch")
        manifest, evidence = record.get("manifest"), record.get("evidence")
        if (not isinstance(attempt, str) or not attempt or type(epoch) is not int or epoch < 1
                or not isinstance(manifest, dict) or not self._valid_evidence(evidence)):
            return False
        digest = Isolation.closure_digest(evidence)
        for final, item in manifest.items():
            if not isinstance(final, str) or not Path(final).is_absolute() or not isinstance(item, dict):
                return False
            if item.get("kind") not in ("file", "dir") or type(item.get("exists")) is not bool:
                return False
            if item["kind"] == "dir":
                files = item.get("files")
                if (not isinstance(files, dict) or not item["exists"]
                        or not isinstance(item.get("excluded", []), list)
                        or any(x not in manifest or x == final for x in item.get("excluded", []))
                        or any(not rel or Path(rel).is_absolute() or ".." in Path(rel).parts
                               for rel in files)):
                    return False
            else:
                files = {"": item.get("sha256")} if item["exists"] else {}
                if not item["exists"] and item.get("sha256") is not None:
                    return False
            if any(not isinstance(v, str) or len(v) != 64 for v in files.values()):
                return False
            closure = item.get("closure")
            if closure is None:
                # Pre-binding manifests may still corroborate an already
                # proven terminal, never confer fresh registration rights.
                if "closure_sha256" in record.get("version", {}):
                    return False
            else:
                if not isinstance(closure, dict) or closure.get("evidence_sha256") != digest:
                    return False
                marks = closure.get("rewrite_marks")
                if not isinstance(marks, dict) or any(
                    (rel and rel not in files) or type(seq) is not int or seq < 1
                    for rel, seq in marks.items()
                ):
                    return False
        version = self._manifest_version(manifest)
        return (version == record.get("version") and record.get("commit_id") ==
                self._commit_id(task_id, attempt, epoch, version))

    @staticmethod
    def _journal_matches(data: dict, record: dict) -> bool:
        meta, ops = data.get("meta"), data.get("ops")
        if (data.get("version") != 2 or data.get("phase") != "committed"
                or data.get("usable", True) is not True or not isinstance(meta, dict)
                or not isinstance(ops, list) or data.get("manifest") != record["manifest"]
                or any(meta.get(k) != record[k] for k in ("task_id", "attempt_id", "epoch", "evidence"))):
            return False
        plan = {}
        for op in ops:
            if not isinstance(op, dict) or not isinstance(op.get("dst"), str) or op["dst"] in plan:
                return False
            plan[op["dst"]] = op.get("new_sha256")
        digest = Isolation.closure_digest(plan)
        return all(item.get("closure", {}).get("plan_sha256") == digest
                   for item in record["manifest"].values())

    @staticmethod
    def _registration_finals(manifest: dict) -> dict:
        """Canonical projection for both the generation writer and its verifier."""
        finals = {}
        for final, entry in manifest.items():
            exists = bool(entry.get("exists", True))
            if entry["kind"] == "dir":
                items = {rel: {"sha256": sha, "exists": True}
                         for rel, sha in sorted(entry["files"].items())}
            else:
                items = {"": {"sha256": entry.get("sha256"), "exists": exists}}
            finals[normalise_resource(final)] = {
                "kind": entry["kind"], "exists": exists, "items": items,
                "rewrite_marks": entry.get("closure", {}).get("rewrite_marks", {}),
            }
        return finals

    def _registration_matches(self, view: DecisionSnapshot, record: dict, *, allow_absent=False) -> bool:
        """A lone detail or a different generation bearing our id is not this batch."""
        finals = self._registration_finals(record["manifest"])
        found = False
        for row in view.events:
            if (row.get("commit_id") != record["commit_id"]
                    or row.get("event") not in ("accepted_version", "accepted_generation")):
                continue
            if (row["event"] != "accepted_version"
                    or any(row.get(k) != record[k] for k in ("task_id", "attempt_id", "epoch"))):
                return False
            if not found:
                if row.get("generation") != {"finals": finals}:
                    return False
                found = True
            elif "generation" in row:
                return False
            # Interrupted detail emission is fine; contradicting the first
            # atomic generation or extending it with a foreign root is not.
            spec = finals.get(row.get("final"))
            if spec is None:
                return False
            rel = row.get("rel")
            if spec["kind"] == "dir" and not spec["items"]:
                if (row.get("kind"), rel, row.get("sha256"), row.get("exists")) != ("dir", "", None, True):
                    return False
            elif (row.get("kind") != ("dir_item" if rel else "file") or spec["items"].get(rel) !=
                  {"sha256": row.get("sha256"), "exists": row.get("exists")}):
                return False
        return found or allow_absent or not finals

    def _registered_publication(self, view: DecisionSnapshot, record: dict) -> bool:
        registry, marks, error = self._source_proof(view)
        commit = record["commit_id"]
        if error or commit in registry.revoked or not self._registration_matches(view, record):
            return False
        for final in record["manifest"]:
            root = normalise_resource(final)
            if registry.commit_id(root) != commit or any(
                    k == root or is_under(k, root) or is_under(root, k) for k in marks):
                return False
        return True

    def _read_authority(self, task_id: str) -> dict | None:
        try:
            raw = self._authority_path(task_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("authority_unreadable_at_recovery")
        return data

    @staticmethod
    def _matches_authority(authority: dict | None, record: dict) -> bool:
        return authority is not None and all(
            key in authority and authority[key] == record[key]
            for key in ("task_id", "attempt_id", "epoch", "version", "commit_id")
        ) and type(authority["epoch"]) is int

    @staticmethod
    def _terminal_matches(view: DecisionSnapshot, record: dict) -> bool:
        task = record["task_id"]
        state = view.state_of(task) or {}
        done = view.effective_operation(task, "done")
        evidence = record["evidence"]
        if (not done or view.has_unproven_operation(task) or state.get("status") != "done"
                or any(state.get(k) != record[k] for k in ("attempt_id", "epoch"))
                or any(done.get(k) != record[k] for k in ("attempt_id", "epoch", "commit_id"))
                or done.get("verdict") != evidence["raw_verdict"]
                or done.get("raw_verdict", done.get("verdict")) != evidence["raw_verdict"]
                or "acceptance_ok" not in done or done["acceptance_ok"] is not evidence["acceptance_ok"]
                or done.get("superseded") or not done.get("op_id")
                or done.get("closure_evidence", evidence) != evidence
                or done.get("closure_manifest", record["manifest"]) != record["manifest"]
                or done.get("published_version", record["version"]) != record["version"]):
            return False
        return view.write_is_proven(task, "done", record["attempt_id"], record["epoch"],
                                    commit_id=record["commit_id"], op_id=done["op_id"])

    def _newer_winner(self, view: DecisionSnapshot, authority: dict, old: dict) -> bool:
        """A different receipt is not enough: prove the actual later winner."""
        task = old["task_id"]
        done = view.effective_operation(task, "done") or {}
        if (type(authority.get("epoch")) is not int or authority["epoch"] <= old["epoch"]
                or done.get("verdict") != "pass" or not view.is_dependency_satisfied(task)):
            return False
        winner = {**authority, "manifest": done.get("closure_manifest"),
                  "evidence": done.get("closure_evidence")}
        if not self._pending_valid(task, winner) or not self._terminal_matches(view, winner):
            return False
        return (not self._verify_published_bytes(winner["manifest"])
                and self._registered_publication(view, winner))

    def _replay_pending_closures(self, task_id: str, actor: str | None = None) -> bool:
        with self._lease_lock(task_id) as locked:
            return bool(locked and self._recover_closures_locked(task_id, actor))

    def _close_recovered_journal(self, entry: dict, actor: str | None = None) -> bool:
        meta = entry.get("meta")
        if not isinstance(meta, dict) or not meta.get("task_id") or not entry.get("journal"):
            return False
        task = meta["task_id"]
        with self._lease_lock(task) as locked:
            return bool(locked and self._recover_closures_locked(task, actor, entry))

    def _recover_closures_locked(self, task_id: str, actor: str | None,
                                 entry: dict | None = None) -> bool:
        """Resolve both durable inputs before another attempt can replace either."""
        if not task_id:
            return True
        pending = self._pending_closure_path(task_id)
        journal = Path(entry["journal"]) if entry else self._commit_journal_path(task_id)
        record = None
        cleanup = []
        try:
            try:
                raw = pending.read_text(encoding="utf-8")
            except FileNotFoundError:
                pass
            else:
                record = json.loads(raw)
                if not isinstance(record, dict) or record.get("task_id") != task_id:
                    raise ValueError("pending_closure_foreign")
                cleanup.append((pending, raw))
            try:
                raw = journal.read_text(encoding="utf-8")
            except FileNotFoundError:
                if entry:
                    raise ValueError("journal_missing")
            else:
                data = json.loads(raw)
                if not isinstance(data, dict) or (entry and data.get("phase") != "committed"):
                    raise ValueError("journal_invalid")
                if data.get("phase") == "committed":
                    meta, manifest = data["meta"], data["manifest"]
                    if (data.get("version") != 2 or data.get("usable") is False
                            or meta["task_id"] != task_id or not isinstance(manifest, dict)
                            or (entry and any(entry.get(k) != data.get(k) for k in ("meta", "manifest", "ops")))):
                        raise ValueError("journal_mismatch")
                    version = self._manifest_version(manifest)
                    candidate = {k: meta[k] for k in ("task_id", "attempt_id", "epoch")}
                    candidate.update(manifest=manifest, evidence=meta.get("evidence"), version=version,
                                     commit_id=self._commit_id(task_id, meta["attempt_id"], meta["epoch"], version))
                    if record is None:
                        record = candidate
                    elif any(record.get(k) != v for k, v in candidate.items()
                             if k != "evidence" or v is not None):
                        raise ValueError("journal_pending_conflict")
                    if not self._journal_matches(data, record):
                        raise ValueError("journal_mismatch")
                    cleanup.insert(0, (journal, raw))
                elif record is not None or data.get("phase") != "prepared":
                    raise ValueError("journal_pending_conflict")
            if record is None:
                return True  # prepared batches have a separate conditional rollback
            if not self._valid_evidence(record.get("evidence")):
                raise ValueError("pending_closure_without_evidence")
            try:
                authority = self._read_authority(task_id)
            except (OSError, ValueError):
                raise ValueError("authority_unreadable_at_recovery") from None
            if not self._pending_valid(task_id, record):
                if self._verify_published_bytes(record.get("manifest") or {}):
                    raise ValueError("published_version_changed")
                raise ValueError("pending_closure_commit_mismatch")
            self._complete_closure(record, authority, actor)
            # Prove completion first. A failed unlink or directory sync is
            # retryable, not a reason to pretend the obligation disappeared.
            for path, text in cleanup:
                self._consume_closure(path, text)
            return True
        except (OSError, LedgerUnreadable, ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            reason = str(exc) if type(exc) is ValueError else "pending_closure_unreadable"
            self._defer_closure(task_id, reason, actor, record)
            return False

    def _still_current(self, view: DecisionSnapshot, record: dict) -> bool:
        """Hashing live files can take time. Recheck immediately before done."""
        return (self.ledger._view_version() == view.version and self._lease_authority(
            record["task_id"], record["attempt_id"], record["epoch"], utcnow(),
            action="terminal", snapshot=view,
        )[0])

    def _complete_closure(self, record: dict, authority: dict | None, actor: str | None) -> None:
        task, attempt, epoch = (record[k] for k in ("task_id", "attempt_id", "epoch"))
        version, commit = record["version"], record["commit_id"]
        manifest, evidence = record["manifest"], record["evidence"]
        initial = self.ledger.decision_snapshot()
        if initial.unreadable or initial.has_unproven_operation(task):
            raise ValueError("terminal_write_unverified")
        if authority is not None and not self._matches_authority(authority, record):
            if self._newer_winner(initial, authority, record):
                check = self.ledger.decision_snapshot()
                if (check.version == initial.version and self._newer_winner(check, authority, record)
                        and self._read_authority(task) == authority):
                    return
            raise ValueError("authority_changed")
        if self._verify_published_bytes(manifest):
            raise ValueError("published_version_changed")
        # Source proof and last lease recheck must see exactly the same
        # version as winner selection. No side effects on any failed read.
        sources = self.ledger.decision_snapshot()
        proof = self._source_proof(sources)
        view = self.ledger.decision_snapshot()
        if (proof[2] or view.unreadable or view.has_unproven_operation(task)
                or not (initial.version == sources.version == view.version)):
            raise ValueError("ledger_unreadable_at_closure")
        if commit in proof[0].revoked:
            raise ValueError("accepted_version_revoked")
        already = self._terminal_matches(view, record)
        if not self._registration_matches(view, record, allow_absent=True):
            raise ValueError("registration_mismatch")
        if "closure_sha256" not in version and (manifest or not already):
            raise ValueError("unbound_publication_evidence")
        if not already:
            if any(e.get("task_id") == task and e.get("epoch") == epoch
                   and e.get("event") in ("done", "superseded", "refused", "cancelled")
                   for e in view.events):
                raise ValueError("terminal_write_unverified")
            granted, reason, _ = self._lease_authority(task, attempt, epoch, utcnow(),
                                                        action="recovery", snapshot=view)
            if not granted:
                raise ValueError(reason)
        if authority is None:
            raise ValueError("authority_missing")
        if self._read_authority(task) != authority or self._verify_published_bytes(manifest):
            raise ValueError("publication_changed")
        if evidence["raw_verdict"] == "pass" and not self._close_accepted_version(
                task, attempt, epoch, version, manifest, commit_id=commit, actor=actor, proof=proof):
            raise ValueError("ledger_unreadable_at_closure")
        if not already:
            fresh = self.ledger.decision_snapshot()
            granted, reason, _ = self._lease_authority(task, attempt, epoch, utcnow(),
                                                        action="recovery", snapshot=fresh)
            if not granted:
                raise ValueError(reason)
            if (self._read_authority(task) != authority or self._verify_published_bytes(manifest)
                    or (evidence["raw_verdict"] == "pass" and not self._registered_publication(fresh, record))
                    or not self._still_current(fresh, record)):
                raise ValueError("publication_changed")
            self.ledger.append(
                "done", task, attempt_id=attempt, epoch=epoch, actor=actor,
                verdict=evidence["raw_verdict"], raw_verdict=evidence["raw_verdict"],
                acceptance_ok=evidence["acceptance_ok"], superseded=False,
                commit="published", commit_reason="ok", commit_id=commit,
                published_version=version, observations=manifest,
                closure_manifest=manifest, closure_evidence=evidence,
                notes=["terminal closure recovered from the original publication evidence"],
            )
        final = self.ledger.decision_snapshot()
        if (not self._terminal_matches(final, record)
                or (evidence["raw_verdict"] == "pass" and not self._registered_publication(final, record))
                or self._read_authority(task) != authority or self._verify_published_bytes(manifest)):
            raise ValueError("terminal_write_unverified")

    def _commit_isolation(
        self,
        card: TaskCard,
        attempt_id: str | None,
        epoch: int | None,
        write_set: WriteSet,
        isolation: Isolation,
        snapshot: dict[str, dict],
        moment: datetime,
        actor: str | None = None,
        seeded: dict[str, str] | None = None,
        execution: RunResult | None = None,
        acceptance: Any | None = None,
        precheck: tuple[bool, str] | None = None,
        frozen: dict[str, dict] | None = None,
        finalize: Callable[[dict[str, Any]], None] | None = None,
        terminal_evidence: dict[str, Any] | None = None,
        execution_window: tuple[float, float] | None = None,
        untrusted: dict[str, str] | None = None,
        proven: dict[str, str] | None = None,
        direct_write_candidates: dict[str, dict] | None = None,
    ) -> dict[str, Any]:
        """Publish the accepted bytes — or refuse and roll back.

        R8 — the commit, the terminal receipt and the journal recovery all
        happen under the task lock.  A busy lock is *not* a lease loss and
        never touches a final target; it returns immediately.  The bytes
        are read from the published frozen copy, never from the mutable
        staged area.

        R13-FIX (§5-1) — a detected change of a final target is **not**
        automatically a violation of the isolation.  Every change is
        classified **before** the switch: a confirmed violation (written
        inside the execution window of this attempt) is refused after the
        control copy won; an external conflict, a read error or an
        unknown state stops the commit **without** touching the final —
        the bytes of another writer are never overwritten and never
        blamed on the execution body.
        """
        fields: dict[str, Any] = {
            "commit": "skipped",
            "commit_reason": "no_write_set",
            "published": [],
            "direct_writes": [],
            "rolled_back": [],
            "rejected": [],
        }

        journal_to_clear: Path | None = None
        journal_committed = False
        journal_text = None
        publication = None

        def defer_publication(values: dict, error: Exception) -> dict:
            saved = self._write_pending_closure(
                card.task_id, attempt_id, epoch, str(values["commit_id"]),
                dict(values["published_version"]), dict(isolation.published_manifest or {}),
                evidence=dict(terminal_evidence or {}),
            )
            values.update(terminal_deferred=True, terminal_error=str(error),
                          pending_saved=saved, commit_reason="terminal_deferred")
            return values

        def finish(values: dict[str, Any]) -> dict[str, Any]:
            if finalize is not None:
                try:
                    finalize(values)
                except (OSError, LedgerUnreadable) as exc:
                    # R10-FIX (§3.2-4) — the published bytes / sidecar are
                    # durable but the terminal receipt was lost.  Persist a
                    # replayable closure and never leave a false authority
                    # or discard the committed journal.
                    if (
                        values.get("commit") == "published"
                        and values.get("commit_id")
                        and values.get("published_version")
                    ):
                        return defer_publication(values, exc)
                    raise
            if journal_to_clear is not None and journal_committed and finalize is not None:
                try:
                    if values.get("terminal_superseded"):
                        # Known loss after registration is terminal for this
                        # writer only. Do not mistake a competitor's done for
                        # our own, or drop evidence on an unverified audit.
                        view = self.ledger.decision_snapshot()
                        if (view.has_unproven_operation(card.task_id)
                                or not view.write_is_proven(card.task_id, "superseded", attempt_id,
                                                            epoch, values.get("commit_id"))):
                            return values
                    elif values.get("commit") == "published":
                        # An append that returned without proving this exact
                        # decision is no reason to consume crash evidence.
                        view = self.ledger.decision_snapshot()
                        if (not self._terminal_matches(view, publication)
                                or not self._registered_publication(view, publication)
                                or not self._matches_authority(self._read_authority(card.task_id), publication)
                                or self._verify_published_bytes(publication["manifest"])):
                            raise OSError("terminal_write_unverified")
                    elif values.get("terminal_deferred"):
                        return values
                    else:
                        view = self.ledger.decision_snapshot()
                        if (view.has_unproven_operation(card.task_id)
                                or not view.write_is_proven(card.task_id, "done", attempt_id, epoch,
                                                            values.get("commit_id"))):
                            return values
                    self._consume_closure(journal_to_clear, journal_text)
                except (OSError, ValueError, LedgerUnreadable) as exc:
                    if values.get("commit") == "published":
                        return defer_publication(values, exc)
                    values["cleanup_error"] = str(exc)
            return values

        with self._lease_lock(card.task_id) as locked:
            effective_moment = utcnow()
            if not locked:
                # R8 — fail closed without touching final, without a
                # rollback and without marking the lease lost: the lock
                # might be held by a slow but healthy operation.
                fields.update(
                    {
                        "commit": "rejected",
                        "commit_reason": "task_lock_busy",
                        "commit_barrier": False,
                        "commit_deferred": True,
                    }
                )
                # R9-FIX (§3.2) — a busy lock must leave non-closing
                # evidence and be retry-able, without writing done or a
                # terminal rejection event from outside the lock.
                try:
                    self.ledger.append(
                        "commit_deferred",
                        card.task_id,
                        reason="task_lock_busy",
                        retryable=True,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        notes=[
                            "the task lock is busy — no final target was touched; "
                            "settlement will be retried"
                        ],
                        actor=actor,
                    )
                except Exception:
                    pass
                return fields
            # R10-FIX (§3.2-4) — close any previously published version
            # whose terminal receipt was lost, under the same task lock.
            if not self._recover_closures_locked(card.task_id, actor):
                fields.update(commit="rejected", commit_reason="closure_pending",
                              terminal_deferred=True, commit_barrier=False)
                return fields
            authorised, reason = self._commit_admission_locked(
                card.task_id, attempt_id, epoch, effective_moment
            )
            changes = isolation.detect_changes(write_set, snapshot)
            fields["direct_writes"] = changes
            fields["commit_barrier"] = True
            auth_files, auth_dirs = self._published_authority(card.task_id)
            authoritative: dict[str, object] = dict(auth_files)
            authoritative.update(auth_dirs)

            # R13-FIX (§5-1) — a change of a final target is classified
            # **before** the switch.  Only a change that was written inside
            # the execution window of this attempt can be the work of the
            # execution body; an external conflict, a read error and an
            # unknown state are conflicts — they stop the commit without
            # touching the final and are never blamed on the body.
            # R14-FIX-B (§5-1) — 分类先于切换，而且**指认作者需要正证**：
            # 只有当 final 上的字节就是这一代执行体在 stage 里产出的
            # 字节时，作者才可以被指认。mtime 只是线索：窗内不说明
            # 「是谁写的」，没有正证就不指认执行体、也不覆盖 final。
            body_digests = self._body_digests(write_set, seeded)
            # R24-FIX/R25-FIX — direct writes require a green acceptance.
            # A file must be the accepted artefact itself; a declared directory
            # instead carries per-item evidence revalidated immediately below.
            direct_writes: dict[str, dict] = {}
            if (direct_write_candidates and acceptance is not None and acceptance.ok is True
                    and getattr(acceptance, "path", None) and getattr(acceptance, "sha256", None)):
                for final, basis in (direct_write_candidates or {}).items():
                    if basis.get("target_kind") == "dir":
                        # A directory has no single acceptance digest.  Its
                        # per-item live digests, snapshot delta and stat
                        # credentials are revalidated under the task lock.
                        direct_writes[final] = dict(basis, acceptance_ok=True)
                    elif str(acceptance.path) == final:
                        direct_writes[final] = dict(
                            basis, acceptance_sha256=acceptance.sha256,
                            acceptance_ok=True,
                        )
            classification = isolation.classify_changes(
                changes,
                window=execution_window,
                authoritative=authoritative,
                snapshot=snapshot,
                body_digests=body_digests,
                direct_writes=direct_writes,
            )
            fields["change_classification"] = classification
            fields["direct_write_candidates"] = sorted(direct_writes)
            authorised_direct = [
                item
                for item in classification
                if item.get("class") == "authorized_direct_write"
            ]
            grants = {item["final"]: item["evidence"]["direct_write_basis"]
                      for item in authorised_direct}
            direct_manifest = isolation.freeze_direct(write_set, snapshot, grants)
            fields["direct_write_authorizations"] = []
            violations = [
                item
                for item in classification
                if item.get("class") == "confirmed_violation"
            ]
            conflicts = [
                item
                for item in classification
                if item.get("class")
                in ("external_conflict", "read_error", "unknown", "unattributed")
            ]
            # R14-FIX-B (§5-1) — 快照失败即停：读不到的 final 的状态是
            # **未知**的，未知不能当基线、不能 seed、也不能被覆盖 ——
            # 这一批停在这里，不切任何字节。
            conflicts[:0] = [
                {
                    "final": item.get("final"),
                    "kind": "unreadable",
                    "class": "read_error",
                    "reason": "snapshot_unreadable",
                    "evidence": {
                        "final": item.get("final"),
                        "detail": item.get("detail"),
                    },
                }
                for item in isolation.snapshot_errors
            ]

            gate_ok, gate_reason = precheck or (True, "ok")
            if execution is not None:
                if execution.timed_out:
                    gate_ok, gate_reason = False, "execution_timed_out"
                elif execution.residual_pids:
                    # R8 — surviving processes are the more specific
                    # evidence; they also prevent any retry.
                    gate_ok, gate_reason = False, "process_tree_residual"
                elif execution.exit_code != 0 and not self._exit_code_accepted(
                    acceptance
                ):
                    gate_ok, gate_reason = False, "execution_failed"
            if acceptance is not None and acceptance.ok is not True:
                gate_ok, gate_reason = False, acceptance.reason or "acceptance_failed"
            stage_errors = (
                isolation.precheck(write_set, seeded) if authorised else []
            )
            if stage_errors:
                gate_ok, gate_reason = False, "staged_incomplete"
            if isolation.seed_errors:
                gate_ok, gate_reason = False, "seed_failed"
            accepted_errors = isolation.verify_frozen(write_set, frozen)
            # A vanished new file or a reversion to the snapshot is absent
            # from detect_changes. It must not disappear from the obligation.
            if direct_manifest.keys() != direct_writes.keys():
                accepted_errors.append({"error": "direct_grant_incomplete"})
            if accepted_errors:
                gate_ok, gate_reason = False, "accepted_bytes_changed"

            if not authorised:
                # R9-FIX (§3.3) — a revoked generation is not the owner:
                # it may not restore or roll back any final target (that
                # would itself be an unauthorised write over the winner's
                # bytes).  Only quarantine evidence.
                evidence = isolation.quarantine(changes)
                fields.update(
                    {
                        "commit": "rejected",
                        "commit_reason": reason,
                        "rolled_back": [],
                        "rejected": evidence,
                    }
                )
                self.ledger.append(
                    "write_rejected",
                    card.task_id,
                    reason=reason,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    targets=[item.get("final") for item in changes],
                    rolled_back=[],
                    notes=[
                        "the attempt is not allowed to write — its staged files "
                        "were not published and no final target was restored"
                    ],
                    actor=actor,
                )
                return finish(fields)

            if conflicts:
                # R13-FIX (§5-1) — the change of a final target cannot be
                # attributed to the execution body: it is an external
                # conflict, a read error or an unknown state.  The commit
                # stops **here** — the final is not switched, not restored
                # and not overwritten, and the body is not accused.  The
                # attempt ends in a refusal that grants no success.
                klass = str(conflicts[0].get("class") or "unknown")
                refusal_reason = {
                    "external_conflict": "external_conflict",
                    "read_error": "final_unreadable",
                }.get(klass, "unattributed_change")
                fields.update(
                    {
                        "commit": "rejected",
                        "commit_reason": refusal_reason,
                        "published": [],
                        "rolled_back": [],
                        "refused": True,
                        "refused_reason": refusal_reason,
                        "refused_class": klass,
                        "rejected": isolation.quarantine(changes),
                    }
                )
                # R13-FIX (§5-1) — a prepared journal of an older
                # generation may not be used to restore a final whose state
                # is not proven: it is marked unusable (the file stays as
                # the evidence of the half-published state).
                isolation.invalidate_journal(
                    self._commit_journal_path(card.task_id), refusal_reason
                )
                # R14-FIX-B (§5-1) — 混合差异：**逐项留证 + 整批冻结**。
                # 确证违规的那几个 final 上的字节是执行体自己写上去的，
                # 提交端有权把它们交回执行体跑之前的那份可信副本；其余
                # 来源不明的 final 一个字节都不动，只记进 ledger。
                violation_finals = {
                    str(item.get("final") or "") for item in violations
                }
                violation_changes = [
                    change
                    for change in changes
                    if str(change.get("final") or "") in violation_finals
                ]
                if violation_changes:
                    granted, grant_reason = self._commit_admission_locked(
                        card.task_id, attempt_id, epoch, utcnow()
                    )
                    if granted:
                        fields["rolled_back"] = isolation.restore(
                            write_set,
                            snapshot,
                            isolation.claim_changes(violation_changes),
                            authoritative=authoritative,
                        )
                    else:
                        fields["rollback_skipped"] = grant_reason
                # 这一批没能证明这些 final 的来源：现物上留着**没被证明过
                # 的字节**。它们不能被下一代当成基线 seed，也不能被签进
                # 下一代的清单 —— 记进 ledger，下一代要么自己产出这些字节，
                # 要么整批冻结。
                #
                # R16-FIX (R15-EVAL §6-1「先隔离整批」) — **混合跳过**
                # 也要整批留证：R15 把**所有**违规项排除在标记集合之外，
                # 于是「恢复入口跳过（来源不明、没恢复回去）的辅件」逃过
                # 了标记 —— 那一批的账本只标了主件，辅件上那份来源不明的
                # 字节留到了下一代，被签进了清单。判据是**这一批的结果**：
                # 恢复回可信副本的（有 ``action == "restored"``）不标，
                # 没恢复回去的（跳过的、没拿到准入的）一律标。
                rolled_back_actions = fields.get("rolled_back") or []
                restored = {
                    str(item.get("final") or "")
                    for item in rolled_back_actions
                    if str(item.get("action") or "") == "restored"
                }
                unproven_batch: list[str] = []
                for candidate in [
                    *[str(item.get("final") or "") for item in conflicts],
                    *sorted(violation_finals),
                ]:
                    if not candidate or candidate in restored:
                        continue
                    if candidate in unproven_batch:
                        continue
                    unproven_batch.append(candidate)
                self._record_unproven_finals(
                    card.task_id,
                    unproven_batch,
                    reason=refusal_reason,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=actor,
                )
                self.ledger.append(
                    "refused",
                    card.task_id,
                    reason=refusal_reason,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    verdict=None,
                    acceptance_ok=False,
                    evidence=classification,
                    notes=[
                        "the state of a final target could not be attributed to "
                        "the execution body — the commit stopped without "
                        "touching the final; nothing was published and no "
                        "version of this task was accepted"
                    ],
                    actor=actor,
                )
                self.ledger.append(
                    "write_rejected",
                    card.task_id,
                    reason=refusal_reason,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    targets=[item.get("final") for item in conflicts],
                    rolled_back=[],
                    notes=[
                        "the commit was refused — the final target was not "
                        "overwritten and the execution body was not blamed"
                    ],
                    actor=actor,
                )
                # R13-FIX (§5-1) — the write authority of this generation
                # dies with the attempt: the refusal is immediate and
                # durable, the old generation may not write any more.
                if attempt_id and epoch is not None:
                    self._mark_lease_lost(
                        card.task_id, epoch, f"commit_refused:{refusal_reason}"
                    )
                return finish(fields)

            if violations:
                # R14-FIX-B (§5-1) — 分类先于切换：**确证违规**（final 上
                # 的字节就是这一代执行体自己产出的字节）在切换之前就拦下：
                # 这一批**一个字节都不发布**（整批冻结），final 交回提交端
                # —— 恢复到执行体跑之前的那份可信副本（恢复需要新鲜的准入
                # 与归属证明：现物摘要必须还是检测时读到的那一份）。
                violation_finals = {
                    str(item.get("final") or "") for item in violations
                }
                violation_changes = [
                    change
                    for change in changes
                    if str(change.get("final") or "") in violation_finals
                ]
                granted, grant_reason = self._commit_admission_locked(
                    card.task_id, attempt_id, epoch, utcnow()
                )
                rolled_back: list[dict[str, Any]] = []
                if granted:
                    rolled_back = isolation.restore(
                        write_set,
                        snapshot,
                        isolation.claim_changes(violation_changes),
                        authoritative=authoritative,
                    )
                else:
                    fields["rollback_skipped"] = grant_reason
                # R15-FIX (R14-EVAL §6-1) — 违规对象保持隔离：没有被恢复
                # 回去的 final（来源不明的现物）不得成为下一代的基线。
                self._record_unproven_finals(
                    card.task_id,
                    [
                        str(item.get("final") or "")
                        for item in rolled_back
                        if str(item.get("final") or "")
                        and item.get("action") != "restored"
                    ],
                    reason="isolation_violation",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=actor,
                )
                fields.update(
                    {
                        "commit": "rejected",
                        "commit_reason": "isolation_violation",
                        "published": [],
                        "isolation_violation": True,
                        "refused": True,
                        "refused_reason": "isolation_violation",
                        "rolled_back": rolled_back,
                        "rejected": isolation.quarantine(changes),
                    }
                )
                self.ledger.append(
                    "isolation_violation",
                    card.task_id,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    targets=[item.get("final") for item in violations],
                    notes=[
                        "the body wrote a final target directly — the isolation "
                        "was bypassed; the batch was frozen before the switch, "
                        "no version of this task was accepted"
                    ],
                    actor=actor,
                )
                self.ledger.append(
                    "write_rejected",
                    card.task_id,
                    reason="isolation_violation",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    targets=[item.get("final") for item in violations],
                    rolled_back=rolled_back,
                    notes=[
                        "the commit was refused — the execution body bypassed "
                        "the isolation and wrote a final target directly"
                    ],
                    actor=actor,
                )
                # R14-FIX-B (§5-1) — 尝试以「不授予成功」终止：任务保持
                # 打开，这一代的写权立刻撤销（不等租约过期）。
                self.ledger.append(
                    "refused",
                    card.task_id,
                    reason="isolation_violation",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    verdict=None,
                    acceptance_ok=False,
                    evidence=classification,
                    notes=[
                        "the attempt ended in a refused commit — nothing was "
                        "published, the task stays open and this generation may "
                        "not write any more"
                    ],
                    actor=actor,
                )
                if attempt_id and epoch is not None:
                    self._mark_lease_lost(
                        card.task_id, epoch, "commit_refused:isolation_violation"
                    )
                return finish(fields)

            if not gate_ok:
                evidence = isolation.quarantine(changes)
                # R11-FIX (§3.4) — the rollback is a write to the final
                # targets: it needs a **fresh** admission and an ownership
                # proof.  A generation that lost the lease owns nothing and
                # may not touch a final target (F).
                granted, grant_reason = self._commit_admission_locked(
                    card.task_id, attempt_id, epoch, utcnow()
                )
                rolled_back: list[dict[str, Any]] = []
                if granted:
                    rolled_back = isolation.restore(
                        write_set,
                        snapshot,
                        isolation.claim_changes(
                            c for c in changes if c["final"] in direct_manifest
                        ),
                        authoritative=authoritative,
                    )
                else:
                    fields["rollback_skipped"] = grant_reason
                if direct_manifest:
                    restored = {r["final"] for r in rolled_back
                                if r["action"] in ("restored", "removed")}
                    unresolved = [str(Path(root) / rel)
                                  for root, entry in direct_manifest.items()
                                  for rel in entry["direct_stats"]
                                  if str(Path(root) / rel) not in restored]
                    if unresolved:
                        self._record_unproven_finals(
                            card.task_id, unresolved, reason="direct_rollback_unverified",
                            attempt_id=attempt_id, epoch=epoch, actor=actor,
                        )
                fields.update(
                    {
                        "commit": "failed",
                        "commit_reason": gate_reason,
                        "rolled_back": rolled_back,
                        "rejected": evidence,
                        "stage_errors": stage_errors,
                    }
                )
                if accepted_errors:
                    fields["accepted_errors"] = accepted_errors
                if gate_reason != "model_evidence_unverified":
                    self.ledger.append(
                        "write_failed",
                        card.task_id,
                        reason=gate_reason,
                        attempt_id=attempt_id,
                        epoch=epoch,
                        errors=stage_errors,
                        rolled_back=rolled_back,
                        notes=[
                            "the commit was blocked by the precheck — nothing was "
                            "published"
                        ],
                        actor=actor,
                    )
                return finish(fields)

            if write_set.empty:
                return finish(fields)

            journal_path = self._commit_journal_path(card.task_id)
            journal_to_clear = journal_path
            # R13-FIX (§5-2) — the restore baseline of the batch is the
            # **trusted** state of the finals (the snapshot taken before
            # the body ran), never the live bytes: the live bytes may be
            # the ones the body wrote behind the isolation.
            trusted_copies = {
                final: {
                    "copy": entry.get("copy"),
                    "manifest": entry.get("manifest") or {},
                }
                for final, entry in (snapshot or {}).items()
                if isinstance(entry, dict) and entry.get("copy")
            }
            published = isolation.publish(
                write_set,
                seeded=seeded,
                frozen=frozen,
                journal_path=journal_path,
                # R18-FIX (R17-EVAL §6-1 第 1 条) — 这一批的隔离标记写在
                # **共享**目录里（跨任务可见），别的任务在 seed 之前就能
                # 看见「这一批正在切换这些资源」。
                batch_isolation_dir=self._batch_isolation_dir(),
                trusted=trusted_copies,
                # R14-FIX-B (§5-1) — 整批冻结的前提：清单里不能出现
                # **来源无法证明**的现物；切换时必须核对被检查过的那一版。
                untrusted=dict(untrusted or {}),
                expected_live={
                    target.final: str((snapshot.get(target.final) or {}).get("sha256"))
                    for target in write_set.targets
                    if (snapshot.get(target.final) or {}).get("sha256")
                },
                # R17-FIX (§6-1 第 2 条) — 目录资源按**子项**核对：
                # 现物里每个子项的摘要，让「沿用现物」和「这一批自己
                # 产出」能分开。
                expected_live_items={
                    os.path.join(target.final, rel): str(sha)
                    for target in write_set.targets
                    for rel, sha in (
                        (snapshot.get(target.final) or {}).get("manifest") or {}
                    ).items()
                },
                # R17-FIX (§6-1 第 2 条「首次使用须显式授权或只接收自产」)
                # — 已经证明过的版本：这一批**没有自己产出**的字节，只有
                # 落在这份清单里（摘要相同）才能签进这一代的清单。
                proven=dict(proven or {}) if proven is not None else None,
                # 运营方显式授权的首次使用（home settings 的
                # ``first_use_allow``）。
                first_use_authorized=self._first_use_authorised(),
                # R24-FIX — attributed direct writes are adopted (manifest
                # only), never switched/overwritten by publish.
                direct_finals=direct_manifest,
                journal_meta={
                    "seed_marks": isolation.seed_marks,
                    "evidence": dict(terminal_evidence or {}),
                    "task_id": card.task_id,
                    "attempt_id": attempt_id,
                    "epoch": epoch,
                },
                keep_journal=True,
                authorize=lambda: self._commit_admission_locked(
                    card.task_id, attempt_id, epoch, utcnow()
                ),
            )
            for _entry in isolation.recovered_journals:
                if _entry.get("action") == "committed_recovered":
                    fields.update(commit="rejected", commit_reason="closure_pending",
                                  terminal_deferred=True, commit_barrier=False)
                    return fields
            errors = list(isolation.publish_errors)
            fields.update(
                {
                    "commit": "published",
                    "commit_reason": reason,
                    "published": published,
                    "publish_errors": errors,
                    "recovered_journals": list(isolation.recovered_journals),
                }
            )
            if errors:
                fields["commit"] = "failed"
                fields["commit_reason"] = "publish_failed"
                # R14-FIX-B (§5-1) — 整批冻结：来源无法证明的现物不能
                # 进清单，于是这一批**一个字节都不切**；现物上留着没被
                # 证明过的字节，必须记进 ledger 传给下一代。
                unproven_errors = [
                    item
                    for item in errors
                    if item.get("error") == "unproven_baseline"
                ]
                if unproven_errors:
                    fields["commit_reason"] = "unproven_baseline"
                    fields["refused"] = True
                    fields["refused_reason"] = "unproven_baseline"
                    self._record_unproven_finals(
                        card.task_id,
                        [str(item.get("final") or "") for item in unproven_errors],
                        reason="unproven_baseline",
                        attempt_id=attempt_id,
                        epoch=epoch,
                        actor=actor,
                    )
                publish_changes = isolation.detect_changes(write_set, snapshot)
                evidence = isolation.quarantine(publish_changes)
                # R15-FIX (R14-EVAL §6-1) — 失败的对象保持隔离：发布失败
                # 的 final 上的字节没有被证明过（这一批没有闭合），下一代
                # 不得把它们当基线。
                self._record_unproven_finals(
                    card.task_id,
                    [
                        str(item.get("final") or "")
                        for item in errors
                        if str(item.get("final") or "")
                        and item.get("error") != "unproven_baseline"
                    ],
                    reason="publish_failed",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=actor,
                )
                # R11-FIX (§3.4) — the rollback needs a fresh admission and
                # an ownership proof; the observation alone is not a right
                # to undo the bytes (F).
                granted, grant_reason = self._commit_admission_locked(
                    card.task_id, attempt_id, epoch, utcnow()
                )
                # R14-FIX-B (§5-1) — 回滚只能撤**这一代自己**写上去的字节。
                # 检测之后才落进来的外部写、来源不明的现物：它们不是我们
                # 写的，用控制副本盖掉它们同样等于「覆盖外写」（R13-EVAL
                # §3 B 第 3 条）。归属不明的差异只留证，不回滚。
                publish_classes = isolation.classify_changes(
                    publish_changes,
                    window=execution_window,
                    authoritative=authoritative,
                    snapshot=snapshot,
                    body_digests=body_digests,
                    direct_writes=grants,
                )
                ours: list[dict[str, Any]] = []
                untouched: list[dict[str, Any]] = []
                for change, item in zip(publish_changes, publish_classes):
                    if (item.get("class") == "confirmed_violation" and change in changes
                            and change["final"] not in grants):
                        ours.append(change)
                    else:
                        untouched.append(
                            {
                                "final": change.get("final"),
                                "kind": change.get("kind"),
                                "class": item.get("class"),
                                "reason": item.get("reason"),
                                "action": "skipped_unknown_author",
                            }
                        )
                rolled_back: list[dict[str, Any]] = []
                if granted:
                    rolled_back = isolation.restore(
                        write_set,
                        snapshot,
                        isolation.claim_changes(ours),
                        authoritative=authoritative,
                    )
                else:
                    fields["rollback_skipped"] = grant_reason
                if untouched:
                    fields["rollback_untouched"] = untouched
                    # R15-FIX (R14-EVAL §6-1) — **跳过的对象保持隔离**：
                    # 来源不明的现物没有被回滚（也不该由我们回滚），它
                    # 的字节从此不是基线，必须记进 ledger 传给下一代。
                    self._record_unproven_finals(
                        card.task_id,
                        [str(item.get("final") or "") for item in untouched],
                        reason="rollback_untouched_unknown_author",
                        attempt_id=attempt_id,
                        epoch=epoch,
                        actor=actor,
                    )
                fields.update(
                    {
                        "rolled_back": rolled_back,
                        "rejected": evidence,
                        "publish_errors": errors,
                    }
                )
                if unproven_errors:
                    # A refusal is terminal for this attempt, not for the task.
                    # Revoke after the last permitted compensation but before
                    # any diagnostic append can fail and strand a live writer.
                    if not self._mark_lease_lost(
                        card.task_id, epoch, "commit_refused:unproven_baseline"
                    ):
                        fields["revocation_persist_failed"] = True
                    self.ledger.append(
                        "refused", card.task_id, reason="unproven_baseline",
                        attempt_id=attempt_id, epoch=epoch, verdict=None,
                        acceptance_ok=False, evidence=unproven_errors, actor=actor,
                    )
                self.ledger.append(
                    "write_failed",
                    card.task_id,
                    reason=str(fields.get("commit_reason") or "publish_failed"),
                    attempt_id=attempt_id,
                    epoch=epoch,
                    errors=errors,
                    rolled_back=rolled_back,
                    notes=[
                        "the staged files could not be published — the attempt "
                        "did not write the final target"
                    ],
                    actor=actor,
                )
                return finish(fields)

            manifest = dict(isolation.published_manifest)
            # R15-FIX (R14-EVAL §6-1) — 「这一批自己产出了这些字节」的
            # 消标**不再在这里**写：这里离提交闭合还差观察、sidecar 和
            # journal 三步。消标事件改到提交真正闭合之后写，并且绑定
            # commit_id（见下面 ``_close_accepted_version``）。
            version = self._manifest_version(manifest)
            fields["published_version"] = version
            fields["attribution"] = dict(version.get("attribution", {}))
            observed = self._observe_targets(write_set, manifest)
            drift = set(isolation.direct_mismatches(direct_manifest))
            drift.update(k for k, v in direct_manifest.items()
                         if {f: x for f, x in manifest.get(k, {}).items() if f != "closure"} != v)
            for item in observed:
                if item["final"] in drift:
                    item.update(mismatch=True, reason="direct_version_changed")
            fields["observed"] = observed
            mismatch = [item for item in observed if item.get("mismatch")]
            if mismatch:
                fields["commit"] = "failed"
                fields["commit_reason"] = "observe_mismatch"
                # R15-FIX (R14-EVAL §6-1) — 观察失败的对象**保持隔离**：
                # 现物上的字节既不是我们发布的那份，也不是被证明过的那份，
                # 下一代不得把它当基线。
                self._record_unproven_finals(
                    card.task_id,
                    [str(item.get("final") or "") for item in mismatch],
                    reason="observe_mismatch",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=actor,
                )
                self.ledger.append(
                    "write_failed",
                    card.task_id,
                    reason="observe_mismatch",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    observed=mismatch,
                    notes=[
                        "the bytes on the final target are not the bytes this "
                        "attempt published — the commit does not count"
                    ],
                    actor=actor,
                )
                # R11-FIX (§3.4) — a batch whose observation failed is **not**
                # a committed batch: the journal stays as the evidence of the
                # half-published state and the next authorised attempt
                # recovers it conditionally.  Marking it committed here
                # would let a later run close a receipt for bytes that were
                # never verified (E: 观察失败后崩溃).
                # R12-FIX (§5-1) — the observation failure belongs to the
                # isolation object; ``self`` is the dispatcher and has no
                # ``publish_errors`` (the AttributeError used to abort the
                # attempt before the receipt was written).
                isolation.publish_errors.append(
                    {"final": str(journal_path), "error": "observe_mismatch_not_committed"}
                )
                fields.setdefault("publish_errors", []).append(
                    {"final": str(journal_path), "error": "observe_mismatch_not_committed"}
                )
                return finish(fields)
            # R14-FIX-B (§5-1) — the post-publish "isolation violation"
            # branch is gone: a confirmed violation is caught **before** the
            # switch (see the `if violations:` block above), so the batch
            # never publishes and the final is handed back to the commit
            # endpoint.  Nothing below this point may treat a bypassed
            # isolation as a published version.
            if authorised_direct:
                fields["direct_write_authorizations"] = authorised_direct
                bases = sorted({
                    str(item["evidence"].get("attribution_basis") or "unproven")
                    for item in authorised_direct
                })
                per_target = {
                    str(item["final"]): dict(
                        item["evidence"].get("direct_write_basis", {}).get("attribution")
                        or {
                            "attribution_basis": item["evidence"].get("attribution_basis"),
                            "bytes_adopted": True,
                            "author_proven": bool(item["evidence"].get("writer_verified")),
                            "writer_verified": bool(item["evidence"].get("writer_verified")),
                            "compensatable": bool(item["evidence"].get("writer_verified")),
                        }
                    )
                    for item in authorised_direct
                }
                fields["direct_write_attribution"] = per_target
                self.ledger.append(
                    "direct_write_authorized", card.task_id,
                    reason="authorized_final_written_in_window",
                    attempt_id=attempt_id, epoch=epoch, targets=list(grants),
                    evidence=authorised_direct, actor=actor,
                    attribution_basis=(bases[0] if len(bases) == 1 else "mixed"),
                    attribution_bases=bases,
                    attribution=per_target,
                    notes=[
                        "attribution basis per target: "
                        + ", ".join(f"{k}={v['attribution_basis']}" for k, v in sorted(per_target.items()))
                        + "; accepted digest and per-item grants verified"
                    ],
                )
            commit_id = self._commit_id(card.task_id, attempt_id, epoch, version)
            fields["commit_id"] = commit_id
            sidecar_ok, sidecar_error = self._record_published_version(
                card.task_id, attempt_id, epoch, version, commit_id
            )
            if not sidecar_ok:
                # R9-FIX (§3.2) — no durable receipt means the publish does
                # not count.  Roll the bytes back and never append a
                # successful done.
                rolled_back = isolation.rollback_publication()
                self._revoke_published_version(
                    card.task_id, fields.get("commit_id")
                )
                # R15-FIX (R14-EVAL §6-1) — 未闭合的提交保持隔离：没有被
                # 回滚回去的 final，其字节既不是被证明过的旧版本，也不是
                # 一次成功提交的产物 —— 下一代不得把它当基线。
                self._record_unproven_finals(
                    card.task_id,
                    [
                        str(item.get("final") or "")
                        for item in rolled_back
                        if str(item.get("final") or "")
                        and item.get("action") != "restored"
                    ],
                    reason="sidecar_failed",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=actor,
                )
                errors = [
                    {
                        "final": str(self._authority_path(card.task_id)),
                        "error": f"sidecar_failed:{sidecar_error}",
                    }
                ]
                fields.update(
                    {
                        "commit": "failed",
                        "commit_reason": "sidecar_failed",
                        "published": [],
                        "publish_errors": errors,
                        "rolled_back": rolled_back,
                        "rejected": isolation.quarantine(changes),
                    }
                )
                fields.pop("commit_id", None)
                fields.pop("published_version", None)
                fields.pop("observed", None)
                self.ledger.append(
                    "write_failed",
                    card.task_id,
                    reason="sidecar_failed",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    errors=errors,
                    rolled_back=rolled_back,
                    notes=[
                        "the published-version sidecar could not be persisted — "
                        "the publish was rolled back"
                    ],
                    actor=actor,
                )
                if not rolled_back:
                    if isolation.discard_journal(journal_path):
                        journal_to_clear = None
                return finish(fields)
            if not isolation.mark_journal_committed(journal_path):
                rolled_back = isolation.rollback_publication()
                self._revoke_published_version(
                    card.task_id, fields.get("commit_id")
                )
                # R15-FIX (R14-EVAL §6-1) — 未闭合的提交保持隔离（与
                # sidecar_failed 同理）：没有被回滚回去的 final 不得成为
                # 下一代的基线。
                self._record_unproven_finals(
                    card.task_id,
                    [
                        str(item.get("final") or "")
                        for item in rolled_back
                        if str(item.get("final") or "")
                        and item.get("action") != "restored"
                    ],
                    reason="journal_commit_failed",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    actor=actor,
                )
                fields.update(
                    {
                        "commit": "failed",
                        "commit_reason": "journal_commit_failed",
                        "published": [],
                        "rolled_back": rolled_back,
                    }
                )
                fields.pop("commit_id", None)
                fields.pop("published_version", None)
                self.ledger.append(
                    "write_failed",
                    card.task_id,
                    reason="journal_commit_failed",
                    attempt_id=attempt_id,
                    epoch=epoch,
                    rolled_back=rolled_back,
                    notes=[
                        "the journal could not be marked committed — the publish "
                        "was rolled back"
                    ],
                    actor=actor,
                )
                if not rolled_back:
                    if isolation.discard_journal(journal_path):
                        journal_to_clear = None
                return finish(fields)
            journal_committed = True
            fields["closure_manifest"] = manifest
            fields["closure_evidence"] = dict(terminal_evidence or {})
            publication = {"task_id": card.task_id, "attempt_id": attempt_id, "epoch": epoch,
                           "version": version, "commit_id": commit_id, "manifest": manifest,
                           "evidence": fields["closure_evidence"]}
            try:
                journal_text = journal_path.read_text(encoding="utf-8")
                journal_data = json.loads(journal_text)
                if (not isinstance(journal_data, dict) or not self._journal_matches(journal_data, publication)
                        or not self._matches_authority(self._read_authority(card.task_id), publication)
                        or (finalize is not None and not self._pending_valid(card.task_id, publication))):
                    raise ValueError("publication_mismatch")
                current = self.ledger.decision_snapshot()
                if not self._registration_matches(current, publication, allow_absent=True):
                    raise ValueError("registration_mismatch")
                granted, why, _ = self._lease_authority(card.task_id, attempt_id, epoch,
                                                        utcnow(), action="registration", snapshot=current)
                if not granted:
                    raise ValueError(why)
            except (OSError, ValueError, LedgerUnreadable, TypeError, KeyError, AttributeError, RecursionError) as exc:
                return defer_publication(fields, exc)
            if not self._guard_direct_closure(card.task_id, attempt_id, epoch,
                                              fields, manifest, actor):
                return finish(fields)
            # R12-FIX (§5-1) — the isolation violation is judged *before* the
            # sidecar and the journal commit (see the refusal above): a
            # bypassing attempt never reaches this point.
            # R15-FIX (R14-EVAL §6-1) — 提交到这里才真正闭合：字节被
            # **观察**过（observe_mismatch 不会走到这里）、sidecar 已持久
            # 化、journal 已标记 committed。只有这一刻，这一批的字节才
            # 是「最近已接受的不可变版本」，也只有这一刻才可以消掉
            # 「未证明」的隔离标记。
            try:
                registered = self._close_accepted_version(
                    card.task_id, attempt_id, epoch, version, manifest,
                    commit_id=commit_id, actor=actor, proof=self._source_proof(current),
                )
            except (OSError, LedgerUnreadable) as exc:
                return defer_publication(fields, exc)
            if not registered:
                # Committed bytes + an unknown source proof are a recovery
                # obligation, not a newly invented negative verdict.
                fields["commit"] = "unproven"
                return defer_publication(fields, OSError("registration_unproven"))
            return finish(fields)

    # ------------------------------------------------------------------
    def _authority_path(self, task_id: str) -> Path:
        """The durable record of the last published version of a task.

        It is written inside the commit lock, *before* the terminal event
        is appended.  Reading it in a later commit closes the window in
        which a winner has published but its ``done`` event is not in the
        ledger yet: a losing generation can never mistake the winner's
        bytes for its own and roll them back.
        """
        key = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:24]
        return Path(self.config.home) / "published" / f"{key}.json"

    def _guard_direct_closure(
        self, task_id: str, attempt_id: str | None, epoch: int | None,
        fields: dict, manifest: dict, actor: str | None,
    ) -> bool:
        """A later owner cannot inherit our green terminal, even for equal bytes."""
        version = fields.get("published_version") or {}
        commit_id = fields.get("commit_id")
        changed = Isolation.direct_mismatches(manifest)
        if version.get("direct_stats") and (
            self._manifest_version(manifest) != version
            or self._commit_id(task_id, attempt_id, epoch, version) != commit_id
        ):
            changed = list(version["direct_stats"])
        if not changed:
            return True
        fields.update(commit="failed", commit_reason="direct_version_changed",
                      direct_version_changed=changed)
        self._revoke_published_version(task_id, commit_id)
        self.ledger.append("accepted_revoked", task_id, attempt_id=attempt_id,
                           epoch=epoch, commit_id=commit_id, actor=actor,
                           reason="direct_version_changed", targets=changed)
        self._record_unproven_finals(task_id, changed, reason="direct_version_changed",
                                     attempt_id=attempt_id, epoch=epoch, actor=actor)
        return False

    @staticmethod
    def _manifest_version(manifest: dict) -> dict:
        version: dict[str, Any] = {"files": {}, "dirs": {}}
        for final, entry in manifest.items():
            if entry.get("kind") == "dir":
                version["dirs"][final] = dict(entry.get("files") or {})
            else:
                version["files"][final] = {
                    "exists": bool(entry.get("exists")), "sha256": entry.get("sha256"),
                }
            if "direct_stats" in entry:
                version.setdefault("direct_stats", {})[final] = entry["direct_stats"]
            if "attribution" in entry:
                version.setdefault("attribution", {})[final] = entry["attribution"]
        if any("closure" in entry for entry in manifest.values()):
            # Includes exclusions, original verdict digest, observed identity
            # and the intersection of seed marks with the actual write set.
            version["closure_sha256"] = Isolation.closure_digest(manifest)
        return version

    @staticmethod
    def _commit_id(
        task_id: str, attempt_id: str | None, epoch: int | None,
        version: dict[str, Any],
    ) -> str:
        """A stable id binding a receipt to one published version.

        The id covers the task, the attempt/epoch and the immutable digest
        manifest, so a done event, its recoverable sidecar and the bytes on
        disk can be matched one to one.
        """
        material = json.dumps(
            {
                "task_id": task_id,
                "attempt_id": attempt_id,
                "epoch": epoch,
                "version": version,
            },
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        return "commit-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]

    def _record_published_version(
        self, task_id: str, attempt_id: str | None, epoch: int | None,
        version: dict[str, Any], commit_id: str | None = None,
    ) -> tuple[bool, str | None]:
        """Persist the recoverable receipt of the published version.

        R9-FIX (§3.2) — the write is synced, atomically replaced and the
        parent directory is synced.  A failure is returned, never ignored:
        without a durable sidecar the publish must not become a done.
        """
        path = self._authority_path(task_id)
        tmp = path.with_name(
            f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "task_id": task_id,
                "attempt_id": attempt_id,
                "epoch": epoch,
                "commit_id": commit_id,
                "version": version,
                "attribution": dict(version.get("attribution", {})),
            }
            data = json.dumps(
                payload, ensure_ascii=False, sort_keys=True
            ).encode("utf-8")
            with open(tmp, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return True, None
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False, str(exc)

    def _published_authority(
        self, task_id: str | None
    ) -> tuple[dict[str, str], dict[str, dict]]:
        """The digests of the versions this task published and did not revoke.

        R7-FIX (M3/M4) — a rejected generation may only roll back bytes
        that are its own.  The published versions of the winning attempts
        are the authoritative baseline: a final target whose current
        digest equals the winner's published digest is never touched.
        Only a successful (``verdict == "pass"``) terminal event counts;
        a rejected/failed done must never become an authority.
        """
        if not task_id:
            return {}, {}
        active: dict[tuple[str, str], dict] = {}
        # Preferred source: the sidecar written inside the commit lock.
        sidecar = self._authority_path(task_id)
        try:
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("version"), dict):
            active[("sidecar", "0")] = payload["version"]
        else:
            # Backwards compatible fallback for ledgers written before the
            # sidecar existed.  The old writer did not persist ``verdict``
            # in every event; a version is accepted only when the event is
            # not explicitly a failure.
            for record in self.ledger.events(task_id):
                if record.get("event") != "done":
                    continue
                version = record.get("published_version")
                if not isinstance(version, dict):
                    continue
                if record.get("verdict") in ("fail", "rejected"):
                    continue
                key = (str(record.get("attempt_id")), str(record.get("epoch")))
                active[key] = version
        files: dict[str, str] = {}
        dirs: dict[str, dict] = {}
        for version in active.values():
            for final, info in (version.get("files") or {}).items():
                if isinstance(info, dict):
                    if info.get("exists") and info.get("sha256"):
                        files[final] = str(info["sha256"])
                elif info:
                    files[final] = str(info)
            for final, manifest in (version.get("dirs") or {}).items():
                if isinstance(manifest, dict):
                    dirs[final] = manifest
        return files, dirs

    # ------------------------------------------------------------------
    # R14-FIX-B (§5-1) — 来源证明：基线、taint、正证
    # ------------------------------------------------------------------
    def _source_proof(
        self, snapshot: DecisionSnapshot | None = None,
    ) -> tuple[AcceptedRegistry, dict[str, dict], str | None]:
        """Read the ledger **once** and fold it into the two conclusions.

        R16-FIX (R15-EVAL §6-1「一次一致读账」) — 登记簿（哪些资源有
        **已接受的不可变版本**）和隔离标记（哪些资源的现物**没有被证明
        过**）必须来自**同一次**读取：两次分开的读账之间账本可能变，
        两个结论就可能互相矛盾 —— 一个说「有基线」，另一个说「没基线」。
        R15 的两处分次读账（``_accepted_registry`` 与 ``_unproven_finals``）
        正是这样互相矛盾的。

        账本读不出来时**不放行**：第三个返回值是错误说明，调用方必须把
        这一批停在这里（缺证即停），不能把「读不到」当成「没有历史」。

        R17-FIX (R16-EVAL §6-1 第 1 条「严格读账失败在执行前停」) —
        这一读必须是**严格读**：``Ledger.events()`` 的宽松模式会吞掉
        ``OSError`` 并返回 ``[]``，上层于是把「读不到」当成「没有历史」
        （R16-EVAL §4.1 实测：读文件失败一次，未证明的 ``STOLEN\\n`` 被签进
        成功清单，依赖放行）。严格读把三种状态分开：

        * **空账**（文件不存在）→ 空账本，不是错误；
        * **不可读**（``OSError`` / 坏 UTF-8）→ ``ledger_unreadable``；
        * **损坏**（坏行）→ ``ledger_corrupt``。
        """
        try:
            view = snapshot if snapshot is not None else self.ledger.decision_snapshot()
            if view.unreadable is not None:
                raise view.unreadable
            events = view.events
            # An unsynced registration, revocation or unmark is not usable
            # source proof, even for a different task sharing this path.
            if not view.source_proven:
                return AcceptedRegistry(), {}, "ledger_unreadable:source_receipts"
        except LedgerUnreadable as exc:
            reason = getattr(exc, "reason", "unreadable") or "unreadable"
            return AcceptedRegistry(), {}, f"ledger_{reason}:{exc.path}"
        except Exception as exc:  # a broken ledger must not invent a baseline
            return AcceptedRegistry(), {}, f"ledger_unreadable:{exc}"
        registry, marks = fold_source_proof(events)
        return registry, marks, None

    def _first_use_authorised(self) -> set[str]:
        """The resources whose **first use** an operator authorised.

        R17-FIX (R16-EVAL §6-1 第 2 条「首次使用须显式授权或只接收自
        产」) — 一个**从来没有被接受过**的资源，它的现物字节来源不明：
        要让它进这一代的清单，运营方必须**显式**授权（home settings 的
        ``first_use_allow``），否则这一批只能自己产出这些字节。

        没有配置时这个集合是空的：首次使用必须自产。
        """
        try:
            settings = load_settings(self.config.home)
        except Exception:  # never raise — a missing setting is no authorisation
            return set()
        raw = settings.get("first_use_allow")
        if not isinstance(raw, (list, tuple, set)):
            return set()
        return {str(item).strip() for item in raw if str(item).strip()}

    def _accepted_registry(self) -> AcceptedRegistry:
        """The registry of the **accepted versions** of every resource.

        R15-FIX (R14-EVAL §6-1) — the registry is folded from the whole
        ledger, not from one task: a final target is a resource of the
        workspace, so the version another task accepted for it is just as
        binding as the one this task accepted.

        R16-FIX (§6-1「一次一致读账」) — 这一份登记簿和 ``_unproven_finals``
        的标记来自**同一次**账本读取。
        """
        registry, _marks, error = self._source_proof()
        if error:
            # 账本读不出来 = 没有基线。调用方（``_unproven_targets``）会
            # 拿到这个错误并停掉整批；这里只保证不凭空造一份基线。
            return AcceptedRegistry()
        return registry

    def _unproven_finals(self, task_id: str | None) -> dict[str, dict]:
        """The finals whose **live bytes were never proven**.

        R16-FIX (R15-EVAL §6-1) — 消标（``final_proven``）必须同时绑定

        * 一个**确实闭合**的提交（``commit_id``），
        * **它要消的那一个标记**的序号（``mark_seq``），以及
        * 这个提交确实在标记**之后**写过同一资源的已接受版本。

        只有 ID 不够：一个旧证明被重放一次，什么也消不掉。折叠在
        ``accepted.fold_source_proof`` 里完成，与登记簿同账本读一次。
        """
        _registry, marks, error = self._source_proof()
        if error:
            return {}
        return marks

    @staticmethod
    def _live_items(entry: dict) -> dict[str, dict]:
        """The verified live state of a resource, item by item.

        A plain file is one item (the key ``""``); a directory is one
        item per child (the key is the child path relative to the
        directory).  The digests come from the **snapshot** — the copy the
        commit endpoint took and verified before the body ran.
        """
        if not isinstance(entry, dict):
            return {}
        if entry.get("kind") == "dir":
            manifest = entry.get("manifest") or {}
            return {
                str(rel): {"sha256": sha, "exists": True}
                for rel, sha in manifest.items()
            }
        if entry.get("exists"):
            return {"": {"sha256": entry.get("sha256"), "exists": True}}
        return {}

    def _unproven_targets(
        self,
        task_id: str | None,
        write_set: WriteSet,
        snapshot: dict[str, dict],
        proof: tuple[AcceptedRegistry, dict[str, dict], str | None] | None = None,
    ) -> dict[str, str]:
        """The finals of this write set whose live bytes are **unproven**.

        Four reasons make the live bytes unusable as a baseline:

        * the snapshot could not read them (the state is unknown);
        * an earlier attempt (of **any** task) left unproven bytes on
          them;
        * they differ from the **last accepted version** of the resource
          (they are not the bytes we ever signed) — for a directory this
          is decided **per child item**, not per directory;
        * the resource has no accepted version at all and its live bytes
          are not a verified copy (nothing ever signed them).

        Such a final is not seeded and must not enter the manifest of
        this generation — the batch has to produce the bytes itself or
        the whole batch freezes.
        """
        accepted_files, _accepted_dirs = self._published_authority(task_id)
        # R16-FIX (R15-EVAL §6-1「一次一致读账」) — 登记簿和隔离标记来自
        # **同一次**账本读取：两次分开的读账之间账本可能变，两个结论就
        # 可能互相矛盾。
        if proof is None:
            registry, unproven, error = self._source_proof()
        else:
            registry, unproven, error = proof
        result: dict[str, str] = {}
        if error:
            # R16-FIX (§6-1「缺证即停」) — 账本读不出来 = 不知道基线。
            # 整批停：没有证就没有基线，也没有授权。这一批既不 seed，
            # 也不能签进任何清单。
            for target in write_set.targets:
                result[target.final] = "ledger_unreadable"
            return result
        for target in write_set.targets:
            entry = snapshot.get(target.final) or {}
            key = normalise_resource(target.final)
            if entry.get("read_error"):
                result[target.final] = "snapshot_unreadable"
                continue
            if key in unproven:
                result[target.final] = str(
                    unproven[key].get("reason") or "unproven_previous_attempt"
                )
                continue
            # R15-FIX (§6-1) — 单位是**资源及其子项**：一个被标成「未
            # 证明」的子项让**包含它的目录资源**也不再可信（下一代把
            # 声明从文件改成父目录也逃不掉）；反过来，一个被标过的
            # 目录让里面的文件也不可信。
            nested = self._nested_unproven_reason(key, unproven, write_set, target)
            if nested:
                result[target.final] = nested
                continue
            # R16-FIX (§6-1) — 以**子项身份**为单位核对最近已接受的
            # 不可变版本：父目录声明和子文件声明投影到**同一个**子项，
            # 换声明粒度绕不过去。
            diffs = registry.compare(target.final, self._live_items(entry))
            # R16-FIX (§6-1「缺失转新增」) — 已接受的版本说「这个子项不
            # 存在」，现在它存在了 → 这是一批**没有被证明过**的字节 →
            # 缺证即停。反过来（已接受说存在、现在不见了）只是一次
            # **删除**：删除不携带字节，不停；但这一代的清单必须把它记
            # 成 exists=False，否则下一代会把它当成新增。
            blocking = [
                item for item in diffs if item.get("kind") in ("changed", "added")
            ]
            if blocking:
                result[target.final] = "differs_from_accepted_version"
                continue
            # R16-FIX (§6-1「无历史须显式初始化」) — 这个资源**从没有被
            # 接受过**时，它的现物字节来源不明：**不能被这一批签进清
            # 单**。这条准入放在**签字的那一步**（``isolation.publish``
            # 的 ``proven`` 清单）：这一批**自己产出**的字节照签不误，
            # 沿用现物的一律拒签。没有版本不算漂移，但不是授信。
            accepted = accepted_files.get(target.final)
            live = entry.get("sha256")
            if isinstance(accepted, str) and isinstance(live, str) and live != accepted:
                result[target.final] = "differs_from_accepted_version"
        return result

    @staticmethod
    def _nested_unproven_reason(
        key: str,
        unproven: dict[str, dict],
        write_set: WriteSet,
        target: Any,
    ) -> str | None:
        """Is this target unproven because of a mark on a **related** path?

        R15-FIX (R14-EVAL §6-1) — the isolation is kept on the resource
        *and* its child items.  A mark on ``tree/item.txt`` makes the
        directory resource ``tree`` unproven as well — otherwise the next
        generation would simply declare the parent directory and walk
        around the mark.  The other way round holds too: a marked
        directory makes the files inside it unproven.

        A child that **another target of the same write set owns** (the
        acceptance artefact, an explicitly declared file) is left to that
        target: it has its own provenance handling.
        """
        owned = {
            normalise_resource(other.final)
            for other in write_set.targets
            if normalise_resource(other.final) != key
        }
        for marked_key in unproven:
            if marked_key == key:
                continue
            if is_under(marked_key, key):
                # the marked path is a child of this directory resource
                if marked_key in owned:
                    continue
                return "contains_unproven_item"
            if is_under(key, marked_key):
                # this target lives inside a marked (unproven) resource
                return "inside_unproven_resource"
        return None

    def _close_accepted_version(
        self,
        task_id: str,
        attempt_id: str | None,
        epoch: Any,
        version: dict[str, Any],
        manifest: dict[str, dict],
        *,
        commit_id: str | None,
        actor: str | None = None,
        proof: tuple[AcceptedRegistry, dict[str, dict], str | None] | None = None,
    ) -> bool:
        """Write the **accepted version** of every final of a closed commit.

        R15-FIX (R14-EVAL §6-1) — 只有走到这一步的提交才算「闭合」：
        字节已经被**观察**过、sidecar 已经持久化、journal 已经标记
        committed。于是这一批的字节成为这些资源的**最近已接受的不可变
        版本**，来源是这一次提交（task / attempt / epoch / commit）。

        记录的粒度是**目录子项**：一个目录资源不是一坨摘要，而是它的
        每一个子项各自一份「存在性 + 摘要 + 来源」。这样后来者只换掉
        一个子项，也一定看得出来。

        消标（``final_proven``）也在这里写，并且绑定 ``commit_id``：
        没有 commit 绑定的消标不认（见 ``_unproven_finals``）。
        """
        if not commit_id:
            return False
        # R18-FIX (R17-EVAL §6-1 第 1 条「闭合读账失败一律不放行」) —
        # 闭合这一步要读账两次：一次为了**幂等**（这一批是不是已经登
        # 记过），一次为了**消标**（哪些标记可以消）。旧实现把这两个
        # 错误都丢掉了（``_error`` 没被用）：读账失败时照样登记、照样
        # 签出绿色终态 —— 「读不到」被当成了「没有历史」
        # （R17-EVAL §3.3 的第三条误放行链）。
        #
        # 现在：**一次**严格读账（登记簿和标记来自同一次读，与 R16 的
        # 「一次一致读账」一致），读不出来就**不登记、不消标、不签绿
        # 色终态**，把这一批停在这里（缺证即停）。
        registry, marks, error = proof if proof is not None else self._source_proof()
        if error:
            try:
                self.ledger.append(
                    "write_rejected",
                    task_id,
                    reason=error,
                    attempt_id=attempt_id,
                    epoch=epoch,
                    commit_id=commit_id,
                    notes=[
                        "the ledger could not be read strictly while the "
                        "commit was closing — the version is not registered "
                        "and no green terminal is signed"
                    ],
                    actor=actor,
                )
            except Exception:
                pass
            return False
        if commit_id in registry.revoked:
            return False
        if "closure_sha256" in version:
            if (self._manifest_version(manifest) != version
                    or self._commit_id(task_id, attempt_id, epoch, version) != commit_id
                    or self._verify_published_bytes(manifest)):
                return False
            rewrites = self._rewrite_marks(manifest)
            for final, entry in manifest.items():
                root = normalise_resource(final)
                for key, mark in marks.items():
                    if key == root or is_under(key, root) or is_under(root, key):
                        if rewrites.get(key, (None,))[0] != mark["mark_seq"]:
                            return False  # a late or unwritten mark blocks registration
        # R16-FIX (R15-EVAL §6-1「提交清单完整持久化后一次生效」) — 登记
        # 分两步，**顺序不能换**：
        #
        # 1. **先**把这一代的**完整清单**（所有 final、所有子项、存在性、
        #    空目录、删除项）随**第一条** ``accepted_version`` 事件一起
        #    落盘 —— 一次落盘。清单落盘之后这一代才算「登记了」；此前的
        #    任何失败都不会留下**半批登记**（半批登记会让下一代看到一半
        #    旧版本、一半没有）。
        # 2. **再**逐子项写 ``accepted_version``（来源、commit、attempt、
        #    epoch）—— 这些是**明细**，登记的载体是第 1 步那一条里的
        #    清单；明细写一半也不会破坏登记。
        #
        # 清单**不另起一种事件名**：账本里事件的名字是别人的契约。
        finals = self._registration_finals(manifest)
        # The generation was written atomically with the first detail. Do
        # not fill a conflicting partial batch under an existing commit id.
        already = {root for root in finals if registry.commit_id(root) == commit_id}
        if already and len(already) != len(finals):
            return False
        generation = {"finals": finals} if finals else None
        # R17-FIX (R16-EVAL §5「账本写放大 27.3 倍」) — 完整清单**只写
        # 一次**：清单随**第一条** ``accepted_version`` 事件落盘，后面的
        # 明细事件不再重复携带它（清单才是权威，明细是冗余的）。
        #
        # 以前每一条明细都抄了一份**完整清单**：一个 100 子项的提交把
        # 账本写成 2,223,000 字节 —— 是父提交（81,400 字节）的 27.3 倍。
        # 现在清单只出现一次，明细只带自己的那一个子项。
        #
        # 清单**必须**在第一条明细里（顺序不能换）：清单落盘之后这一代
        # 才算「登记了」；此前的任何失败都不会留下半批登记。第一条明细
        # 写失败时 ``generation_written`` 仍是假，下一条会补上清单。
        generation_written = False

        def _append_accepted(**fields: Any) -> dict:
            nonlocal generation_written
            payload = dict(fields)
            if not generation_written and generation is not None:
                payload["generation"] = generation
            record = self.ledger.append("accepted_version", task_id, **payload)
            generation_written = True
            return record

        for final, entry in (manifest or {}).items():
            key = normalise_resource(final)
            if not key or key in already:
                continue
            if entry.get("kind") == "dir":
                files = sorted((entry.get("files") or {}).items())
                if not files:
                    # 空目录也是这一代的一部分：登记它（清单里带着
                    # 存在性），否则它没有版本，下一代看不出它被清空过。
                    _append_accepted(
                        final=key,
                        kind="dir",
                        rel="",
                        sha256=None,
                        exists=bool(entry.get("exists", True)),
                        commit_id=commit_id,
                        source="published_commit",
                        attempt_id=attempt_id,
                        epoch=epoch,
                        notes=[
                            "the empty directory resource was accepted by "
                            "this commit"
                        ],
                        actor=actor,
                    )
                    continue
                for rel, sha in files:
                    _append_accepted(
                        final=key,
                        kind="dir_item",
                        rel=str(rel),
                        sha256=sha,
                        exists=True,
                        commit_id=commit_id,
                        source="published_commit",
                        attempt_id=attempt_id,
                        epoch=epoch,
                        notes=[
                            "the child item of the directory resource was "
                            "accepted by this commit"
                        ],
                        actor=actor,
                    )
                continue
            _append_accepted(
                final=key,
                kind="file",
                rel="",
                sha256=entry.get("sha256"),
                exists=bool(entry.get("exists")),
                commit_id=commit_id,
                source="published_commit",
                attempt_id=attempt_id,
                epoch=epoch,
                notes=["the resource was accepted by this commit"],
                actor=actor,
            )
        # Never infer a rewrite from the coverage manifest. This is the
        # same frozen intersection on normal, pending and journal replay.
        for key, (seq, sha) in self._rewrite_marks(manifest).items():
            mark = marks.get(key)
            if not mark or seq != mark.get("mark_seq"):
                continue
            self.ledger.append(
                "final_proven",
                task_id,
                final=key,
                sha256=sha,
                attempt_id=attempt_id,
                epoch=epoch,
                commit_id=commit_id,
                mark_seq=int(mark.get("mark_seq") or 0),
                notes=[
                    "this batch published the bytes of the final target and "
                    "the commit closed — the isolation mark is cleared"
                ],
                actor=actor,
            )
        return True

    @staticmethod
    def _rewrite_marks(manifest: dict) -> dict[str, tuple[int, str | None]]:
        result = {}
        for final, entry in manifest.items():
            for rel, seq in entry.get("closure", {}).get("rewrite_marks", {}).items():
                sha = entry["files"][rel] if rel else entry.get("sha256")
                result[normalise_resource(str(Path(final) / rel))] = (seq, sha)
        return result

    def _record_unproven_finals(
        self,
        task_id: str,
        finals: list[str],
        *,
        reason: str,
        attempt_id: str | None = None,
        epoch: int | None = None,
        actor: str | None = None,
    ) -> None:
        """Mark the live bytes of these finals as **not proven**.

        The next generation may not seed them and may not sign them into
        a manifest; it has to produce the bytes itself (or freeze).
        """
        for final in finals:
            if not final:
                continue
            digest: str | None = None
            try:
                digest = hashlib.sha256(Path(final).read_bytes()).hexdigest()
            except OSError:
                digest = None
            self.ledger.append(
                "final_unproven",
                task_id,
                final=final,
                sha256=digest,
                reason=reason,
                attempt_id=attempt_id,
                epoch=epoch,
                notes=[
                    "the provenance of the live bytes could not be proven — "
                    "they are not a baseline and are not signed into a manifest"
                ],
                actor=actor,
            )

    @staticmethod
    def _direct_final_candidates(
        card: TaskCard,
        write_set: WriteSet,
        isolation: Isolation,
        snapshot: dict[str, dict],
        window: tuple[float, float] | None,
        tolerance_s: float = 2.0,
    ) -> dict[str, dict]:
        """R24-FIX — evidence for a *declared*, attributed direct final write.

        A body that ignores the card rewrite and writes a final target is
        normally an unattributed conflict (or a confirmed violation).  Under
        an explicitly declared high-risk permission the card itself names
        those finals in 【可写路径】, so the write is *authorised*, not an
        unauthorised write.  Attribution still needs more than the timestamp:

        * ``scope=system`` + ``permission=danger-full-access`` explicitly
          declared on the card (permission basis);
        * the final is a **declared** writable path of the write set;
        * the pre-run snapshot of that final is readable (no unknown state);
        * the live bytes differ from the snapshot (the body changed it);
        * a file's staged copy is absent; a directory's staged manifest is
          unchanged (so this really is a direct write);
        * the file's stat credential, or every changed directory item's own
          stat credential, puts the write inside this execution window.

        Directory candidates carry the changed relative paths, their old and
        live digests, and their individual stat records.  The commit endpoint
        compares that complete set with a fresh ``detect_changes`` result under
        the task lock; removals and stale/unreadable children stay unauthorised.

        Nothing here relaxes the isolation: undeclared finals, unreadable
        snapshots, writes outside the window and writes with staged bytes
        still go through the old classification.  The commit endpoint makes
        the final decision under the task lock and never overwrites a final.
        """
        if window is None:
            return {}
        if not (
            card.scope == "system"
            and card.permission == "danger-full-access"
            and card.permission_declared
        ):
            return {}
        candidates: dict[str, dict] = {}
        start, end = float(window[0]) - tolerance_s, float(window[1]) + tolerance_s
        for target in write_set.targets:
            if not target.declared:
                continue
            staged, final = Path(target.staged), Path(target.final)
            entry = snapshot.get(target.final)
            if not isinstance(entry, dict) or entry.get("read_error"):
                continue
            basis = {
                "permission_basis": "declared_high_risk",
                "scope": card.scope,
                "permission": card.permission,
                "permission_declared": bool(card.permission_declared),
                "declared": True,
                "snapshot_readable": True,
                "snapshot_exists": bool(entry.get("exists")),
                "staged": str(staged),
                "window_start": float(window[0]),
                "window_end": float(window[1]),
            }
            if entry.get("kind") == "dir":
                if not final.is_dir():
                    continue
                old = entry.get("manifest")
                if not isinstance(old, dict) or "<unreadable>" in old.values():
                    continue
                excluded = isolation._excluded_for(write_set, target)
                current = isolation._tree_manifest(
                    final, final_root=target.final, excluded=excluded
                )
                if "<unreadable>" in current.values():
                    continue
                # A changed staged tree is a normal isolated deliverable,
                # not evidence that the final delta was a direct write.
                if staged.exists():
                    if not staged.is_dir():
                        continue
                    staged_files = isolation._tree_manifest(
                        staged, final_root=target.final, excluded=excluded
                    )
                    if staged_files != old:
                        continue
                files = {
                    rel: digest
                    for rel, digest in current.items()
                    if old.get(rel) != digest
                }
                removed = [rel for rel in old if rel not in current]
                # Removals have no child stat credential.  Keep them in the
                # old conflict classes instead of borrowing a sibling mtime.
                if not files or removed:
                    continue
                stats = {rel: isolation._stat_fields(final / rel) for rel in files}
                if any(
                    not isinstance(stat, dict) or stat.get("mtime_ns") is None
                    for stat in stats.values()
                ):
                    continue
                # Every changed item must independently be inside the window;
                # the newest child must not lend its timestamp to a stale one.
                if any(
                    not (
                        start
                        <= int(stat["mtime_ns"]) / 1_000_000_000.0
                        <= end
                    )
                    for stat in stats.values()
                ):
                    continue
                candidates[target.final] = dict(
                    basis,
                    target_kind="dir",
                    snapshot_files={rel: old.get(rel) for rel in files},
                    live_files=files,
                    file_stats=stats,
                    mtime_ns=max(int(stat["mtime_ns"]) for stat in stats.values()),
                )
                continue
            if target.scope or not final.is_file():
                continue
            stat = isolation._stat_fields(final)
            if not isinstance(stat, dict) or stat.get("mtime_ns") is None:
                continue
            moment = int(stat["mtime_ns"]) / 1_000_000_000.0
            if not (start <= moment <= end):
                continue
            try:
                digest = hashlib.sha256(final.read_bytes()).hexdigest()
            except OSError:
                continue
            if entry.get("exists") and entry.get("sha256") == digest:
                continue  # no difference — not a direct write of this attempt
            # Stage byte equality is recorded for diagnostics only; author
            # proof is decided exclusively by writer receipts downstream.
            staged_bytes_match = None
            if staged.exists() and staged.is_file():
                try:
                    staged_bytes_match = (
                        hashlib.sha256(staged.read_bytes()).hexdigest() == digest
                    )
                except OSError:
                    staged_bytes_match = None
            candidates[target.final] = dict(
                basis,
                target_kind="file",
                snapshot_sha256=entry.get("sha256"),
                live_sha256=digest,
                stat=stat,
                mtime_ns=stat.get("mtime_ns"),
                staged_bytes_match=staged_bytes_match,
            )
        return candidates

    @staticmethod
    def _body_digests(write_set: WriteSet, seeded: dict[str, str] | None) -> set[str]:
        """The digests this attempt produced in the stage.

        R14-FIX-B (§5-1) — these are the only **positive evidence** that
        a final target was written by this execution body: the bytes on
        the final are the bytes this attempt produced.
        """
        seeded = seeded or {}
        digests: set[str] = set()
        for target in write_set.targets:
            staged = Path(target.staged)
            if not staged.exists():
                continue
            if staged.is_dir():
                for path in sorted(staged.rglob("*")):
                    if not path.is_file():
                        continue
                    rel = str(path.relative_to(staged))
                    # R17-FIX (§1a) — 受管交付范围（缓存和备份不是受管
                    # 文件，它们不是这一批产出的字节）。
                    if not is_managed_rel(rel):
                        continue
                    try:
                        digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    except OSError:
                        continue
                    if seeded.get(f"{target.staged}::{rel}") != digest:
                        digests.add(digest)
                continue
            try:
                digest = hashlib.sha256(staged.read_bytes()).hexdigest()
            except OSError:
                continue
            if seeded.get(target.staged) != digest:
                digests.add(digest)
        return digests

    # ------------------------------------------------------------------
    @staticmethod
    def _observe_targets(
        write_set: WriteSet, manifest: dict[str, dict] | None = None
    ) -> list[dict]:
        """Read the final targets back and compare them with the commit.

        R7-FIX (M4) — the comparison is against the immutable manifest
        captured at publish time (``manifest``), not against the mutable
        staged copy.  A target that disappeared after the publish is a
        mismatch too; the old code reported ``exists=False,
        mismatch=False`` for exactly that case.
        """
        manifest = manifest or {}
        observed: list[dict] = []
        for target in write_set.targets:
            final = Path(target.final)
            expected_entry = manifest.get(target.final)
            excluded = Isolation._excluded_for(write_set, target)
            if expected_entry and expected_entry.get("kind") == "dir":
                current = (
                    Isolation._tree_manifest(
                        final, final_root=target.final, excluded=excluded
                    )
                    if final.is_dir()
                    else {}
                )
                if not final.is_dir():
                    observed.append(
                        {
                            "final": target.final,
                            "exists": False,
                            "mismatch": bool(expected_entry.get("exists", True)),
                        }
                    )
                else:
                    observed.append(
                        {
                            "final": target.final,
                            "exists": True,
                            "files": current,
                            "expected_files": expected_entry.get("files") or {},
                            "mismatch": current
                            != (expected_entry.get("files") or {}),
                        }
                    )
                continue
            try:
                data = final.read_bytes()
                exists = True
            except OSError:
                data = b""
                exists = False
            digest = hashlib.sha256(data).hexdigest() if exists else None
            if expected_entry:
                expected_sha = expected_entry.get("sha256")
                expected_exists = bool(expected_entry.get("exists"))
                mismatch = exists != expected_exists or (
                    expected_exists and digest != expected_sha
                )
            else:
                staged = Path(target.staged)
                try:
                    expected_sha = hashlib.sha256(staged.read_bytes()).hexdigest()
                except OSError:
                    expected_sha = None
                mismatch = bool(
                    expected_sha is not None and (not exists or digest != expected_sha)
                )
            observed.append(
                {
                    "final": target.final,
                    "exists": exists,
                    "sha256": digest,
                    "expected_sha256": expected_sha,
                    "mismatch": mismatch,
                }
            )
        return observed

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
        tick: Callable[[], None] | None = None,
        tick_interval_s: float = 30.0,
        lease_state: dict | None = None,
        isolation: Isolation | None = None,
        write_set: WriteSet | None = None,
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
        if tick is not None and self._runner_takes("tick"):
            kwargs["tick"] = tick
        if self._runner_takes("tick_interval_s"):
            kwargs["tick_interval_s"] = tick_interval_s
        if lease_state is not None and self._runner_takes("lease_state"):
            kwargs["lease_state"] = lease_state
        if isolation is None or write_set is None:
            return self.runner.run(task_text, **kwargs)
        cli = isinstance(self.runner, Runner) and self._runner_takes("write_receipt_fd")
        with isolation.capture_writes(write_set, subprocess_body=cli) as fd:
            if fd is not None:
                kwargs["write_receipt_fd"] = fd
            return self.runner.run(task_text, **kwargs)

    def _live_holder(self, task_id: str | None, moment: datetime) -> dict | None:
        """The attempt that currently holds the task (R4-FIX).

        A refusal of a competing request must never fold the winner into
        a re-dispatchable state.  The holder is the attempt whose lease is
        still alive; when there is none, the refusal is a normal
        ``blocked`` and the task can be dispatched again.
        """
        if not task_id:
            return None
        state = self.ledger.state_of(task_id) or {}
        if state.get("status") not in ("running", "dispatched"):
            return None
        remaining = lease_remaining_s(state, moment)
        if remaining is None or remaining > 0:
            return state
        return None

    def _heartbeat_interval_s(self) -> float:
        """How often the lease of a running attempt is renewed.

        The default is a third of the lease (``max(30, lease_s // 3)``):
        the lease of a 900 s attempt is renewed every 300 s, so it never
        expires while the worker is still running (9652 ran 1108 s
        against a 900 s lease and lost it silently).  The interval is
        never as long as the lease itself — the renewal has to happen
        *before* the deadline.  ``FOREMAN_HEARTBEAT_S`` overrides the
        default (short leases, tests).
        """
        override = self.config.heartbeat_s
        if override:
            return float(override)
        lease = max(1, int(self.config.lease_s))
        return float(max(1, min(max(30, lease // 3), max(1, lease // 2))))

    def _lease_lock_path(self, task_id: str) -> Path:
        """The lock file that serialises the lease renewal of one task."""
        digest = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()[:16]
        lock_dir = str(self.config.guards.lock_dir or "").strip()
        base = Path(lock_dir) if lock_dir else Path(str(self.config.home)) / "locks"
        return base / f"lease-{digest}.lock"

    @contextmanager
    def _lease_lock(self, task_id: str, wait_s: float | None = None):
        """Serialise every state change of one task (``O_EXCL``, like the guards).

        Two planes that work on the same task must not change the state
        of the task at the same time: the second one would read a state
        that the first one is already changing.  The lock is held for the
        few microseconds of the read-modify-write; a lock left behind by
        a crashed plane is removed after a minute.

        R5-FIX: the **same** lock serialises the renewal, the takeover,
        the reclaim and the commit endpoint, so the check of the commit
        endpoint ("is this attempt still allowed to write?") can never
        race with the change of the state it checks.

        Yields:
            ``True`` when the lock was taken (the caller may change the
            state), ``False`` when somebody else holds it right now.
        """
        path = self._lease_lock_path(task_id)
        budget = LEASE_LOCK_WAIT_S if wait_s is None else float(wait_s)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            yield False
            return
        deadline = time.monotonic() + max(0.0, budget)
        token = f"{os.getpid()}-{time.time_ns()}-{id(path)}"
        payload = json.dumps(
            {
                "task_id": task_id,
                "pid": os.getpid(),
                "token": token,
                "at": time.time(),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        while True:
            # R10-FIX (§3.3) — the same atomic lock protocol as the guards:
            # the complete payload is linked into place, never O_EXCL+write.
            if _create_lock_file(path, payload):
                break
            raw = None
            try:
                raw = path.read_bytes()
                age = time.time() - path.stat().st_mtime
            except OSError:
                age = 0.0
            holder_pid = None
            try:
                holder_pid = int(json.loads(raw or b"{}").get("pid"))
            except (TypeError, ValueError, json.JSONDecodeError):
                holder_pid = None
            alive = False
            if holder_pid and holder_pid > 0:
                try:
                    os.kill(holder_pid, 0)
                    alive = True
                except ProcessLookupError:
                    alive = False
                except PermissionError:
                    alive = True
            if age > 60 and not alive:
                # Safe stale takeover: compare-and-remove under the cleanup
                # flock, never a read-then-unlink race.
                _unlink_if_same(path, raw)
                continue
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.02)
        try:
            yield True
        finally:
            # Only remove the lock whose exact payload is still ours.
            _unlink_if_same(path, payload)

    def _lease_authority(
        self,
        task_id: str | None,
        attempt_id: str | None,
        epoch: int | None,
        moment: datetime,
        *,
        action: str = "renew",
        require_live_lease: bool = True,
        snapshot: DecisionSnapshot | None = None,
    ) -> tuple[bool, str, dict]:
        """The **one** conditional update of the lease (R6-FIX · M2).

        Every state change of a running attempt — the renewal, the
        takeover, the cancel, the reclaim, the retry and the commit —
        asks this method first.  It answers one question: *is this
        generation still the one that is allowed to act?*  The three
        facts that decide it are

        * the **owner** — the attempt in the state of the task must still
          be our attempt,
        * the **epoch** — a newer attempt bumps the epoch; the older
          generation is not allowed to act any more,
        * the **expiry** — a lease that ran out belongs to nobody.

        An **unknown** state (no state at all for the task) never grants
        the authority: the caller has to refuse.

        The caller holds the task lock while it calls this method, so the
        check and the write that follows it are one atomic step.

        Args:
            task_id: The task the generation works on.
            attempt_id: The attempt of this generation.
            epoch: The epoch this generation was admitted with.
            moment: The moment the lease is measured at.
            action: The name of the action (only used in the notes).
            require_live_lease: kept for signature compatibility; every
                action now requires a live lease (a lost or expired lease
                can never be revived).

        Returns:
            ``(granted, reason, state)``.
        """
        if not task_id:
            # a card without a task number has no lease and no epoch:
            # nothing can supersede it
            return True, "no_task_id", {}
        # Fold owner, deadline and status from the very view that proved
        # the operations. A second state_of(strict=True) could see a newer,
        # unproven renewal while retaining the earlier receipt evidence.
        if snapshot is None:
            snapshot = self.ledger.decision_snapshot()
        if (
            snapshot.unreadable is not None
            or snapshot.receipt_state == ReceiptState.UNKNOWN
            or snapshot.has_unproven_operation(task_id)
        ):
            return False, "unknown_state", {}
        state = snapshot.state_of(task_id)
        if not state:
            return False, "unknown_state", {}
        if epoch is not None and (type(epoch) is not int or epoch <= 0):
            return False, "epoch_invalid", state
        # Loss is irreversible, including across instances.
        loss = self._lease_loss_status(task_id, epoch)
        if loss is None:
            return False, "unknown_state", state
        if loss:
            return False, "lease_lost", state
        status = str(state.get("status") or "")
        # A proven newer attempt fences the old one even in the interval
        # before dispatch; the successor itself is not yet allowed to act.
        if (epoch is not None and type(state.get("epoch")) is int
                and state["epoch"] > epoch):
            return False, "epoch_moved", state
        # R7-FIX (M2) — only a live attempt state can carry authority.  A
        # missing status, a blocked task or any malformed state is an
        # unknown state and is refused (the old code accepted every state
        # except four names).
        if status not in ("running", "dispatched"):
            if status in ("cancelled", "done"):
                return False, f"task_{status}", state
            if status == "stale":
                return False, "task_stale", state
            return False, "unknown_state", state
        owner = state.get("attempt_id")
        # owner and epoch must both be present and match the contract
        if not owner or not attempt_id:
            return False, "owner_unknown", state
        if owner != attempt_id:
            return False, "not_the_owner", state
        current = state.get("epoch")
        if epoch is None or current is None:
            return False, "epoch_unknown", state
        if type(current) is not int or current <= 0:
            return False, "epoch_invalid", state
        if current != epoch or current < (state.get("attempt_seq") or 0):
            # a newer attempt took over — this generation is old
            return False, "epoch_moved", state
        # R7-FIX (M2) — a missing or corrupt deadline is unknown, and an
        # unknown lease is refused.  ``require_live_lease=False`` is kept
        # for signature compatibility only: every action needs a live
        # lease now.
        raw_expiry = state.get("lease_expires_at")
        if raw_expiry is None or str(raw_expiry).strip() == "":
            return False, "lease_unknown", state
        try:
            expiry = parse_timestamp(str(raw_expiry))
        except OverflowError:  # UTC conversion near the datetime limits
            expiry = None
        if expiry is None:
            return False, "lease_invalid", state
        # Time spent waiting for the lock or reading the proof counts.
        # A supplied later evaluation instant remains a conservative bound.
        if expiry <= moment or expiry <= utcnow():
            return False, "lease_expired", state
        return True, "ok", state

    def _lease_loss_path(self, task_id: str, epoch: int) -> Path:
        """R8 — durable marker of a lost lease, shared by every instance."""
        key = hashlib.sha256(
            f"{task_id}:{int(epoch)}".encode("utf-8")
        ).hexdigest()[:24]
        return Path(self.config.home) / "lease_loss" / f"{key}.json"

    def _lease_is_lost(self, task_id: str | None, epoch: int | None) -> bool:
        """A renewal may proceed only when absence of revocation is known."""
        return self._lease_loss_status(task_id, epoch) is not False

    def _lease_loss_status(self, task_id: str | None, epoch: int | None) -> bool | None:
        """Only a verified loss can authorize an irreversible supersession."""
        if not task_id or epoch is None:
            return False
        key = (str(task_id), int(epoch))
        if key in self._lease_lost:
            return True
        if (str(self.config.home), key[0], key[1]) in _LEASE_LOSS_FALLBACK:
            return True
        path = self._lease_loss_path(key[0], key[1])
        candidates = [path, path.with_name(path.name + ".fallback")]
        unknown = False
        for candidate in candidates:
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError):
                unknown = True
                continue
            if (isinstance(raw, dict) and raw.get("task_id") == key[0]
                    and type(raw.get("epoch")) is int and raw["epoch"] == key[1]):
                return True
            unknown = True
        return None if unknown else False

    def _mark_lease_lost(self, task_id: str | None, epoch: int | None, reason: str) -> bool:
        """Remember the loss of the lease — it can never be taken back.

        R8 — the marker is written under ``${FOREMAN_HOME}/lease_loss``
        atomically, so another Dispatcher instance reading the same home
        sees the revocation too.  R9-FIX (§3.3) — a failed durable write
        is reported (never silently ignored) and falls back to a synced
        direct marker plus an in-process registry.
        """
        if not task_id or epoch is None:
            return True
        key = (str(task_id), int(epoch))
        self._lease_lost[key] = str(reason or "lease_lost")
        _LEASE_LOSS_FALLBACK.add((str(self.config.home), key[0], key[1]))
        path = self._lease_loss_path(key[0], key[1])
        payload = json.dumps(
            {
                "task_id": key[0],
                "epoch": key[1],
                "reason": self._lease_lost[key],
                "ts": iso(utcnow()),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        tmp = path.with_name(
            f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}"
        )
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return True
        except OSError:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            # Fallback: write the marker in place (no atomic replace) and
            # sync it, so sibling instances still observe the revocation.
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fallback = path.with_name(path.name + ".fallback")
                with open(fallback, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                dir_fd = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
                return True
            except OSError:
                return False

    def _renew_lease(
        self,
        task_id: str | None,
        attempt_id: str | None,
        epoch: int | None,
    ) -> bool:
        """Renew the lease of **our** attempt.

        Returns ``False`` when the plane was lost: a newer attempt took
        over (the epoch moved on), or the task was cancelled / closed.
        The caller then stops renewing and the receipt of this attempt is
        discarded instead of closing the task (R4-FIX).

        The renewal is serialised with the lock of the task, so two
        planes can never renew the same lease at the same time; the epoch
        check happens **inside** the lock, so the read and the write are
        one atomic step.
        """
        if not task_id or epoch is None:
            return True
        # R6-FIX (M2) — the loss of the lease is irreversible: a second
        # check can never give the lease back to a generation that lost
        # it (the old code re-read the state on every tick, so a
        # generation that lost the plane could win it back).
        if self._lease_is_lost(task_id, epoch):
            return False
        with self._lease_lock(task_id) as locked:
            if not locked:
                # R5-FIX: somebody else is changing the state of this task
                # right now.  The old code returned ``True`` here ("the
                # lease is fine"), which hid a lost plane: the attempt
                # kept working while another generation had taken over.
                # The renewal is now fail-closed — the attempt stops.
                # A busy lock is a **transient** unknown state, not the
                # loss of the lease: the loss itself is irreversible, the
                # lock contention only stops this renewal.
                return False
            # R6-FIX (M2) — one conditional update for the renewal, the
            # takeover, the cancel, the reclaim and the commit: owner,
            # epoch and expiry are checked the same way everywhere.
            granted, reason, _state = self._lease_authority(
                task_id,
                attempt_id,
                epoch,
                utcnow(),
                action="renew",
                require_live_lease=True,
            )
            if not granted:
                self._revoke_lost_lease(task_id, attempt_id, epoch, reason, _state)
                return False
            self.ledger.append(
                "heartbeat",
                task_id,
                lease_expires_at=iso(utcnow() + timedelta(seconds=self.config.lease_s)),
                lease_s=self.config.lease_s,
                reason="renew",
                attempt_id=attempt_id,
                epoch=epoch,
            )
            return True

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
        epoch: int | None = None,
        isolation: Isolation | None = None,
        write_set: WriteSet | None = None,
    ) -> tuple[RunResult, int, bool]:
        """Run the execution body, retrying with exponential backoff.

        A retry never writes a second ``dispatch`` event: the task stays
        idempotent and the dependency graph counts it once.  Every retry
        writes a ``retry`` event and refreshes the lease.

        R4-FIX: while the worker runs, the lease is renewed (a heartbeat
        every third of the lease), so a task that outlives the lease does
        not get reclaimed under the running worker.  The third element of
        the result tells whether the plane was lost while the worker ran.
        """
        policy = self.retry_policy(agent_name)
        attempts = 0
        result: RunResult | None = None
        lease_lost = False
        #: R5-FIX — the runner reads this flag while it waits and stops
        #: the worker as soon as the plane was lost.
        lease_state: dict[str, bool] = {"lost": False}

        def tick() -> None:
            """Renew the lease — called while the worker is alive."""
            nonlocal lease_lost
            try:
                alive = self._renew_lease(task_id, attempt_id, epoch)
            except Exception as exc:  # pragma: no cover - defensive
                # R6-FIX (M2) — a broken heartbeat is a lost lease, never
                # a healthy attempt: fail closed.
                self._mark_lease_lost(task_id, epoch, f"tick_failed:{exc}")
                alive = False
            if not alive:
                # R7-FIX (M1/M2) — a failed renewal (a busy lock is a
                # transient unknown state) must make the loss sticky: a
                # later renewal must not quietly take the lease back.
                self._mark_lease_lost(task_id, epoch, "renew_refused")
                lease_lost = True
                lease_state["lost"] = True

        tick_interval = self._heartbeat_interval_s()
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
                tick=tick,
                tick_interval_s=tick_interval,
                lease_state=lease_state,
                isolation=isolation,
                write_set=write_set,
            )
            if lease_lost or lease_state.get("lost"):
                # R5-FIX: the plane was lost while the worker ran (a newer
                # attempt took over, the task was cancelled, the lease was
                # taken over).  A **second** execution body must not start:
                # it would work on a task that no longer belongs to this
                # attempt — and it would write into a target that the new
                # generation owns.
                break
            if result.residual_pids:
                # R8 — a process tree that left survivors pollutes the
                # next attempt; residual processes are never retried.
                self.ledger.append(
                    "retry_refused",
                    task_id,
                    reason="process_tree_residual",
                    residual_pids=list(result.residual_pids),
                    attempt_id=attempt_id,
                    epoch=epoch,
                )
                break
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
                epoch=epoch,
                max_attempts=policy.max_attempts,
                delay_s=delay,
                exit_code=result.exit_code,
                agent=agent_name,
                stderr=_tail(result.stderr, 300),
            )
            # R7-FIX (M2) — the backoff may not append a heartbeat behind
            # the authority check.  The lease is renewed through the one
            # conditional update both before and after the sleep; if
            # either renewal is refused the retry never starts.
            if not self._renew_lease(task_id, attempt_id, epoch):
                self._mark_lease_lost(task_id, epoch, "backoff_renew_refused")
                lease_lost = True
                lease_state["lost"] = True
                break
            if delay > 0:
                time.sleep(delay)
            if not self._renew_lease(task_id, attempt_id, epoch):
                self._mark_lease_lost(task_id, epoch, "backoff_renew_refused")
                lease_lost = True
                lease_state["lost"] = True
                break
        assert result is not None  # the loop always runs at least once
        return result, attempts, lease_lost

    # ------------------------------------------------------------------
    @staticmethod
    def _exit_code_accepted(acceptance: Any | None) -> bool:
        """True only when the parsed acceptance explicitly pins exit_code.

        R9-FIX (§3.3) — ``contains=exit_code=0`` is a text criterion, not
        an exit-code criterion; only a successfully evaluated
        ``exit_code`` check may turn a non-zero exit into a pass.
        """
        if acceptance is None or getattr(acceptance, "ok", None) is not True:
            return False
        checks = getattr(acceptance, "checks", None) or []
        for check in checks:
            if not isinstance(check, dict):
                continue
            if str(check.get("name")) == "exit_code" and check.get("ok") is True:
                return True
        return False

    @staticmethod
    def _verdict(
        card: TaskCard,
        result: RunResult,
        acceptance_ok: bool | None,
        acceptance: Any | None = None,
    ) -> str:
        if acceptance_ok is False:
            return "fail"
        if result.exit_code == 0:
            return "pass"
        # a failing exit code is expected only when the parsed acceptance
        # pins it as an explicit criterion
        if Dispatcher._exit_code_accepted(acceptance):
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
        """Refresh the lease of a running task — under the common gate.

        R7-FIX (M2): a manual heartbeat is a state change like every
        other one.  It runs under the task lock and applies the one
        owner/epoch/expiry condition (when the state carries an attempt),
        so a generation whose epoch moved on or whose lease expired can
        not extend its own lease behind the plane's back.
        """
        with self._lease_lock(task_id) as locked:
            if not locked:
                return {
                    "ok": False,
                    "task_id": task_id,
                    "status": None,
                    "reason": "task_lock_busy",
                    "notes": ["the task lock is busy — the lease was not refreshed"],
                }
            snapshot = self.ledger.decision_snapshot()
            if snapshot.unreadable is not None or snapshot.has_unproven_operation(task_id):
                return {"ok": False, "task_id": task_id, "status": None, "reason": "unknown_state"}
            state = snapshot.state_of(task_id)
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
            owner = state.get("attempt_id")
            epoch = state.get("epoch")
            if (owner is None) != (epoch is None):
                return {
                    "ok": False,
                    "task_id": task_id,
                    "status": status,
                    "reason": "owner_unknown",
                    "notes": ["the attempt identity of the state is incomplete"],
                }
            if owner is not None:
                # the state names an attempt: the common gate applies
                moment = now or utcnow()
                try:
                    epoch_int = int(epoch)
                except (TypeError, ValueError):
                    return {
                        "ok": False,
                        "task_id": task_id,
                        "status": status,
                        "reason": "epoch_invalid",
                        "notes": ["the epoch of the state is not an integer"],
                    }
                granted, reason, _ = self._lease_authority(
                    task_id,
                    str(owner),
                    epoch_int,
                    moment,
                    action="heartbeat",
                    require_live_lease=True,
                    snapshot=snapshot,
                )
                if not granted:
                    return {
                        "ok": False,
                        "task_id": task_id,
                        "status": status,
                        "reason": reason,
                        "notes": [f"the lease cannot be refreshed: {reason}"],
                    }
            else:
                # Legacy tasks lack an attempt pair, not a deadline bypass.
                moment = now or utcnow()
                deadline = parse_timestamp(state.get("lease_expires_at"))
                if deadline is None or deadline <= moment or deadline <= utcnow():
                    return {
                        "ok": False, "task_id": task_id, "status": status,
                        "reason": "lease_invalid" if deadline is None else "lease_expired",
                    }
            expiry = iso(moment + timedelta(seconds=self.config.lease_s))
            was_expired = lease_expired(state, moment)
            record = self.ledger.append(
                "heartbeat",
                task_id,
                lease_expires_at=expiry,
                lease_s=self.config.lease_s,
                previous_lease_expires_at=state.get("lease_expires_at"),
                reason="manual",
                attempt_id=owner,
                epoch=epoch,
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
            if remaining is None:
                skipped.append(
                    {
                        "task_id": tid,
                        "status": status,
                        "reason": "lease_unknown",
                        "lease_expires_at": expiry,
                    }
                )
                continue
            if remaining > 0:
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
            if dry_run:
                continue
            # R5-FIX: the reclaim is a state change of the task — it runs
            # under the **same lock** as the renewal, the takeover and the
            # commit endpoint.  The state is re-read inside the lock, so a
            # task that was renewed a moment ago is never marked stale.
            with self._lease_lock(tid, wait_s=0.2) as locked:
                if not locked:
                    marked.pop()
                    skipped.append(
                        {"task_id": tid, "status": status, "reason": "task_lock_busy"}
                    )
                    continue
                current = self.ledger.state_of(tid) or {}
                current_status = current.get("status")
                if current_status not in ("running", "dispatched"):
                    marked.pop()
                    skipped.append(
                        {
                            "task_id": tid,
                            "status": current_status,
                            "reason": "state_moved",
                        }
                    )
                    continue
                # R7-FIX (M2): take the time **inside** the lock (an
                # explicit ``now`` is still honoured for dry-run/tests)
                effective_now = moment if now is not None else utcnow()
                current_remaining = lease_remaining_s(current, effective_now)
                if current_remaining is None:
                    marked.pop()
                    skipped.append(
                        {
                            "task_id": tid,
                            "status": current_status,
                            "reason": "lease_unknown",
                            "lease_expires_at": current.get("lease_expires_at"),
                        }
                    )
                    continue
                if current_remaining > 0:
                    marked.pop()
                    active.append(
                        {
                            "task_id": tid,
                            "status": current_status,
                            "lease_expires_at": current.get("lease_expires_at"),
                            "lease_remaining_s": current_remaining,
                        }
                    )
                    continue
                self.ledger.append(
                    "stale",
                    tid,
                    reason="lease_expired",
                    lease_expires_at=current.get("lease_expires_at"),
                    previous_status=current_status,
                    evaluated_at=iso(effective_now),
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

    def _superseded(
        self, task_id: str | None, epoch: int, *, snapshot: DecisionSnapshot | None = None
    ) -> tuple[bool, str | None]:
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
        if snapshot is None:
            snapshot = self.ledger.decision_snapshot()
        if snapshot.unreadable is not None or snapshot.has_unproven_operation(task_id):
            # The caller must defer, not invent a competing winner.
            raise OSError("ledger_unreadable_at_supersede")
        state = snapshot.state_of(task_id)
        if not state:
            raise OSError("unknown_generation_at_supersede")
        if state.get("status") == "cancelled":
            return True, "cancelled_during_run"
        if state.get("status") == "stale":
            # the task was reclaimed (the lease expired) while this worker
            # was still running — its receipt must not close the task
            return True, "lease_expired_reclaimed"
        current = state.get("epoch")
        try:
            current_int = int(current) if current is not None else None
        except (TypeError, ValueError):
            current_int = None
        if current_int is not None and current_int != int(epoch):
            successor = snapshot.effective_operation(task_id, "attempt") or {}
            if successor.get("epoch") == current_int and successor.get("reason") == "recovered":
                return True, "lease_expired_reclaimed"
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
        """Cancel a task; unknown ids raise ``UnknownTaskError``.

        R7-FIX (M1): the cancel is a state change of the task and runs
        under the same task lock as the renewal and the commit, so it can
        never interleave with an admission check and a publish.
        """
        with self._lease_lock(task_id) as locked:
            if not locked:
                return {
                    "ok": False,
                    "task_id": task_id,
                    "reason": "task_lock_busy",
                    "notes": ["the task lock is busy — nothing was cancelled"],
                }
            record = self.ledger.cancel(task_id, reason)
            return {"ok": True, "task_id": task_id, "event": record}

    def replan(self, task_id: str, reason: str = "", new_task_id: str | None = None) -> dict:
        """Re-plan a task; unknown ids raise ``UnknownTaskError``."""
        record = self.ledger.replan(task_id, reason, new_task_id)
        return {"ok": True, "task_id": task_id, "event": record}

    def ready_tasks(self, snapshot: DecisionSnapshot | None = None) -> list[dict]:
        """Tasks that are not finished but whose dependencies are satisfied now.

        R21-FIX（§7 第 1 条）/ R22-FIX：就绪判定走严格读 —— 账本证据有歧义
        （例如 CR 取消原例）时按“遇歧义即停”处理，返回空列表，绝不据宽松读里
        被吞掉的取消事件把依赖判成满足、把后继放进 ready。

        R22-FIX：状态与依赖判定取自**同一份** ``DecisionSnapshot``（可由调用
        方传入，与 gate/租约/失权/恢复共享），不再对每个依赖各自重读账本，
        堵住 R21-EVAL §4 的检查时间窗。
        """
        snap = snapshot if snapshot is not None else DecisionSnapshot(self.ledger)
        if snap.unreadable is not None:
            return []
        out: list[dict] = []
        for task_id, state in snap.states.items():
            if state.get("status") not in ("dispatched", "blocked", "stale"):
                continue
            missing = [
                dep
                for dep in (state.get("depends_on") or [])
                if not snap.is_dependency_satisfied(dep)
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
