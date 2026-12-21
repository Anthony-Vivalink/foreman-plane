"""Append-only audit ledger (SPEC §3).

One JSON object per line, only ever appended.  Events are folded into a
per-task state so that the gate can ask "is this dependency satisfied?"
without rescanning the whole file.

Since v0.3.0 the ledger also carries the *failure & recovery* events:
``heartbeat`` (lease refresh), ``stale`` (lease expired, task reclaimable),
``checkpoint`` (one step finished) and ``retry`` (one attempt failed and
will be repeated).  Unknown event kinds are ignored by the fold, so an old
reader never crashes on an event written by a newer plane.

Since v0.3.0 (batch B) the ledger also carries the **attempt** dimension:

* every dispatch allocates an ``attempt_id`` and an ``epoch``; both are
  written into the ``dispatch`` event and into the new ``attempt`` event;
* a re-dispatch of the same task id allocates a **new** attempt, so the
  artefacts of two attempts never mix;
* a receipt (``done``) that belongs to a superseded attempt — the task was
  cancelled while it ran, or a newer attempt was started meanwhile — is
  **not** allowed to mark the task as done.  It is counted as a *late
  receipt* instead, which is what makes the "cancelled but the worker came
  back" race observable instead of silently wrong.

A ledger written by 0.2.x has no ``attempt_id`` / ``epoch`` field at all.
Such a task is *legacy*: the fold keeps the exact 0.2.x behaviour (a ``done``
event still wins over a ``cancelled`` one), no attempt is invented, and the
attempt state is reported as *unknown* rather than as a failure.

Event kind contract (the ``event`` field, append-only)::

    dispatch  running  blocked  done  cancelled  replan
    heartbeat stale    checkpoint retry attempt   fail_alert

Step 2b adds ``fail_alert``: one event appended right after a ``done`` whose
verdict is ``fail`` (or whose acceptance went red), with ``task_id``,
``verdict``, ``acceptance_reason``, ``agent``, ``ts`` and a ``dedup_key``.
The dedup key is ``task_id + acceptance_reason``; the same key inside a 24h
window emits only one alert, and the 24h history is read back from this very
ledger.  **A passing acceptance never emits an alert.**  ``fail_alert`` is a
record-only kind (nothing is delivered outside the plane), so like every
other unknown kind it is ignored by the fold — an old reader stays safe on
a ledger written by a newer plane.

Step 3 — idempotency spec written down (no runtime change)
---------------------------------------------------------

The plane does **not** introduce the bypass ledger's ``run_seq``.  That
counter exists only in the bypass ledger's history; the plane's counterpart
is the ``attempt`` / ``epoch`` pair of v0.3.0 (batch B).  One-step
comparison: where the bypass ledger increments ``run_seq`` per run to
attribute a late receipt, the plane increments ``epoch`` per re-dispatch via
:meth:`Ledger.next_attempt_id` (``attempt_id`` = ``{task_id}-aNN``), writes
an ``attempt`` event with ``previous_attempt_id`` and lets
:meth:`Ledger._is_superseded` compare a receipt's epoch with the current
one.  The semantics stay **at-least-once with the idempotency key
``(task_id, attempt_id)``**, never exactly-once.

The state-based duplicate rule is spelled out in
:meth:`Ledger.is_already_dispatched`; ``--force`` bypasses that check but
never resets or reuses an attempt/epoch.

Step 4 — bypass ledger event contract mapping (doc only, no runtime change)
--------------------------------------------------------------------------

**The only ledger is ``home/ledger.jsonl``.**  The bypass ledger
``dsh_task_audit.jsonl`` is an archived, read-only, append-only history: no
rows are deleted, no plane code writes to it, and its ``phase`` values are
mapped onto the plane's ``event`` kinds only as a reading convention — no
new writer and no new event kind is introduced here::

    bypass phase   plane event semantics                          plane event
    -------------  ---------------------------------------------  ------------------
    accepted       our-side sign-off with an evidence pointer;    none (closest:
                   distinct from ``done`` and from a ``green``   ``done`` plus
                   verdict — an amber verdict can be accepted   acceptance evidence)
    rejected       a gate refused the card before dispatch,      ``blocked`` with
                   so no ``dispatch``/``attempt`` is written    ``reason``
    orphaned       the owner died without a terminal event      ``stale`` /
                                                                 ``interrupted``
    snapshot       record-only pre-dispatch rollback point,     none
                   never a state transition in the fold
    fail_alert     one record-only alert after a red ``done``,  ``fail_alert``
                   with ``dedup_key`` and a 24h window

``fail_alert`` is the one kind present on both sides; the other four have no
plane writer.  Reading a bypass row must never turn it into an authoritative
``home/ledger.jsonl`` event — the two ledgers' verdict semantics stay separate.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

# R22-FIX: 写入收据是独立于账本 append 的持久域，使用导入时捕获的原始 fsync，
# 这样账本 append 的 fsync 故障注入（测试 patch 本模块 os.fsync）不会被收据
# 的同步次数污染。
_OS_FSYNC = os.fsync
from pathlib import Path
from typing import Any

from .errors import UnknownTaskError

__all__ = [
    "Ledger",
    "DecisionSnapshot",
    "LedgerUnreadable",
    "TERMINAL_STATUSES",
    "NON_TERMINAL_STATUSES",
    "RECOVERABLE_STATUSES",
    "LEASE_STATUSES",
    "ATTEMPT_STATES",
    "utcnow",
    "iso",
    "parse_timestamp",
    "lease_remaining_s",
    "lease_expired",
    "task_age_s",
    "annotate_state",
    "infer_attempt_state",
    "attempt_id_for",
]

TERMINAL_STATUSES = ("done", "cancelled")
NON_TERMINAL_STATUSES = ("dispatched", "running", "blocked", "refused")

#: v0.3.0 — statuses a task can leave again by dispatching it anew.
#: ``blocked`` never entered the plane (gate refused it), ``stale`` lost its
#: lease, ``refused`` ended in a refused commit (R13-FIX).  All three stay
#: re-dispatchable, otherwise the task graph deadlocks.
RECOVERABLE_STATUSES = ("blocked", "stale", "refused")

#: statuses that hold a lease while the worker is supposed to be alive.
LEASE_STATUSES = ("dispatched", "running")

#: v0.3.0 (batch B) — the three states an unfinished attempt can be in,
#: plus the two terminal ones.  See :func:`infer_attempt_state`.
#:
#: ``still_running``   仍在运行 — the lease is alive, the worker is presumed alive
#: ``interrupted``      已中断   — the lease expired without a terminal event
#: ``outcome_unknown``  结束未知 — a receipt arrived that cannot be attributed
#: ``finished``         已结束   — done / cancelled
#: ``not_started``      未开始   — blocked, the task never entered the plane
ATTEMPT_STATES = (
    "still_running",
    "interrupted",
    "outcome_unknown",
    "finished",
    "not_started",
)


# ----------------------------------------------------------------------
# time helpers — the ledger stores UTC ISO8601 and nothing else
# ----------------------------------------------------------------------
def utcnow() -> datetime:
    """Current time in UTC."""
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    """UTC ISO8601 — the one timestamp format the ledger ever stores."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO8601 timestamp (``Z`` tolerated).  Never raises."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def lease_remaining_s(state: dict | None, now: datetime | None = None) -> float | None:
    """Seconds left on the lease of ``state`` — negative once it expired."""
    if not state:
        return None
    expiry = parse_timestamp(state.get("lease_expires_at"))
    if expiry is None:
        return None
    moment = now or utcnow()
    return round((expiry - moment).total_seconds(), 3)


def lease_expired(state: dict | None, now: datetime | None = None) -> bool:
    """True when the state holds a lease that is already over."""
    remaining = lease_remaining_s(state, now)
    return remaining is not None and remaining <= 0


def task_age_s(state: dict | None, now: datetime | None = None) -> float | None:
    """Seconds since the first event of the task."""
    if not state:
        return None
    first = parse_timestamp(state.get("first_ts"))
    if first is None:
        return None
    moment = now or utcnow()
    return round((moment - first).total_seconds(), 3)


def annotate_state(state: dict, now: datetime | None = None) -> dict:
    """Add the time dependent observability fields to one folded state."""
    state["lease_remaining_s"] = lease_remaining_s(state, now)
    state["age_s"] = task_age_s(state, now)
    state["attempt_state"] = infer_attempt_state(state, now)
    return state


def infer_attempt_state(state: dict | None, now: datetime | None = None) -> str:
    """Classify the state of the current attempt of a task.

    The rules are executable, not heuristic:

    ==================================  ==========================  ==================
    folded status                      extra condition             attempt state
    ==================================  ==========================  ==================
    ``done``                           —                           ``finished``
    ``cancelled``                      no late receipt             ``finished``
    ``cancelled``                      a late receipt arrived      ``outcome_unknown``
    ``blocked``                        —                           ``not_started``
    ``stale``                          —                           ``interrupted``
    ``dispatched`` / ``running``       lease alive                 ``still_running``
    ``dispatched`` / ``running``       lease expired               ``interrupted``
    ``dispatched`` / ``running``       no lease at all (legacy)    ``outcome_unknown``
    anything else                      —                           ``outcome_unknown``
    ==================================  ==========================  ==================

    A legacy task (a 0.2.x ledger without a lease) is therefore reported as
    *unknown* — never as a failure.
    """
    if not state:
        return "outcome_unknown"
    status = state.get("status")
    late = int(state.get("late_receipts") or 0)
    if status == "done":
        return "finished"
    if status == "cancelled":
        # a receipt arrived after the cancel — the outcome of the attempt
        # cannot be decided any more
        return "outcome_unknown" if late else "finished"
    if status == "blocked":
        return "not_started"
    if status == "refused":
        # R13-FIX — the attempt ended without publishing anything; the
        # attempt itself is over, the task is open again.
        return "finished"
    if status == "stale":
        return "interrupted"
    if status in LEASE_STATUSES:
        remaining = lease_remaining_s(state, now)
        if remaining is None:
            # no lease at all: a ledger written before v0.3.0 — the plane
            # cannot tell whether the worker is alive
            return "outcome_unknown"
        return "still_running" if remaining > 0 else "interrupted"
    return "outcome_unknown"


def attempt_id_for(task_id: str | None, seq: int) -> str:
    """Deterministic attempt id of the ``seq``-th attempt of a task.

    The id is path safe on purpose: it is used as a directory name below
    ``<workdir>/attempts/``.
    """
    base = task_id or "task"
    return f"{base}-a{int(seq):02d}"


def _as_int(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


class _LedgerPath(str):
    """The path of a ledger, as a string that also compares to a ``Path``.

    ``LedgerUnreadable.path`` must be usable in both worlds: ``exc.path ==
    str(path)`` and ``exc.path == Path(...)`` are both true.
    """

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, os.PathLike):
            return str(self) == os.fspath(other)
        return str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self) -> int:
        return str.__hash__(self)


class LedgerUnreadable(RuntimeError):
    """The ledger could not be read, or it is not intact (R16-EVAL §4.1).

    The lenient reader swallows every read failure and returns ``[]`` — an
    unreadable ledger is then indistinguishable from an **empty** ledger.
    Upstream code that folds "which bytes have been proven" sees "no
    history" and treats the live bytes as a fresh baseline: unproven bytes
    get signed in and a batch passes.

    The strict reader therefore distinguishes three states at the read
    boundary:

    ==========================================  =====================
    state                                      strict reader
    ==========================================  =====================
    **empty** — the file does not exist         ``[]`` (never an error)
    **unreadable** — ``OSError`` / bad UTF-8   :class:`LedgerUnreadable`
    **corrupt** — a malformed line             :class:`LedgerUnreadable`
    ==========================================  =====================

    Attributes:

    ``path``
        the ledger that could not be read.
    ``reason``
        ``"unreadable"`` (the read itself failed) or ``"corrupt"`` (the
        bytes were read but a line is not a JSON object).
    """

    def __init__(self, path: Any, reason: str = "unreadable", detail: str = "") -> None:
        self.path = _LedgerPath(path)
        self.reason = str(reason)
        self.detail = str(detail or "")
        message = f"ledger {self.path} is {self.reason}"
        if self.detail:
            message = f"{message}: {self.detail}"
        self.message = message
        super().__init__(message)


class LedgerRepairError(LedgerUnreadable):
    """R19-FIX: the open tail could not be safely repaired at append time.

    The append is **refused**: the bad tail is deliberately left in the
    ledger so the next strict read surfaces it (never sign green), and no
    valid prefix is ever rewritten.  Carrying ``reason="repair_failed"``
    keeps it inside the strict-reader error family.
    """

    def __init__(self, path: Any, detail: str = "") -> None:
        super().__init__(path, reason="repair_failed", detail=detail)


class WriteOutcome:
    """R20-FIX（R19-EVAL §6 第 1 条）：账本写入的三态。

    ``NOT_WRITTEN``      没有任何字节落到账本；
    ``WRITTEN_PENDING``  字节已可见但 fsync 未证明持久化 —— 调用方必须
                         核实，不能当成“没写”也不能当成“已提交”；
    ``PERSISTED``        写入与 fsync 都成功。
    """

    INTENDED = "intended"
    NOT_WRITTEN = "not_written"
    WRITTEN_PENDING = "written_pending_verify"
    PERSISTED = "persisted"


class ReceiptState:
    """R23-FIX（§7 第 1 条）—— 显式区分「旧账迁移」与「未知」。

    ``LEGACY``  : 没有收据文件且账上没有任何 ``op_id`` —— R22 之前的旧账，
                  终态可按迁移视为已证（不凭空制造未知，也不凭空签绿）。
    ``OK``      : 收据文件可读且结构合法；每个终态仍要按操作键逐项核证。
    ``UNKNOWN`` : 收据坏（坏 JSON / 非法 UTF-8 / 元素类型错）、缺（新格式
                  账却没有收据）、或写失败 —— **不得当已证**，一律挂起。

    ``ABSENT`` 是 ``_load_receipts`` 的内部中间态，须结合事件里的 ``op_id``
    才能判成 LEGACY 或 UNKNOWN，不得直接外泄。
    """

    OK = "receipts_ok"
    LEGACY = "legacy_migration"
    UNKNOWN = "unknown"
    ABSENT = "receipts_absent"
    # R24-FIX（§7 第 1 条）：旧账迁移界线在收据域里显式记一条 marker，
    # 界前的无 op_id 事件按迁移视为已证，界后的操作必须逐 op_id 取证。
    MIGRATION_EVENT = "receipt_migration"
    MIGRATION_OUTCOME = "migration_boundary"


class Ledger:
    """Append-only JSONL ledger."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.last_write_outcome: str = WriteOutcome.NOT_WRITTEN
        # R21-FIX（§7 第 1 条）：按 (操作 ID, 写入阶段) 记录可恢复结果。
        # fsync 未证明的终态写（部分写）保守按“待核实”留存，不因字节可见
        # 就放行依赖。成功持久化同一操作时清除该待核实项。
        self._unverified: set[tuple[str, str]] = set()
        self._op_seq = 0

    # ------------------------------------------------------------------
    # R22-FIX（§7 第 1 条）：可恢复写入收据（跨实例持久）
    # ------------------------------------------------------------------
    def _receipt_path(self) -> Path:
        """按 (操作 ID, 任务, 代次, commit, 阶段) 持久记录的可恢复写入收据。"""
        return self.path.with_name(self.path.name + ".receipts.json")

    @staticmethod
    def _receipt_key(entry: dict) -> tuple:
        """主账事件与收据共用的可校验版本键（不含 ``last_event``）。

        R24-FIX（§7 第 1 条）：``op_id`` 进键，与任务 / 事件 / 代次 /
        commit / 阶段**精确绑定**一次写。旧实现的六元键不含 op_id，同键
        另一次写会覆盖前一次写的收据，让「未证 pass → 已证 fail」交错时
        拿后一次操作的证明给前一次操作借证。
        """
        return (
            str(entry.get("op_id") or ""),
            str(entry.get("task_id") or ""),
            str(entry.get("event") or ""),
            str(entry.get("attempt_id") or ""),
            entry.get("epoch"),
            str(entry.get("commit_id") or ""),
            str(entry.get("stage") or "append"),
        )

    @classmethod
    def _operation_key(cls, entry: dict) -> tuple:
        """一次「操作」的六元身份（不含 op_id）——重试替代关系的分组键。"""
        return cls._receipt_key(entry)[1:]

    @staticmethod
    def _operation_head(entry: dict) -> tuple:
        """粗查询用的 (任务, 事件, attempt, epoch) 前缀，不是取证键。"""
        return (
            str(entry.get("task_id") or ""),
            str(entry.get("event") or ""),
            str(entry.get("attempt_id") or ""),
            entry.get("epoch"),
        )

    def _sync_anchor_path(self) -> Path:
        """R24-FIX：结果收据目录同步的耐久证明锚点。"""
        return self.path.with_name(self._receipt_path().name + ".synced")

    def _anchor_matches(self, raw: bytes) -> bool:
        """收据字节必须有「文件 fsync + 目录 fsync 均成功」的锚点才算已知。"""
        try:
            anchor = json.loads(self._sync_anchor_path().read_bytes().decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return False
        return (
            isinstance(anchor, dict)
            and anchor.get("sha256") == hashlib.sha256(raw).hexdigest()
        )

    def _load_receipts(self) -> tuple[list[dict], str]:
        """读收据并返回 ``(收据, 状态)``；坏/缺/类型错一律显式标 UNKNOWN。"""
        path = self._receipt_path()
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return [], ReceiptState.ABSENT
        except OSError:
            return [], ReceiptState.UNKNOWN
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return [], ReceiptState.UNKNOWN
        if not isinstance(payload, list):
            return [], ReceiptState.UNKNOWN
        receipts = [r for r in payload if isinstance(r, dict)]
        # R22-EVAL §4：合法 JSON `[null]` 会让 gate / append 抛 AttributeError；
        # 有非 dict 元素即整份判 UNKNOWN（未知不得当已证）。
        if len(receipts) != len(payload):
            return receipts, ReceiptState.UNKNOWN
        # R24-FIX（§7 第 1 条）：结果目录同步属于可恢复证明的一部分。
        # 锚点不匹配说明最后一次收据写没有证明「目录项已耐久」，新实例
        # 不得据此放行（§3.1 收据目录同步失败后判决分裂）。旧格式收据域
        # （全无 op_id）按迁移界线处理，不凭空制造未知。
        if not self._anchor_matches(raw):
            if any(r.get("op_id") for r in receipts):
                return receipts, ReceiptState.UNKNOWN
            return receipts, ReceiptState.LEGACY
        return receipts, ReceiptState.OK

    def _read_receipts(self) -> list[dict]:
        return self._load_receipts()[0]

    def receipt_state(self, events: list[dict] | None = None) -> str:
        """当前收据域的状态：LEGACY / OK / UNKNOWN（见 :class:`ReceiptState`）。"""
        _receipts, state = self._load_receipts()
        if state != ReceiptState.ABSENT:
            return state
        if events is None:
            try:
                events = self.events(strict=True)
            except Exception:
                return ReceiptState.UNKNOWN
        # 新格式账（事件带 op_id）却没有收据 = 收据缺失 = 未知；
        # 只有完全没有 op_id 的旧账才按「旧账迁移」处理。
        if any(e.get("op_id") for e in events):
            return ReceiptState.UNKNOWN
        return ReceiptState.LEGACY

    def _new_op_id(self, task_id: str | None, event: str, fields: dict) -> str:
        """主账操作与收据共用的操作 ID（写前生成，随事件一起落账）。"""
        self._op_seq += 1
        material = json.dumps(
            [task_id, event, fields, os.getpid(), time.time_ns(), self._op_seq],
            ensure_ascii=False, sort_keys=True, default=str,
        ).encode("utf-8")
        return f"{os.getpid()}-{time.time_ns()}-{self._op_seq}-{hashlib.sha256(material).hexdigest()[:16]}"

    def _write_durable(self, path: Path, data: bytes) -> None:
        """文件 fsync → 原子替换 → 目录 fsync，三步全成功才算耐久。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            with open(tmp, "wb") as stream:
                stream.write(data)
                stream.flush()
                _OS_FSYNC(stream.fileno())
            os.replace(tmp, path)
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                _OS_FSYNC(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _write_receipts(self, receipts: list[dict]) -> None:
        """R24-FIX：只有收据与其目录同步锚点都耐久，整次写才算成功。

        锚点在收据的目录 fsync **之后**再写；若期间任一步失败，锚点仍是
        上一版收据的摘要，新实例读到当前收据会判 UNKNOWN 而一致拒绝，
        不会出现「本实例拒绝、新实例放行」的分裂（§3.1）。
        """
        path = self._receipt_path()
        data = json.dumps(receipts, ensure_ascii=False, sort_keys=True).encode("utf-8")
        try:
            previous: bytes | None = path.read_bytes()
        except OSError:
            previous = None
        anchor = json.dumps(
            {"sha256": hashlib.sha256(data).hexdigest(), "ts": iso(utcnow())},
            ensure_ascii=False, sort_keys=True,
        ).encode("utf-8")
        try:
            self._write_durable(path, data)
            self._write_durable(self._sync_anchor_path(), anchor)
        except OSError:
            # os.replace 可能已经让新收据可见，但目录同步没证明。把**上一版**
            # 收据与它的锚点耐久写回，收据域回到已知状态：既不留下
            # 「锚点不匹配的未知表」（会卡死后续重试），也不允许未知表被
            # 一次无关写空表覆盖。恢复写失败则继续抛出，调用方一律挂起。
            if previous is not None:
                old_anchor = json.dumps(
                    {"sha256": hashlib.sha256(previous).hexdigest(), "ts": iso(utcnow())},
                    ensure_ascii=False, sort_keys=True,
                ).encode("utf-8")
                try:
                    self._write_durable(path, previous)
                    self._write_durable(self._sync_anchor_path(), old_anchor)
                except OSError:
                    pass
            raise

    def _receipt_entry(
        self, op_id: str, task_id: str | None, event: str, fields: dict,
        outcome: str, stage: str,
    ) -> dict:
        return {
            "op_id": op_id,
            "task_id": task_id,
            "event": event,
            "attempt_id": fields.get("attempt_id"),
            "epoch": fields.get("epoch"),
            "commit_id": fields.get("commit_id"),
            "stage": stage,
            "outcome": outcome,
            "ts": iso(utcnow()),
        }

    def _store_receipt(self, entry: dict) -> bool:
        """R24-FIX：精确按 op_id 存证，显式记录重试替代与迁移界线。

        * **未知表不得空表覆盖**：``_load_receipts`` 判 UNKNOWN（坏 JSON /
          非法 UTF-8 / 目录同步锚点不匹配）时直接拒写，不许由一次无关
          note 把未知表刷成只含 note 的 OK 表（§3.3）。
        * **重试替代关系**：同一 (任务, 事件, 代次, commit, 阶段) 的旧
          op_id 被新 op_id 取代时，旧条记 ``superseded_by_op_id``，新条记
          ``replaces_op_id``；被取代的失败写不再算未证，合法重试成功后
          不要求每条历史写都有独立成功证明（§3.2 末尾）。
        * **旧账迁移界线**：收据域首次建立时，把当时主账上无 op_id 的
          事件数记成一条 marker，界前按迁移视为已证，界后逐 op_id 取证。
        """
        receipts, state = self._load_receipts()
        if state == ReceiptState.UNKNOWN:
            return False
        key = self._receipt_key(entry)
        op_id = entry.get("op_id")
        op_key = self._operation_key(entry)
        if not any(
            r.get("event") == ReceiptState.MIGRATION_EVENT for r in receipts
        ):
            try:
                legacy = len([e for e in self.events() if not e.get("op_id")])
            except Exception:
                return False
            receipts.append({
                "op_id": "",
                "task_id": "",
                "event": ReceiptState.MIGRATION_EVENT,
                "outcome": ReceiptState.MIGRATION_OUTCOME,
                "stage": "append",
                "legacy_event_count": legacy,
                "ts": iso(utcnow()),
            })
        replaced = [
            r for r in receipts
            if self._operation_key(r) == op_key and r.get("op_id") != op_id
        ]
        kept: list[dict] = []
        for r in receipts:
            if self._receipt_key(r) == key:
                continue  # 同一 op_id 的意图 → 结果收束
            if self._operation_key(r) == op_key and r.get("op_id") != op_id:
                r = dict(r)
                r["superseded_by_op_id"] = op_id
                r["superseded_reason"] = "retry_replaces_operation"
            kept.append(r)
        stored = dict(entry)
        if replaced:
            stored["replaces_op_id"] = replaced[-1].get("op_id")
            stored["retry_of_op_ids"] = [r.get("op_id") for r in replaced]
        kept.append(stored)
        try:
            self._write_receipts(kept)
        except OSError:
            return False
        return True

    def record_write_intent(
        self, task_id: str | None, event: str, fields: dict,
        stage: str = "append",
    ) -> str | None:
        """R23-FIX：**写前记录意图**，返回主账事件要携带的 ``op_id``。

        意图先于主账落盘，且带任务 / 代次 / commit / 阶段。若意图都写不
        下来（收据域不可写），返回 None —— 调用方不得继续写主账，否则会
        造出一个永远无法证明的终态。
        """
        op_id = self._new_op_id(task_id, event, fields)
        entry = self._receipt_entry(
            op_id, task_id, event, fields, WriteOutcome.INTENDED, stage
        )
        return op_id if self._store_receipt(entry) else None

    def record_write_outcome(
        self, op_id: str, task_id: str | None, event: str, fields: dict,
        outcome: str, stage: str = "append",
    ) -> bool:
        """R23-FIX：按 op_id / 任务 / 代次 / commit / 阶段收束一次写入的结果。

        只有 ``persisted`` 代表 fsync 已证明；``intended`` / ``not_written`` /
        ``written_pending`` 都不是证明。返回收据是否写成功。
        """
        entry = self._receipt_entry(
            op_id, task_id, event, fields, outcome, stage
        )
        return self._store_receipt(entry)

    def write_is_proven(
        self, task_id: str, event: str, attempt_id: str | None = None,
        epoch: int | None = None, commit_id: str | None = None,
        op_id: str | None = None,
    ) -> bool:
        """R23-FIX：该终态写是否被证明持久化（fsync 成功，跨实例可读）。

        * 收据域为 UNKNOWN（坏/缺/写失败）→ 一律 False，未知不得当已证；
        * 旧账迁移（LEGACY）且账上确有该终态事件 → 按迁移视为已证；
        * 收据 OK → 必须有 ``persisted`` 收据，且按 (任务, 事件, 代次,
          commit, 阶段) 关联到有效终态，不依赖 ``last_event``；
        * 同一操作键出现**多个不同 commit** 的收据时（R22-EVAL §4.1
          「重放借别的提交清 pending」），必须精确匹配 ``commit_id``，
          不许拿别的提交的持久化收据借证。
        """
        receipts, loaded = self._load_receipts()
        if loaded == ReceiptState.UNKNOWN:
            return False
        key_head = self._operation_head({
            "task_id": task_id, "event": event,
            "attempt_id": attempt_id, "epoch": epoch,
        })
        if loaded == ReceiptState.ABSENT:
            try:
                events = self.events(strict=True)
            except Exception:
                return False
            if any(e.get("op_id") for e in events):
                return False  # 新格式账缺收据 = 未知
            return any(
                e.get("event") == event
                and str(e.get("attempt_id") or "") == str(attempt_id or "")
                and e.get("epoch") == epoch
                for e in events
            )
        candidates = [
            r for r in receipts
            if self._operation_head(r) == key_head
            and self._receipt_key(r)[6] == "append"
            and (op_id is None or r.get("op_id") == op_id)
        ]
        # R23-FIX：候选里出现多个不同 commit 时精确匹配，不许借别的提交。
        # 单候选的错配契约仍属恢复重放支路（§4.2 / §7 第 2 条）：既有
        # test_r22_unified_admission.py:255–284 依赖它，边界禁止改既有测试
        # 期望；放行侧的精确绑定由 DecisionSnapshot 的全键完成。
        if commit_id is not None and len({str(r.get("commit_id") or "") for r in candidates}) > 1:
            candidates = [
                r for r in candidates
                if str(r.get("commit_id") or "") == str(commit_id)
            ]
        if op_id is not None:
            candidates = [r for r in candidates if r.get("op_id") == op_id]
        return any(r.get("outcome") == WriteOutcome.PERSISTED for r in candidates)

    # ------------------------------------------------------------------
    # writing
    # ------------------------------------------------------------------
    def append(self, event: str, task_id: str | None = None, **fields: Any) -> dict:
        """Append one event and return the stored record."""
        actor = fields.pop("actor", None) or os.environ.get("FOREMAN_ACTOR") or "foreman"
        detail = {key: value for key, value in fields.items()}
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "task_id": task_id,
            "actor": actor,
        }
        record.update(detail)
        # R7-FIX (M2): a lease event that carries ``lease_s`` but no explicit
        # deadline gets its deadline derived from the event timestamp, so the
        # folded state never has a lease whose expiry is unknown.
        if (
            event in ("attempt", "dispatch", "running", "heartbeat", "retry", "stale")
            and not record.get("lease_expires_at")
            and record.get("lease_s") is not None
        ):
            base = parse_timestamp(record.get("ts")) or utcnow()
            try:
                expiry = (base + timedelta(seconds=float(record["lease_s"]))).isoformat()
                record["lease_expires_at"] = expiry
                detail["lease_expires_at"] = expiry
            except (TypeError, ValueError):
                pass
        record["detail"] = detail
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        # R19-FIX (R18-EVAL §7 第 1 条) —
        # 读尾 → 分类 → 隔离 → 追加，四步在**同一把跨写者锁**内完成。
        # 两个写者不能各自读到同一条无 LF 的尾巴后都去修、也不能把新
        # 记录粘到对方半写的尾巴上。锁由内核 flock 持有，进程崩溃自动
        # 释放，不会把账本冻死。
        with self._writer_lock():
            self._isolate_open_tail()
            # R23-FIX（§7 第 1 条）：写前记录意图，主账那一行与收据共用
            # 同一个 op_id 与 (任务/代次/commit/阶段) 键。意图写不下来就
            # 不碰主账 —— 不能造出没有收据、永远无法证明的终态。
            op_id = self.record_write_intent(task_id, event, fields)
            if op_id is None:
                self.last_write_outcome = WriteOutcome.NOT_WRITTEN
                raise LedgerRepairError(
                    self.path, "write intent could not be persisted"
                )
            record["op_id"] = op_id
            detail["op_id"] = op_id
            line = json.dumps(record, ensure_ascii=False) + "\n"
            outcome = WriteOutcome.NOT_WRITTEN
            try:
                with open(self.path, "a", encoding="utf-8") as handle:
                    handle.write(line)
                    outcome = WriteOutcome.WRITTEN_PENDING
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                # R20-FIX/R23-FIX: 字节可能已可见但未证明持久化 → 已写待
                # 核实；把同一 op_id 的意图收束为 NOT_WRITTEN /
                # WRITTEN_PENDING（都不是证明），再转 strict-read 错误族。
                self.last_write_outcome = outcome
                self.record_write_outcome(
                    op_id, task_id, event, fields, outcome
                )
                if task_id:
                    self._unverified.add((task_id, event))
                raise LedgerRepairError(
                    self.path, f"append not verified: {exc}"
                ) from exc
            # 主账 fsync 成功还要把收据收束成 persisted；收据写失败 = 未知，
            # 不得放行（R22-EVAL §4 的「收据 _OS_FSYNC 也失败」反例）。
            if not self.record_write_outcome(
                op_id, task_id, event, fields, WriteOutcome.PERSISTED
            ):
                self.last_write_outcome = WriteOutcome.WRITTEN_PENDING
                if task_id:
                    self._unverified.add((task_id, event))
                raise LedgerRepairError(
                    self.path, "receipt could not be persisted"
                )
            self.last_write_outcome = WriteOutcome.PERSISTED
            if task_id:
                self._unverified.discard((task_id, event))
        return record

    # ------------------------------------------------------------------
    # repairing a half written tail (R18-FIX)
    # ------------------------------------------------------------------
    def quarantine_path(self) -> Path:
        """The sidecar that keeps the isolated half written tails."""
        return self.path.with_name(self.path.name + ".quarantine")

    def _lock_path(self) -> Path:
        """R19-FIX: the per-ledger cross-writer lock file."""
        return self.path.with_name(self.path.name + ".lock")

    @staticmethod
    def _tail_boundary(data: bytes) -> tuple[bytes, bytes]:
        """R20-FIX: JSONL 行界只有 LF 一个字节，读写共用。

        R19 的写侧按原始字节最后一个 ``\\n`` 切，读侧却用 ``read_text``
        （通用换行）再 ``split("\\n")``；``\\r`` 等分隔在两侧解释不同，
        写侧会把读侧已承认的证据整段隔离掉。统一成字节边界。
        """
        cut = data.rfind(b"\n")
        if cut < 0:
            return b"", data
        return data[: cut + 1], data[cut + 1 :]

    # JSON 本身只认这四个空白字符；NBSP/U+00A0/BOM 等不是 JSON 空白。
    _JSON_WS = " \t\n\r"
    # ``str.splitlines`` 认、但 JSONL 不认的替代行界。若其中一个把文本切成
    # 另一条合法记录，严格读与宽松读对“存在哪些证据”看法不一致。
    _ALT_SEPARATORS = ("\r", "\v", "\f", "\x85", "\u2028", "\u2029")

    @classmethod
    def _classify_text(
        cls, text: str, *, max_len: int | None = None
    ) -> tuple[str, dict | None]:
        """R21-FIX（§7 第 1 条）/ R22-FIX：读写**共用的一次解析**，返回 ``(kind, record)``。

        ``kind`` 取值：

        * ``complete`` —— 恰好一个 JSON 对象（``record`` 为该 dict）；
        * ``syntax``   —— 无歧义的语法错（可证明是**纯残片**，才隔离）；
        * ``overlimit``—— 解析资源超限（深层嵌套 / 整数 4300 位上限），
          **保留并挂起**，绝不隔离；
        * ``ambiguous``—— 证据有歧义：非 JSON 空白边界（NBSP 等）或替代
          行界（CR/VT/FF/NEL/U+2028/U+2029）。**保留并挂起**；
        * ``bad``      —— 空文本 / 不是 JSON 对象。

        R22-FIX（R21-EVAL §3 新回归）—— 长度限制只用于**开尾**（``max_len``
        由 ``_classify_tail`` / 读侧开尾预检传入）。一条**已带终止 LF 的合法
        长行**（例如 525000 字符的 cancel reason）必须被 ``json.loads`` 当作
        ``complete`` 读回，不能因旧开尾的 2²⁰ 上限被判成 ``overlimit`` 后在
        宽松读里跳过、退回 done，让依赖/gate 误放行。写端没有对称的长度限制，
        读端也不应当把本版自己写出的合法长行当成残片。

        R22-FIX（R21-EVAL §3 复合歧义）—— 只要解析失败且文本里出现任一替代
        行界，就判 ``ambiguous``（保留挂起）。旧实现只在“切出的碎片恰好是
        另一条完整对象”时才判歧义，于是“对象内 CR 空白 + 对象后 CR + {”被
        按每个 CR 全切、碎片都不完整 → 判 ``syntax`` → 隔离合法取消。按 §7
        第 1 条“无法证明是纯残片就保留并挂起”，这里一律保守判歧义。

        不对整串用 ``str.strip()``（会吞掉 NBSP），不在 JSON 解析器之外数
        括号（合法字符串值里可以含 U+2028 或 4096 个 ``[``）。
        """
        if not text.strip():
            return "bad", None
        if max_len is not None and len(text) > max_len:
            return "overlimit", None
        try:
            obj = json.loads(text)
        except RecursionError:
            return "overlimit", None
        except ValueError as exc:
            message = str(exc).lower()
            if "exceeds the limit" in message or "integer string conversion" in message:
                # Python 3.10.12 的整数转换上限（4300 位）是资源超限，不是语法错。
                # 注意不能只匹配 "limit" —— "delimiter" 里也有这个词。
                return "overlimit", None
            # 非 JSON 空白包在一条完整对象外：str.strip() 会承认、写方会隔离。
            # 比较“默认 strip（吃掉 NBSP）”与“只剥 JSON 空白”的结果。
            if text.strip() != text.strip(cls._JSON_WS):
                return "ambiguous", None
            # 解析失败 + 任一替代行界 = 行界归属分歧 → 保留挂起（无法证明纯残片）。
            for sep in cls._ALT_SEPARATORS:
                if sep in text:
                    return "ambiguous", None
            return "syntax", None
        return ("complete", obj) if isinstance(obj, dict) else ("bad", None)

    @staticmethod
    def _is_object_literal(text: str) -> bool:
        """True iff ``text`` parses as a single JSON object (no side effects)."""
        try:
            return isinstance(json.loads(text), dict)
        except (ValueError, RecursionError):
            return False

    @classmethod
    def _classify_bytes(
        cls, data: bytes, *, max_len: int | None = None
    ) -> tuple[str, dict | None]:
        """Byte 入口：先按 UTF-8 解码，再走唯一的 ``_classify_text``。"""
        if not data.strip():
            return "bad", None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return "bad", None
        return cls._classify_text(text, max_len=max_len)

    @staticmethod
    def _classify_tail(tail: bytes) -> str:
        """R21-FIX: 写侧的尾部分类直接复用读侧的 ``_classify_text``。

        R22-FIX：只有**开尾**才带 2²⁰ 上限（防半写巨尾）；合法长行带终止
        LF、不经过这里，走完整解析。超限尾按 ``overlimit`` 保留挂起。
        """
        kind, _record = Ledger._classify_bytes(tail, max_len=(1 << 20))
        return kind

    def _view_version(self) -> tuple:
        """R24-FIX：主账、收据、同步锚点与锁文件的共同读版本指纹。"""
        out: list = []
        for path in (self.path, self._receipt_path(), self._sync_anchor_path(), self._lock_path()):
            try:
                st = path.stat()
                out.append((st.st_size, st.st_mtime_ns, st.st_ino))
            except FileNotFoundError:
                out.append(None)
            except OSError:
                out.append(("error",))
        return tuple(out)

    @contextmanager
    def _reader_lock(self):
        """共享、非阻塞的读锁；写者持锁时退回「变更则重取」的版本循环。

        写者锁是同一把 flock 的 LOCK_EX。同一进程在 fsync 钩子内构造快照
        时不能阻塞等 LOCK_SH，因此用 LOCK_NB：拿不到就由 :meth:`read_view`
        靠版本指纹重取，绝不死锁。
        """
        path = self._lock_path()
        try:
            handle = open(path, "a+b")
        except OSError:
            yield False
            return
        acquired = False
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                pass
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            handle.close()

    def read_view(self, strict: bool = True) -> tuple[list[dict], list[dict], str, tuple]:
        """R24-FIX（§7 第 1 条）：主账与收据在**同一读版本/读锁**下取一次。

        返回 ``(events, receipts, loaded, version)``。版本指纹在前后各取
        一次，变更则重取；持续变更（或严格读失败）抛 :class:`LedgerUnreadable`，
        由 :class:`DecisionSnapshot` fail-closed。这堵住「先折叠 pass、后
        加载被另一次写替换的收据」的 §3.2 交错。
        """
        with self._reader_lock() as _locked:
            for _attempt in range(5):
                before = self._view_version()
                events = self.events(strict=strict)
                receipts, loaded = self._load_receipts()
                if self._view_version() == before:
                    return events, receipts, loaded, before
        raise LedgerUnreadable(
            self.path, "unreadable",
            "decision view version changed while reading ledger and receipts",
        )

    @contextmanager
    def _writer_lock(self):
        """R19-FIX: an exclusive OS lock spanning the whole append sequence.

        ``flock`` is owned by the kernel and released automatically when a
        process dies, so a crashed writer never freezes the ledger.  Every
        writer of this ledger — any process, any thread — serialises here,
        so no two writers can both classify the same open tail, and no new
        record can be glued to a half written line.
        """
        path = self._lock_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, "a+b")
        except OSError as exc:
            # R20-FIX: 锁文件创建/打开失败**一律在触账前拒绝**。R19 在这里
            # ``yield``（无锁继续），慢写者用过期 head_len 截尾会删掉另一
            # 写者已经成功返回的记录（R19-EVAL §3）。拒绝用 strict-read
            # 错误族，让上层挂起而不是把账本当可写。
            raise LedgerRepairError(self.path, f"cannot open lock file: {exc}") from exc
        try:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                raise LedgerRepairError(self.path, f"cannot acquire lock: {exc}") from exc
            try:
                yield
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    # R20-FIX: 解锁失败不把已提交的 append 变成调用方可见
                    # 的错误 —— 关闭 fd 时内核会释放 flock。
                    pass
        finally:
            handle.close()

    def _isolate_open_tail(self) -> str | None:
        """Classify the open tail and repair it, under the caller's lock.

        A ledger whose last line has **no** newline is the tail of an
        interrupted append.  There are two very different cases, and they
        must not be confused (R18-EVAL §4 regression A):

        * the tail is a **complete JSON object** that merely lost its
          trailing LF — this is a valid record (e.g. a ``final_unproven``
          marker).  It is **kept**: the missing LF is restored, never
          quarantined or discarded.
        * the tail is genuinely **bad** (truncated JSON, valid JSON that is
          not an object, or whitespace only) — it is quarantined to the
          sidecar; only after that sidecar has been fsynced is the tail
          removed from the ledger.

        Truncation uses ``r+b`` + ``truncate()`` and **never** ``wb``: the
        valid prefix is never rewritten, so a failed write cannot erase
        already-effective history.  Any repair failure raises
        :class:`LedgerRepairError` — the append is refused and the bad tail
        stays visible to a strict read (never sign green, never lose data).

        Returns the quarantine path when a bad tail was isolated, ``None``
        when there was nothing to repair or the LF of a complete record was
        restored.
        """
        try:
            if not self.path.exists() or self.path.stat().st_size == 0:
                return None
            with open(self.path, "rb") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) == b"\n":
                    return None
            data = self.path.read_bytes()
        except OSError as exc:
            raise LedgerRepairError(self.path, f"cannot read tail: {exc}") from exc

        head, tail = self._tail_boundary(data)
        head_len = len(head)

        # R20-FIX: 同一套行界 + 同一个分类器。歧义或解析超限一律保留并
        # 挂起，绝不隔离/删除读侧可能已承认的证据（R19-EVAL §3）。
        kind = self._classify_tail(tail)
        if kind in ("ambiguous", "overlimit"):
            self.last_write_outcome = WriteOutcome.NOT_WRITTEN
            raise LedgerRepairError(
                self.path, f"open tail is {kind}; preserved, refusing append"
            )

        if kind == "complete":
            # Restore the missing LF so the complete record stays a record.
            try:
                with open(self.path, "ab") as handle:
                    handle.write(b"\n")
                    self.last_write_outcome = WriteOutcome.WRITTEN_PENDING
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                # LF 已可见但未必持久化 —— 已写待核实。
                self.last_write_outcome = WriteOutcome.WRITTEN_PENDING
                raise LedgerRepairError(self.path, f"cannot restore LF: {exc}") from exc
            self.last_write_outcome = WriteOutcome.PERSISTED
            return None

        # A genuinely bad tail: quarantine first, truncate only after the
        # sidecar is durable.  Whitespace-only tails have no evidence value
        # but are still recorded so nothing is silently lost.
        quarantine = self.quarantine_path()
        outcome = WriteOutcome.NOT_WRITTEN
        try:
            quarantine.parent.mkdir(parents=True, exist_ok=True)
            with open(quarantine, "ab") as handle:
                handle.write(tail if tail.endswith(b"\n") else tail + b"\n")
                outcome = WriteOutcome.WRITTEN_PENDING
                handle.flush()
                os.fsync(handle.fileno())
            # R20-FIX: 旁车新建后必须同步父目录，断电后名字才会留下。
            dir_fd = os.open(str(quarantine.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            outcome = WriteOutcome.PERSISTED
        except OSError as exc:
            # Sidecar not durable: DO NOT truncate (no data loss) and refuse
            # the append so the bad tail stays visible to a strict read.
            self.last_write_outcome = outcome
            raise LedgerRepairError(self.path, f"cannot quarantine tail: {exc}") from exc

        # Only now that the sidecar holds the evidence: remove the bad tail
        # by truncating to the last complete line.  r+b keeps the valid
        # prefix byte-for-byte; wb is never used.
        try:
            with open(self.path, "r+b") as handle:
                handle.truncate(head_len)
                self.last_write_outcome = WriteOutcome.WRITTEN_PENDING
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            # 坏尾已不在主账、旁车已持久化，但主账 fsync 未证明 —— 待核实。
            self.last_write_outcome = WriteOutcome.WRITTEN_PENDING
            raise LedgerRepairError(self.path, f"cannot truncate tail: {exc}") from exc
        self.last_write_outcome = WriteOutcome.PERSISTED
        return str(quarantine)

    # ------------------------------------------------------------------
    # reading
    # ------------------------------------------------------------------
    def events(self, task_id: str | None = None, strict: bool = False) -> list[dict]:
        """All events (optionally filtered by task id), oldest first.

        A truncated or half written line is skipped — a ledger that was cut
        in the middle of a write must never crash a reader.

        With ``strict=True`` the reader stops swallowing failures (R16-EVAL
        §4.1) and distinguishes the three states of a ledger:

        * **empty** — the file does not exist: an empty ledger is never an
          error, the reader returns ``[]``;
        * **unreadable** — the read failed (``OSError``, e.g. the path is a
          directory, or a broken UTF-8 byte sequence): raises
          :class:`LedgerUnreadable` with ``reason == "unreadable"``;
        * **corrupt** — a line is not valid JSON, or valid JSON that is not
          an object: raises :class:`LedgerUnreadable` with
          ``reason == "corrupt"``.

        One exception stays tolerated even in strict mode: a malformed
        **final** line of a file that does not end with a newline is a
        half-written tail (the writer crashed in the middle of an append),
        so it is skipped like in the lenient mode.

        The lenient default (``strict=False``) is unchanged: a read failure
        yields ``[]`` and a malformed line is skipped.
        """
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            # a ledger that was never written is an **empty** ledger —
            # never an error, not even in strict mode.
            data = b""
        except OSError as exc:
            if strict:
                raise LedgerUnreadable(
                    self.path,
                    reason="unreadable",
                    detail=f"{type(exc).__name__}: {exc}",
                ) from exc
            return []
        try:
            # R20-FIX: 不再用 read_text（通用换行会把 \r 翻成 \n，与写侧
            # 的字节行界分歧）。按字节解码后只按 \n 切，读写共用行界。
            raw = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            if strict:
                raise LedgerUnreadable(
                    self.path, reason="unreadable", detail=f"bad UTF-8: {exc}"
                ) from exc
            return []
        _head, open_tail = self._tail_boundary(data)
        if open_tail and strict:
            # R21-FIX: 读侧用与写侧**同一份解析结果**。歧义/资源超限必须
            # 保留原字节并挂起，不把它当坏尾跳过，更不改账本。
            tail_kind, _tail_record = self._classify_bytes(
                open_tail, max_len=(1 << 20)
            )
            if tail_kind in ("ambiguous", "overlimit"):
                raise LedgerUnreadable(
                    self.path,
                    reason="corrupt",
                    detail=f"open tail is {tail_kind}; preserved, refusing to sign",
                )
        out: list[dict] = []
        # R18-FIX (R17-EVAL §6-1 第 1 条「读账按 JSONL 真实行界处理」) —
        # JSONL 的行界**只有** ``\n``。``str.splitlines()`` 还在
        # U+2028 / U+0085 / U+000B 这些 Unicode 行分隔符上断开：一段
        # 合法的 JSON 字符串（notes 里带 U+2028）因此被切成两半，整条
        # 记录被当成**坏行**，严格读直接报 ``ledger_corrupt``
        # （R17-EVAL §3.2 第 3 条的新回归）。
        lines = raw.split("\n")
        last = len(lines) - 1
        # the file does not end with a newline -> the last line may be a
        # half-written tail (a crash during the append) and stays tolerated.
        tail_is_open = bool(data) and not data.endswith(b"\n")
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            half_written_tail = index == last and tail_is_open
            # R21-FIX: 与写侧共用 _classify_text —— 不再用 line.strip()
            # 吞 NBSP、不再在解析器外数括号。语法错/资源超限/字符串内容
            # 一次分清；严格读对确认坏行挂起，半写尾仍按旧例容忍。
            kind, record = self._classify_text(line)
            if kind == "complete":
                if task_id is not None and record.get("task_id") != task_id:
                    continue
                out.append(record)
                continue
            if strict and not half_written_tail:
                raise LedgerUnreadable(
                    self.path,
                    reason="corrupt",
                    detail=f"line {index + 1} is {kind}",
                )
            # 宽松读 / 半写尾：跳过，与 R20 之前一致。
            continue
        return out

    def read_strict(self) -> list[dict]:
        """All events, oldest first — a corrupt/unreadable ledger raises.

        Convenience wrapper around ``events(strict=True)``.
        """
        return self.events(strict=True)

    # ------------------------------------------------------------------
    # folding
    # ------------------------------------------------------------------
    def _fold(self, events: list[dict]) -> dict[str, dict]:
        """Fold a ready-made event list into ``task_id -> state``.

        R22-FIX（§7 第 1 条）—— 把折叠逻辑与读账解耦：gate / 图 / ready /
        租约 / 失权 / 恢复都从**同一份严格事件快照**折叠，避免两次读之间
        账本变化导致判决分叉（R21-EVAL §4 检查时间窗）。
        """
        folded: dict[str, dict] = {}
        for record in events:
            task_id = record.get("task_id")
            if not task_id:
                continue
            state = folded.get(task_id)
            if state is None:
                state = {
                    "task_id": task_id,
                    "status": "unknown",
                    "verdict": None,
                    "acceptance_ok": None,
                    "exit_code": None,
                    "agent": None,
                    "depends_on": [],
                    "needs_api": [],
                    "acceptance": None,
                    "needs_api_pending": False,
                    "reason": None,
                    "missing": [],
                    "new_task_id": None,
                    "last_event": None,
                    "last_ts": None,
                    "first_ts": None,
                    "events": 0,
                    # --- v0.3.0: lease, checkpoints, recovery counters ---
                    "lease_expires_at": None,
                    "lease_s": None,
                    "last_heartbeat_at": None,
                    "completed_steps": [],
                    "completed_steps_count": 0,
                    "checkpoint_count": 0,
                    "artifacts": [],
                    "recoveries": 0,
                    "retries": 0,
                    "last_attempt": 0,
                    "stale_reason": None,
                    # --- v0.3.0 (batch B): attempt dimension ---
                    "attempt_id": None,
                    "epoch": None,
                    "attempt_seq": 0,
                    "attempt_dir": None,
                    "attempts": [],
                    "attempt_aware": False,
                    "late_receipts": 0,
                    "late_receipt_attempts": [],
                    # --- R4-FIX: a refusal never folds the winner ---
                    "rejections": 0,
                    "rejection_log": [],
                    "acceptance_evidence": None,
                }
                folded[task_id] = state
            state["events"] += 1
            state["last_event"] = record.get("event")
            state["last_ts"] = record.get("ts")
            if state["first_ts"] is None:
                state["first_ts"] = record.get("ts")
            kind = record.get("event")
            detail = record.get("detail") or {}

            def field(name: str, default: Any = None) -> Any:
                if name in record:
                    return record.get(name)
                return detail.get(name, default)

            event_epoch = _as_int(field("epoch"))
            current_epoch = _as_int(state.get("epoch"))

            if kind in ("dispatch", "attempt"):
                if kind == "dispatch":
                    state["status"] = "dispatched"
                    state["verdict"] = None
                    state["acceptance_ok"] = None
                    state["depends_on"] = list(field("depends_on") or [])
                    state["needs_api"] = list(field("needs_api") or [])
                    state["acceptance"] = field("acceptance")
                    state["needs_api_pending"] = bool(field("needs_api_pending"))
                attempt_id = field("attempt_id")
                epoch = event_epoch
                if attempt_id is not None or epoch is not None:
                    state["attempt_aware"] = True
                if attempt_id:
                    state["attempt_id"] = str(attempt_id)
                    attempts = state.setdefault("attempts", [])
                    if str(attempt_id) not in attempts:
                        attempts.append(str(attempt_id))
                if epoch is not None:
                    state["epoch"] = epoch
                    state["attempt_seq"] = max(int(state.get("attempt_seq") or 0), epoch)
                    state["last_attempt"] = max(
                        int(state.get("last_attempt") or 0), epoch
                    )
                state["attempt_dir"] = field("attempt_dir") or state.get("attempt_dir")
                state["lease_expires_at"] = field("lease_expires_at") or state.get("lease_expires_at")
                state["lease_s"] = field("lease_s") or state.get("lease_s")
            elif kind == "running":
                if self._is_superseded(state, event_epoch):
                    self._count_late_receipt(state, record, field)
                else:
                    state["status"] = "running"
                    state["agent"] = field("agent") or state.get("agent")
                    state["lease_expires_at"] = field("lease_expires_at") or state.get("lease_expires_at")
                    state["lease_s"] = field("lease_s") or state.get("lease_s")
            elif kind == "blocked":
                # A refusal belongs to the **request** that was refused, not
                # to the task.  When another attempt still holds the task
                # (running/dispatched with an unexpired lease) the refusal
                # is recorded as a rejection of the competing request and
                # the winner keeps the task — the status stays untouched.
                if self._is_rejection(state, record, field):
                    self._count_rejection(state, record, field)
                else:
                    state["status"] = "blocked"
                    state["reason"] = field("reason")
                    state["missing"] = list(field("missing") or [])
                    blocked_deps = field("depends_on")
                    if blocked_deps is not None:
                        state["depends_on"] = list(blocked_deps)
                    blocked_needs = field("needs_api")
                    if blocked_needs is not None:
                        state["needs_api"] = list(blocked_needs)
            elif kind == "rejected":
                # a competing request was refused — record only, the state
                # of the task is never touched by a rejection
                self._count_rejection(state, record, field)
            elif kind == "refused":
                # R13-FIX — the attempt ended in a **refused commit** (an
                # isolation violation, an external conflict, a read error
                # or an unknown final state).  The attempt is over, but it
                # published nothing: the task is *not* done, it is
                # ``refused`` — re-dispatchable, and no longer holding the
                # plane (the lease dies with the attempt).
                if self._is_superseded(state, event_epoch):
                    self._count_late_receipt(state, record, field)
                else:
                    state["status"] = "refused"
                    state["verdict"] = "fail"
                    state["acceptance_ok"] = False
                    state["reason"] = field("reason")
                    state["refused_at"] = record.get("ts")
                    state["refused_evidence"] = field("evidence")
            elif kind == "done":
                if self._is_superseded(state, event_epoch):
                    # the receipt belongs to an attempt that was cancelled
                    # or superseded — it must not mark the task as done
                    self._count_late_receipt(state, record, field)
                else:
                    state["status"] = "done"
                    state["verdict"] = field("verdict")
                    acceptance_ok = field("acceptance_ok")
                    state["acceptance_ok"] = (
                        acceptance_ok if acceptance_ok is None else bool(acceptance_ok)
                    )
                    exit_code = field("exit_code")
                    state["exit_code"] = exit_code if exit_code is None else int(exit_code)
                    state["acceptance_evidence"] = self._acceptance_evidence(field, acceptance_ok)
            elif kind == "superseded":
                # R4-FIX: the receipt of an attempt that lost the plane
                # (the epoch moved on, the task was cancelled, the lease
                # was taken over).  It is **never** the result of the task:
                # the status is not touched, the receipt is only counted.
                self._count_late_receipt(state, record, field)
                state["last_superseded_at"] = record.get("ts")
                state["last_superseded_reason"] = field("superseded_reason")
            elif kind == "cancelled":
                state["status"] = "cancelled"
                state["verdict"] = None
                state["reason"] = field("reason")
            elif kind == "replan":
                state["reason"] = field("reason")
                state["new_task_id"] = field("new_task_id")
            # --- v0.3.0: failure & recovery events -------------------
            elif kind == "heartbeat":
                # a lease refresh never changes the status, it only moves
                # the deadline of the running attempt — but only when the
                # heartbeat belongs to the **current** attempt.  A writer
                # whose lease was taken over must not push the deadline of
                # the attempt that took over (R4-FIX): the heartbeat of a
                # superseded epoch is counted and ignored.
                if self._is_superseded(state, event_epoch) or str(
                    state.get("status") or ""
                ) in ("done", "cancelled", "stale"):
                    state["ignored_heartbeats"] = int(state.get("ignored_heartbeats") or 0) + 1
                    log = state.setdefault("ignored_heartbeat_log", [])
                    log.append(
                        {
                            "ts": record.get("ts"),
                            "attempt_id": field("attempt_id"),
                            "epoch": event_epoch,
                            "current_epoch": current_epoch,
                            "status": state.get("status"),
                        }
                    )
                    del log[:-20]
                else:
                    state["last_heartbeat_at"] = record.get("ts")
                    state["lease_expires_at"] = field("lease_expires_at") or state.get("lease_expires_at")
                    state["lease_s"] = field("lease_s") or state.get("lease_s")
            elif kind == "stale":
                state["status"] = "stale"
                state["stale_reason"] = field("reason")
                state["recoveries"] = int(state.get("recoveries") or 0) + 1
                state["lease_expires_at"] = field("lease_expires_at") or state.get("lease_expires_at")
            elif kind == "checkpoint":
                state["checkpoint_count"] = int(state.get("checkpoint_count") or 0) + 1
                step = field("step")
                if step:
                    steps = state.setdefault("completed_steps", [])
                    if step not in steps:
                        steps.append(str(step))
                    state["completed_steps_count"] = len(steps)
                artifact = field("artifact")
                if artifact:
                    artifacts = state.setdefault("artifacts", [])
                    if artifact not in artifacts:
                        artifacts.append(str(artifact))
            elif kind == "retry":
                state["retries"] = int(state.get("retries") or 0) + 1
                attempt = _as_int(field("attempt"))
                if attempt is not None:
                    state["last_attempt"] = max(int(state.get("last_attempt") or 0), attempt)
                state["lease_expires_at"] = field("lease_expires_at") or state.get("lease_expires_at")
            # An unknown kind is ignored on purpose: an old reader must stay
            # able to fold a ledger written by a newer plane.
        return folded

    def states(self, strict: bool = False) -> dict[str, dict]:
        """Fold the event stream into ``task_id -> state``.

        R21-FIX（§7 第 1 条）：``strict=True`` 时走严格读 —— 证据有歧义
        （NBSP、CR 取消、资源超限等）直接抛 :class:`LedgerUnreadable`，
        不让宽松读把取消/有效标记吞掉后据 ``done`` 放行依赖。默认仍为
        宽松读，保持既有调用方行为不变。
        """
        return self._fold(self.events(strict=strict))

    # ------------------------------------------------------------------
    # attempt helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_superseded(state: dict, event_epoch: int | None) -> bool:
        """True when a receipt must not touch the current status.

        Two cases, both only for attempt aware ledgers (a 0.2.x ledger
        keeps its old behaviour):

        * the receipt carries an epoch that is not the current one — a
          newer attempt was started while this one was still running;
        * the task was cancelled in the current epoch — the worker came
          back after the cancel;
        * the task was **reclaimed** (``stale``) — the lease expired and
          the task was declared re-dispatchable, so the receipt of the
          dead attempt must not close it.
        """
        current = _as_int(state.get("epoch"))
        if current is None:
            # legacy ledger: 0.2.x behaviour, a done event wins
            return False
        if event_epoch is not None and event_epoch != current:
            return True
        if state.get("status") == "cancelled":
            return True
        if state.get("status") == "stale":
            return True
        return False

    @staticmethod
    def _is_rejection(state: dict, record: dict, field) -> bool:
        """True when a ``blocked`` event must **not** demote the task.

        A refusal belongs to the request that was refused, never to the
        task itself.  The status may only change when nobody else holds
        the task:

        * the task is already ``done`` or ``cancelled`` — a late refusal
          never rewrites a finished task;
        * the task is held by a **live** attempt (``running`` /
          ``dispatched`` with an unexpired lease) — the refusal belongs to
          a competing request, the winner keeps the task.

        Everything else (an unknown task, a task whose lease expired, a
        task that was reclaimed) is a normal refusal: the task becomes
        ``blocked`` and can be dispatched again.
        """
        status = str(state.get("status") or "")
        if status in ("done", "cancelled"):
            return True
        if status not in ("running", "dispatched"):
            return False
        expiry = state.get("lease_expires_at")
        if not expiry:
            # no lease at all (a 0.2.x ledger): the holder keeps the task
            return True
        expiry_at = parse_timestamp(expiry)
        moment = parse_timestamp(record.get("ts")) if record.get("ts") else utcnow()
        if expiry_at is None or moment is None:
            return True
        # the lease is still alive -> the winner keeps the task
        return moment < expiry_at

    @staticmethod
    def _count_rejection(state: dict, record: dict, field) -> None:
        """Remember a refusal that did not change the state of the task."""
        state["rejections"] = int(state.get("rejections") or 0) + 1
        entries = state.setdefault("rejection_log", [])
        entries.append(
            {
                "ts": record.get("ts"),
                "reason": field("reason"),
                "attempt_id": field("attempt_id") or field("holder_attempt_id"),
                "epoch": _as_int(field("epoch")) or _as_int(field("holder_epoch")),
                "agent": field("agent"),
            }
        )
        if len(entries) > 20:
            del entries[:-20]

    @staticmethod
    def _count_late_receipt(state: dict, record: dict, field) -> None:
        """Remember a receipt that arrived too late to be authoritative."""
        state["late_receipts"] = int(state.get("late_receipts") or 0) + 1
        attempts = state.setdefault("late_receipt_attempts", [])
        attempt_id = field("attempt_id")
        label = str(attempt_id) if attempt_id else str(record.get("ts") or "?")
        if label not in attempts:
            attempts.append(label)

    @staticmethod
    def _acceptance_evidence(field, acceptance_ok: bool | None) -> dict | None:
        """The evidence of the acceptance: path, sha256, verdict."""
        path = field("acceptance_path")
        sha256 = field("acceptance_sha256")
        if path is None and sha256 is None:
            return None
        size = _as_int(field("acceptance_size"))
        checks = field("acceptance_checks")
        return {
            "path": path,
            "sha256": sha256,
            "size_bytes": size,
            "ok": acceptance_ok,
            "reason": field("acceptance_reason"),
            "checks": list(checks) if isinstance(checks, list) else [],
        }

    def attempt_count(self, task_id: str | None) -> int:
        """How many attempts the task already had."""
        if not task_id:
            return 0
        count = 0
        epoch = 0
        for record in self.events(task_id):
            # only the `attempt` event opens an attempt — a dispatch event of
            # a 0.2.x ledger has no attempt id and must not shift the counter
            if record.get("event") != "attempt":
                continue
            detail = record.get("detail") or {}
            value = record.get("attempt_id", detail.get("attempt_id"))
            if value:
                count += 1
            epoch_value = _as_int(record.get("epoch", detail.get("epoch")))
            if epoch_value is not None:
                epoch = max(epoch, epoch_value)
        return max(count, epoch)

    def next_attempt_id(self, task_id: str | None) -> tuple[str, int]:
        """The id and the epoch of the next attempt of a task.

        ``epoch`` starts at 1 and grows monotonically: only ``attempt``
        events open an attempt (:meth:`attempt_count`), so ``--force``,
        ``retry`` and ``reclaim`` never reuse an epoch.  This is the plane's
        counterpart of the bypass ledger's ``run_seq`` — see the module
        docstring; no ``run_seq`` field exists here.
        """
        seq = self.attempt_count(task_id) + 1
        return attempt_id_for(task_id, seq), seq

    def attempts(self, task_id: str) -> list[dict]:
        """One record per attempt of a task, oldest first.

        Every record carries the attempt id, the epoch, the moment the
        attempt started, its terminal state and the artefact the acceptance
        actually read.
        """
        out: list[dict] = []
        index: dict[str, dict] = {}
        for record in self.events(task_id):
            kind = record.get("event")
            detail = record.get("detail") or {}

            def field(name: str, default: Any = None) -> Any:
                if name in record:
                    return record.get(name)
                return detail.get(name, default)

            attempt_id = field("attempt_id")
            if kind in ("dispatch", "attempt"):
                key = str(attempt_id) if attempt_id else f"legacy-{len(out) + 1}"
                entry = index.get(key)
                if entry is None:
                    entry = {
                        "attempt_id": str(attempt_id) if attempt_id else None,
                        "epoch": _as_int(field("epoch")),
                        "attempt_aware": attempt_id is not None,
                        "started_ts": record.get("ts"),
                        "ended_ts": None,
                        "status": "dispatched",
                        "verdict": None,
                        "acceptance_ok": None,
                        "acceptance_path": None,
                        "acceptance_sha256": None,
                        "attempt_dir": field("attempt_dir"),
                        "superseded": False,
                    }
                    index[key] = entry
                    out.append(entry)
                entry["started_ts"] = entry["started_ts"] or record.get("ts")
                if entry.get("epoch") is None:
                    entry["epoch"] = _as_int(field("epoch"))
                if field("attempt_dir"):
                    entry["attempt_dir"] = field("attempt_dir")
            elif kind == "done":
                key = str(attempt_id) if attempt_id else None
                entry = index.get(key) if key else (out[-1] if out else None)
                if entry is None:
                    entry = {
                        "attempt_id": key,
                        "epoch": _as_int(field("epoch")),
                        "attempt_aware": attempt_id is not None,
                        "started_ts": None,
                        "ended_ts": record.get("ts"),
                        "status": "done",
                        "verdict": None,
                        "acceptance_ok": None,
                        "acceptance_path": None,
                        "acceptance_sha256": None,
                        "attempt_dir": None,
                        "superseded": False,
                    }
                    index[key or f"legacy-{len(out) + 1}"] = entry
                    out.append(entry)
                entry["ended_ts"] = record.get("ts")
                entry["verdict"] = field("verdict")
                entry["acceptance_ok"] = field("acceptance_ok")
                entry["acceptance_path"] = field("acceptance_path")
                entry["acceptance_sha256"] = field("acceptance_sha256")
                entry["status"] = "done"
        for entry in out:
            if entry.get("status") != "done":
                entry["status"] = "interrupted"
        return out

    def attempt_of(self, task_id: str) -> dict | None:
        """The current attempt of a task, or ``None`` when it never ran."""
        attempts = self.attempts(task_id)
        return attempts[-1] if attempts else None

    def state_of(self, task_id: str, strict: bool = False) -> dict | None:
        """Folded state of one task, or ``None`` when it is unknown."""
        return self.states(strict=strict).get(task_id)

    def unverified_terminal(self, task_id: str, event: str = "done") -> bool:
        """R21-FIX：该任务是否有未证明持久化的终态写（部分写保守待核实）。"""
        return (task_id, event) in self._unverified

    def decision_snapshot(self) -> "DecisionSnapshot":
        """R22-FIX（§7 第 1 条）：一次严格读喂给所有放行点的判决快照。

        gate / 图 / ready / 租约 / 失权 / 恢复都从返回的同一份快照取判决，
        保证“同一份、且一致”——两次读之间账本变化不再让两个放行点分叉。
        """
        return DecisionSnapshot(self)

    def is_dependency_satisfied(self, dep_id: str, strict: bool = True) -> bool:
        """True when ``dep_id`` is terminal, passed and was accepted.

        R21-FIX（§7 第 1 条）/ R22-FIX：
        * 终态写处于“已写待核实”时一律 **不放行**（字节可见不等于已提交）；
        * ``strict=True`` 走一次严格读快照；读账有歧义时 **挂起**（返回 False）；
        * ``strict=False`` 保留旧宽松读，供既有调用方使用。
        """
        if strict:
            return self.decision_snapshot().is_dependency_satisfied(dep_id)
        if self.unverified_terminal(dep_id, "done"):
            return False
        state = self.state_of(dep_id, strict=False)
        if not state or state.get("status") != "done":
            return False
        if state.get("verdict") != "pass":
            return False
        if state.get("acceptance_ok") is False:
            return False
        return True

    # ------------------------------------------------------------------
    # manual operations
    # ------------------------------------------------------------------
    def cancel(self, task_id: str, reason: str = "") -> dict:
        """Cancel a task.  Unknown task ids raise and append nothing."""
        if self.state_of(task_id) is None:
            raise UnknownTaskError(task_id)
        return self.append("cancelled", task_id, reason=reason)

    def replan(self, task_id: str, reason: str = "", new_task_id: str | None = None) -> dict:
        """Re-plan a task.  Unknown task ids raise and append nothing."""
        if self.state_of(task_id) is None:
            raise UnknownTaskError(task_id)
        return self.append("replan", task_id, reason=reason, new_task_id=new_task_id)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _graph_from_events(self, events: list[dict]) -> dict[str, list[str]]:
        """``task_id -> depends_on`` from an already-read event list (R22-FIX)."""
        graph: dict[str, list[str]] = {}
        for record in events:
            if record.get("event") != "dispatch":
                continue
            task_id = record.get("task_id")
            if not task_id:
                continue
            detail = record.get("detail") or {}
            deps = record.get("depends_on")
            if deps is None:
                deps = detail.get("depends_on")
            bucket = graph.setdefault(task_id, [])
            for dep in deps or []:
                if dep not in bucket:
                    bucket.append(dep)
        return graph

    def dependency_graph(self) -> dict[str, list[str]]:
        """``task_id -> depends_on`` taken from the dispatch events."""
        return self._graph_from_events(self.events())

    def has_open_task(self, task_id: str) -> bool:
        """True when the task currently sits in a non-terminal state."""
        state = self.state_of(task_id)
        if not state:
            return False
        return state.get("status") in NON_TERMINAL_STATUSES

    def is_already_dispatched(self, task_id: str, now: datetime | None = None) -> bool:
        """True when the task still holds the plane and must not run again.

        Since v0.3.0 the check is **state based**, not history based.  The
        old rule ("a ``dispatch`` event exists") locked a task forever as
        soon as it entered the plane: a worker killed with ``kill -9`` left
        the ledger on ``running`` and every re-dispatch was refused as a
        duplicate — the task could only be unlocked by hand with ``--force``,
        which re-ran every step from scratch.  Step 3 writes the 0.3.0
        rule down; the code below is unchanged.

        =================================================  =============  ==================
        folded state (current, not history)                 returns        reason on refusal
        =================================================  =============  ==================
        unknown task (no state)                            ``False``       —
        ``blocked`` (gate refused, never entered plane)     ``False``       —
        ``stale`` (lease expired)                          ``False``       —
        ``unknown`` status                                 ``False``       —
        ``running`` / ``dispatched``, lease alive          ``True``        ``duplicate_task``
        ``running`` / ``dispatched``, lease expired        ``False``       —
        ``running`` / ``dispatched``, no lease (0.2.x)     ``True``        ``duplicate_task``
        ``done`` / ``cancelled``                           ``True``        ``duplicate_task``
        =================================================  =============  ==================

        * ``blocked`` must stay re-dispatchable (0.1.0 rule): the gate
          refused it so it never entered the plane, otherwise the graph
          would deadlock once the dependency is satisfied.
        * A lease-expired ``running`` task is presumed dead; the dispatcher
          first appends a ``stale`` event so the trail says why it ran twice.
          A 0.2.x ledger has no lease at all: ``lease_expired`` is ``False``,
          so such a task stays locked until ``--force`` (never silently
          re-run).
        * ``done`` / ``cancelled`` are terminal and need ``--force`` (or a
          ``replan``, which allocates a fresh task id).  A refused dispatch
          writes **no** ``dispatch`` event.

        ``--force`` (CLI) / ``force=True`` (API) only bypasses this check in
        :meth:`foreman_plane.runner.Dispatcher.dispatch`; it does **not**
        reset, reuse or invent an attempt/epoch.  Every allowed dispatch —
        forced or not — calls :meth:`next_attempt_id` and therefore gets
        ``epoch + 1``, a new ``attempt_id`` (``{task_id}-aNN``) and an
        ``attempt`` event with ``previous_attempt_id``.  So forcing a
        ``done`` task starts attempt 2, forcing a live ``running`` task
        supersedes the older receipt (``_is_superseded`` compares epochs),
        and a retry inside one attempt never writes a second ``dispatch``
        event.  ``--force`` is about *permission to re-dispatch*, while
        attempt/epoch are about *identity of the new run*.

        **No bypass ``run_seq``**: ``run_seq`` exists only in the bypass
        ledger's history.  The plane's counterpart is attempt/epoch (see
        the module docstring); the idempotency key is
        ``(task_id, attempt_id)`` and the semantics are at-least-once,
        never exactly-once.
        """
        state = self.state_of(task_id)
        if not state:
            return False
        status = state.get("status")
        if status in RECOVERABLE_STATUSES or status == "unknown":
            return False
        if status in LEASE_STATUSES:
            return not lease_expired(state, now)
        return True

    def completed_steps(self, task_id: str) -> list[str]:
        """Ordered, de-duplicated names of the checkpointed steps of a task.

        The list is what a re-dispatch hands to the execution body through
        the ``{completed_steps}`` placeholder, so the body can skip the work
        that is already done.
        """
        steps: list[str] = []
        for record in self.events(task_id):
            if record.get("event") != "checkpoint":
                continue
            detail = record.get("detail") or {}
            step = record.get("step") or detail.get("step")
            if step and str(step) not in steps:
                steps.append(str(step))
        return steps


class DecisionSnapshot:
    """R22-FIX（R21-EVAL §7 第 1 条）—— 所有放行点共用的判决快照。

    一次 ``events(strict=True)`` 的结果折叠出 ``states`` 与 ``dependency_graph``，
    并冻结当前的“已写待核实”集合。gate、图、ready、租约、失权与恢复若都从
    **同一个** ``DecisionSnapshot`` 取判决，就不会在两次读之间因账本变化而
    分叉（R21-EVAL §4 的检查时间窗）。严格读失败时整份快照 fail-closed：
    没有状态、空图、任何依赖都不满足。
    """

    def __init__(self, ledger: "Ledger") -> None:
        self.ledger = ledger
        self.unreadable: BaseException | None = None
        try:
            # R24-FIX（§7 第 1 条）：主账与收据共用同一读版本，变更则重取。
            events, receipts, loaded, version = ledger.read_view(strict=True)
        except Exception as exc:  # 严格读/版本不稳定一律 fail-closed，不签绿
            self.unreadable = exc
            events, receipts, loaded, version = [], [], ReceiptState.UNKNOWN, ()
        self.events = events
        self.version = version
        # 同一份事件 → 同一份折叠状态与图，保证 gate/ready/租约判决一致。
        self._states = ledger._fold(events)
        self._graph = ledger._graph_from_events(events)
        if loaded == ReceiptState.UNKNOWN:
            self.receipt_state = ReceiptState.UNKNOWN
        elif loaded == ReceiptState.ABSENT:
            self.receipt_state = (
                ReceiptState.UNKNOWN if any(e.get("op_id") for e in events)
                else ReceiptState.LEGACY
            )
        else:
            self.receipt_state = loaded
        # R24-FIX：旧账迁移界线。marker 显式记录了收据域建立时账上无
        # op_id 的事件数；界前的旧格式事件按迁移视为已证，界后的每个
        # 操作必须逐 op_id 取证。无 marker 时按「首个 op_id 事件」推界。
        marker = next(
            (r for r in receipts if r.get("event") == ReceiptState.MIGRATION_EVENT),
            None,
        )
        first_new = next(
            (i for i, e in enumerate(events) if e.get("op_id")), len(events)
        )
        self.migration_boundary = (
            int(marker.get("legacy_event_count") or 0)
            if marker is not None else first_new
        )
        self._proven_keys = frozenset(
            ledger._receipt_key(r) for r in receipts
            if self.receipt_state == ReceiptState.OK
            and r.get("outcome") == WriteOutcome.PERSISTED
        )
        unverified = set(ledger._unverified)
        # 被合法重试取代的旧操作（收据里有 superseded_by_op_id）不再要求
        # 独立成功证明；主账里那一行仍在，但不能因此把当前有效操作卡死。
        superseded_op_ids = {
            r.get("op_id") for r in receipts if r.get("superseded_by_op_id")
        }
        # 非 persisted 收据是未知；被显式重试取代的旧写不再算未证。
        for r in receipts:
            if (
                r.get("outcome") != WriteOutcome.PERSISTED
                and not r.get("superseded_by_op_id")
                and r.get("task_id") and r.get("event")
                and r.get("event") != ReceiptState.MIGRATION_EVENT
            ):
                unverified.add((r.get("task_id"), r.get("event")))
        # 反过来逐条取证：账上**每一个**新格式操作（不只 done/superseded，
        # 含取消、续租、短写残留）都必须按 (op_id/任务/事件/代次/commit/
        # 阶段) 精确找到 persisted 收据，否则视为未证。§3 反例中的短取消、
        # 收据丢失后的续租因此被纳入可恢复证明。
        for e in events:
            if not e.get("op_id") or e.get("op_id") in superseded_op_ids:
                continue
            if (
                self.receipt_state == ReceiptState.OK
                and ledger._receipt_key(e) in self._proven_keys
            ):
                continue
            if e.get("task_id") and e.get("event"):
                unverified.add((e.get("task_id"), e.get("event")))
        self._unverified = frozenset(unverified)

    def has_unproven_operation(self, task_id: str) -> bool:
        """R23-FIX：该任务是否有任一操作未获证明（含未证续租/部分取消）。

        提交锁内据此重验租约：只凭一份旧快照或一条字节可见但 fsync 未
        证明的 heartbeat/cancelled 继续沿用权限，是不允许的。
        """
        if self.receipt_state == ReceiptState.UNKNOWN:
            return True
        return any(t == task_id for t, _e in self._unverified)

    def effective_operation(self, task_id: str, event: str) -> dict | None:
        """R24-FIX：该 (任务, 事件) 当前有效操作的那条主账事件。"""
        for e in reversed(self.events):
            if e.get("task_id") == task_id and e.get("event") == event:
                return e
        return None

    def terminal_is_proven(self, task_id: str, event: str) -> bool:
        """R24-FIX：只认**当前有效操作**的同一版证据（不读盘、不依赖 last_event）。

        ``op_id`` 进键后，另一个操作同键的 persisted 收据不能给这一行
        借证；界前的旧账事件按显式迁移界线视为已证。
        """
        if self.receipt_state == ReceiptState.UNKNOWN:
            return False
        for index in range(len(self.events) - 1, -1, -1):
            e = self.events[index]
            if e.get("task_id") != task_id or e.get("event") != event:
                continue
            if not e.get("op_id"):
                return index < self.migration_boundary
            return (
                self.receipt_state == ReceiptState.OK
                and self.ledger._receipt_key(e) in self._proven_keys
            )
        return False

    @property
    def states(self) -> dict[str, dict]:
        return self._states

    def state_of(self, task_id: str) -> dict | None:
        return self._states.get(task_id)

    def graph(self) -> dict[str, list[str]]:
        return self._graph

    def unverified_terminal(self, task_id: str, event: str = "done") -> bool:
        return (task_id, event) in self._unverified

    def is_dependency_satisfied(self, dep_id: str) -> bool:
        """同 :meth:`Ledger.is_dependency_satisfied`，但只读这一份快照。"""
        if self.unreadable is not None:
            return False
        if self.unverified_terminal(dep_id, "done"):
            return False
        # R24-FIX（§7 第 1 条）：短写、取消、续租等任一未证操作同样阻断
        # 下游；不再只查未证 done（§3.3 已证 pass 上做 15 字节短取消）。
        if self.has_unproven_operation(dep_id):
            return False
        # R23-FIX：判决点同源取证 —— 当前 done 状态必须由这份快照里的
        # 持久收据证明，不能只凭折叠出来的 status 放行。
        if not self.terminal_is_proven(dep_id, "done"):
            return False
        state = self.state_of(dep_id)
        if not state or state.get("status") != "done":
            return False
        if state.get("verdict") != "pass":
            return False
        if state.get("acceptance_ok") is False:
            return False
        return True
