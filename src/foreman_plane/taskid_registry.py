"""Task-id registry: validated idmap, slot ownership, one final number.

R3-FIX · P0-2 (2026-12-20)
===========================

The problem
-----------
``<HOME>/foreman-tasks/idmap.json`` is the single source of truth for the
task numbers of the takeover layer.  Two defects made it unreliable:

* **The reserved numbers were not exclusive.**  ``kbscan`` owns the slot
  range ``9600..9647`` (48 half-hour slots per day).  The interactive
  dispatch path handed out numbers inside that range (e.g. ``9641``), so
  the kbscan slot of 20:30 was **stolen** — six slots were missing on
  2026-12-20 (42 real runs, 6 gaps) and the daily reconciliation did not
  see it, because it matched the ledger by task id only.
* **The final number was never registered atomically.**  Two instances
  could pick the same number, and the number of a slot was recomputed
  from the wall clock every time instead of being registered once.

The fix
-------
This module is the single implementation of the numbering rules:

* :func:`load_registry` loads the idmap **only after validating it**.  A
  corrupt idmap falls back to the *validated copy* (which is refreshed
  whenever the live idmap is valid).  If neither is usable the registry
  raises :class:`TaskIdRegistryError` — the caller must then **stop
  dispatching** instead of falling back to the old behaviour.
* :meth:`TaskIdRegistry.owner_of` tells which agent owns a number.  A
  dispatch whose agent does not own the number is refused
  (``task_id_not_owned``).
* :class:`FinalNumberRegistry` registers the final number of a task
  **exactly once** (atomic create-or-read).

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: Schema marker of the validated copy of the idmap.
VALIDATED_SCHEMA = "foreman-plane/validated-idmap-v1"

#: A task id looks like ``T-20261220-9641``.
TASK_ID_RE = re.compile(r"^T-(?P<date>\d{8})-(?P<seq>\d+)$")


class TaskIdRegistryError(RuntimeError):
    """Raised when no usable idmap exists — the caller must stop."""


class FinalNumberConflict(TaskIdRegistryError):
    """Raised when a final number is already registered by somebody else."""


# ----------------------------------------------------------------------
# cron slots
# ----------------------------------------------------------------------
def _cron_field(field_text: str, lo: int, hi: int) -> list[int]:
    """Expand one cron field into the list of its values.

    Every value is range checked: ``61`` is not a minute and ``29`` is not
    an hour.  R4-FIX (2026-12-21): the range check was missing, so a
    broken schedule (``61 29 * * *``) passed the validation and the
    slot it owned was silently unusable.

    Args:
        field_text: The field (``*``, ``*/30``, ``1-5``, ``1,2``, ``7``).
        lo: Lowest value of the field (0 for minutes, 0 for hours).
        hi: Highest value of the field (59 for minutes, 23 for hours).

    Raises:
        ValueError: The field is malformed or a value is out of range.
    """
    out: list[int] = []
    for part in str(field_text).split(","):
        part = part.strip()
        if not part:
            continue
        if part == "*":
            out.extend(range(lo, hi + 1))
            continue
        if part.startswith("*/"):
            try:
                step = int(part[2:])
            except ValueError:
                raise ValueError(f"bad cron field: {field_text}") from None
            if step <= 0 or step > hi - lo + 1:
                raise ValueError(f"bad cron field: {field_text}")
            out.extend(range(lo, hi + 1, step))
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            try:
                start, end = int(bounds[0]), int(bounds[1])
            except ValueError:
                raise ValueError(f"bad cron field: {field_text}") from None
            if start > end or start < lo or end > hi:
                raise ValueError(f"bad cron field: {field_text}")
            out.extend(range(start, end + 1))
            continue
        try:
            value = int(part)
        except ValueError:
            raise ValueError(f"bad cron field: {field_text}") from None
        if value < lo or value > hi:
            raise ValueError(f"bad cron field: {field_text}")
        out.append(value)
    return out


def cron_slots(schedule: str) -> list[tuple[int, int]]:
    """The ``(hour, minute)`` slots of one day of a cron schedule.

    Only the daily schedules of the takeover layer are supported (five
    cron fields, minute and hour resolution).  A schedule that does not
    run more than once a day yields exactly one slot.
    """
    parts = str(schedule or "").split()
    if len(parts) != 5:
        raise ValueError(f"bad cron schedule: {schedule!r}")
    minute_field, hour_field = parts[0], parts[1]
    minutes = _cron_field(minute_field, 0, 59)
    hours = _cron_field(hour_field, 0, 23)
    if not minutes or not hours:
        raise ValueError(f"bad cron schedule: {schedule!r}")
    slots: list[tuple[int, int]] = []
    for hour in hours:
        for minute in minutes:
            slots.append((hour, minute))
    slots.sort()
    return slots


#: The ranges of the five crontab fields: minute, hour, day of month,
#: month, day of week (``0`` and ``7`` are both Sunday).
CRON_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def validate_cron(schedule: str) -> list[tuple[int, int]]:
    """Check a five field crontab expression and return its daily slots.

    Every field is range checked — ``61`` is not a minute, ``29`` is not
    an hour, ``32`` is not a day of the month — and only the crontab
    notations ``*``, ``*/step``, ``a-b`` and ``a,b`` are accepted.

    R4-FIX (2026-12-21): the old check only looked at the minute and the
    hour of a **slot** task, so a fixed task with a broken schedule
    (``61 29 * * *``) passed the validation of the idmap.

    Args:
        schedule: The crontab expression.

    Returns:
        The ``(hour, minute)`` slots of one day.

    Raises:
        ValueError: The expression is not a usable crontab expression.
    """
    parts = str(schedule or "").split()
    if len(parts) != 5:
        raise ValueError(f"bad cron schedule: {schedule!r}")
    for field_text, (lo, hi) in zip(parts, CRON_FIELD_RANGES):
        if not _cron_field(field_text, lo, hi):
            raise ValueError(f"bad cron schedule: {schedule!r}")
    return cron_slots(schedule)


def slot_index(schedule: str, hour: int, minute: int) -> int | None:
    """Index of ``(hour, minute)`` inside the daily slots of a schedule."""
    try:
        slots = cron_slots(schedule)
    except ValueError:
        return None
    try:
        return slots.index((int(hour), int(minute)))
    except ValueError:
        return None


# ----------------------------------------------------------------------
# the registry
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class TaskSpec:
    """One task of the idmap."""

    name: str
    seq: int
    schedule: str
    agent: str
    slot: bool
    slots: tuple[tuple[int, int], ...] = ()

    @property
    def slots_per_day(self) -> int:
        """Number of daily slots of this task (1 for a fixed schedule)."""
        return len(self.slots) or 1


@dataclass(frozen=True)
class SlotOwner:
    """The agent that owns a reserved number range."""

    name: str
    agent: str
    base_seq: int
    slots_per_day: int
    schedule: str

    @property
    def last_seq(self) -> int:
        """Last number of the reserved range (inclusive)."""
        return self.base_seq + self.slots_per_day - 1


@dataclass
class TaskIdRegistry:
    """A validated idmap plus the rules that follow from it."""

    idmap_path: Path
    source: str
    tasks: dict[str, TaskSpec] = field(default_factory=dict)
    slot_owners: dict[str, SlotOwner] = field(default_factory=dict)
    data: dict = field(default_factory=dict)

    # -- parsing ------------------------------------------------------
    @staticmethod
    def parse_task_id(task_id: str) -> tuple[str, int] | None:
        """``T-20261220-9641`` → ``("20261220", 9641)`` (``None`` if foreign)."""
        match = TASK_ID_RE.match(str(task_id or "").strip())
        if not match:
            return None
        return match.group("date"), int(match.group("seq"))

    # -- ownership ----------------------------------------------------
    def owner_of(self, task_id: str) -> str | None:
        """The agent that owns the number of ``task_id`` (``None`` = free)."""
        parsed = self.parse_task_id(task_id)
        if parsed is None:
            return None
        _date, seq = parsed
        for owner in self.slot_owners.values():
            if owner.base_seq <= seq <= owner.last_seq:
                return owner.agent
        for spec in self.tasks.values():
            if not spec.slot and spec.seq == seq:
                return spec.agent
        return None

    def owner_task(self, task_id: str) -> TaskSpec | None:
        """The idmap task a number belongs to (``None`` = free number).

        R4-FIX (2026-12-21): the slot branch read ``spec.base_seq`` — a
        field :class:`TaskSpec` does not have — so every call raised
        ``AttributeError: 'TaskSpec' object has no attribute 'base_seq'``.
        """
        parsed = self.parse_task_id(task_id)
        if parsed is None:
            return None
        _date, seq = parsed
        for spec in self.tasks.values():
            if spec.slot and spec.seq <= seq <= spec.seq + spec.slots_per_day - 1:
                return spec
            if not spec.slot and spec.seq == seq:
                return spec
        return None

    def reserved_seqs(self) -> set[int]:
        """Every number the idmap reserves (slot ranges + fixed numbers).

        R4-FIX (2026-12-21): the number ranges are derived from the
        *validated* registry, so a caller can never hand out a number
        that belongs to a cron slot.
        """
        out: set[int] = set()
        for owner in self.slot_owners.values():
            out.update(range(owner.base_seq, owner.last_seq + 1))
        for spec in self.tasks.values():
            if not spec.slot:
                out.add(spec.seq)
        return out

    def reserved_ranges(self) -> list[dict[str, Any]]:
        """The reserved ranges of the slot owners."""
        return [
            {
                "agent": owner.agent,
                "task": owner.name,
                "from": owner.base_seq,
                "to": owner.last_seq,
                "slots_per_day": owner.slots_per_day,
            }
            for owner in sorted(self.slot_owners.values(), key=lambda o: o.base_seq)
        ]

    def task_id_for(self, name: str, when: Any) -> str | None:
        """The task id of ``name`` at ``when`` (``None`` for an unknown name)."""
        spec = self.tasks.get(name)
        if spec is None:
            return None
        seq = spec.seq
        if spec.slot:
            index = slot_index(spec.schedule, when.hour, when.minute)
            if index is None:
                return None
            seq += index
        return f"T-{when:%Y%m%d}-{seq}"

    def slots_of(self, when: Any) -> list[dict[str, Any]]:
        """Every slot of the day ``when`` (one entry per slot task)."""
        out: list[dict[str, Any]] = []
        for spec in sorted(self.tasks.values(), key=lambda s: s.seq):
            if not spec.slot:
                continue
            for index, (hour, minute) in enumerate(spec.slots):
                out.append(
                    {
                        "task": spec.name,
                        "agent": spec.agent,
                        "index": index,
                        "hour": hour,
                        "minute": minute,
                        "task_id": f"T-{when:%Y%m%d}-{spec.seq + index}",
                    }
                )
        return out


# ----------------------------------------------------------------------
# validation
# ----------------------------------------------------------------------
def _canonical(data: Any) -> str:
    """Canonical JSON text of a structure (stable digest input)."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _task_field(spec: Any, field: str) -> Any:
    """One comparable field of a task spec (normalised)."""
    if field == "slot":
        return bool(spec.get("slot")) if isinstance(spec, dict) else None
    value = spec.get(field) if isinstance(spec, dict) else None
    if isinstance(value, str):
        return value.strip()
    return value


def _compare_with_baseline(data: dict, baseline: Any) -> None:
    """Check the live idmap against the last known good one.

    A task that disappears, or a task whose number / owner / schedule
    changes, invalidates the live idmap: the reserved number space would
    silently differ from what the dispatcher believes.  Such a change has
    to be re-baselined explicitly (operator decision), it is never
    accepted on the fly.

    Args:
        data: The live idmap.
        baseline: The idmap of the last validated copy (``None`` ⇒ no check).

    Raises:
        ValueError: The live idmap drifted away from the baseline.
    """
    if not isinstance(baseline, dict):
        return
    base_tasks = baseline.get("tasks")
    if not isinstance(base_tasks, dict) or not base_tasks:
        return
    live_tasks = data.get("tasks")
    if not isinstance(live_tasks, dict):
        raise ValueError("idmap_without_tasks")
    for name, base_spec in base_tasks.items():
        if name not in live_tasks:
            raise ValueError(f"task_dropped:{name}")
        live_spec = live_tasks[name]
        if not isinstance(live_spec, dict):
            raise ValueError(f"task_not_an_object:{name}")
        for field in ("seq", "agent", "schedule", "slot"):
            if _task_field(base_spec, field) != _task_field(live_spec, field):
                raise ValueError(f"task_changed:{name}:{field}")


def validate_idmap(
    data: Any, *, baseline: Any = None
) -> tuple[dict[str, TaskSpec], dict[str, SlotOwner]]:
    """Validate an idmap and return its tasks and slot owners.

    Args:
        data: The idmap structure.
        baseline: The last known good idmap (``None`` ⇒ no drift check).

    Raises:
        ValueError: The structure is not usable (with the reason).
    """
    if not isinstance(data, dict):
        raise ValueError("idmap_not_an_object")
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, dict) or not raw_tasks:
        raise ValueError("idmap_without_tasks")
    tasks: dict[str, TaskSpec] = {}
    slot_owners: dict[str, SlotOwner] = {}
    fixed_seqs: dict[int, str] = {}
    for name, spec in raw_tasks.items():
        if not isinstance(spec, dict):
            raise ValueError(f"task_not_an_object:{name}")
        seq = spec.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError(f"bad_seq:{name}")
        schedule = spec.get("schedule")
        agent = spec.get("agent")
        if not isinstance(schedule, str) or not schedule.strip():
            raise ValueError(f"bad_schedule:{name}")
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError(f"bad_agent:{name}")
        slot = bool(spec.get("slot"))
        slots: tuple[tuple[int, int], ...] = ()
        # Every task runs on a crontab schedule — a broken one is refused,
        # also for a fixed task that owns a single number (R4-FIX).
        try:
            cron = tuple(validate_cron(schedule))
        except ValueError as exc:
            raise ValueError(f"bad_schedule:{name}:{exc}") from None
        if slot:
            slots = cron
            if not slots:
                raise ValueError(f"empty_slots:{name}")
            if agent in slot_owners:
                raise ValueError(f"slot_owner_twice:{agent}")
            slot_owners[agent] = SlotOwner(
                name=name,
                agent=agent,
                base_seq=seq,
                slots_per_day=len(slots),
                schedule=schedule,
            )
        else:
            if seq in fixed_seqs:
                raise ValueError(f"seq_twice:{name}:{fixed_seqs[seq]}")
            fixed_seqs[seq] = name
        tasks[name] = TaskSpec(
            name=name,
            seq=seq,
            schedule=schedule,
            agent=agent,
            slot=slot,
            slots=slots,
        )
    # A fixed task may not live inside a reserved slot range.
    for owner in slot_owners.values():
        for seq, name in fixed_seqs.items():
            if owner.base_seq <= seq <= owner.last_seq:
                raise ValueError(f"seq_inside_reserved_range:{name}:{owner.agent}")
    # Two slot ranges of different agents may not overlap either — the
    # numbers of both would be handed out twice.
    ordered = sorted(slot_owners.values(), key=lambda o: o.base_seq)
    for left, right in zip(ordered, ordered[1:]):
        if right.base_seq <= left.last_seq:
            raise ValueError(f"slot_range_overlap:{left.name}:{right.name}")
    # The live idmap may not drift away from the last known good one.
    _compare_with_baseline(data, baseline)
    return tasks, slot_owners


def _read_json(path: Path) -> Any:
    """Read a JSON file (``None`` when unreadable or malformed)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_validated_copy(validated_path: Path, idmap: dict) -> None:
    """Refresh the validated copy of a *valid* idmap (atomically)."""
    path = Path(validated_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": VALIDATED_SCHEMA,
        "sha256": hashlib.sha256(_canonical(idmap).encode("utf-8")).hexdigest(),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "idmap": idmap,
    }
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), prefix=".idmap-", delete=False
    )
    try:
        with handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        os.chmod(handle.name, 0o444)
        os.replace(handle.name, path)
    except Exception:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def _load_validated_copy(validated_path: Path) -> dict | None:
    """The idmap of a valid validated copy (``None`` when unusable)."""
    payload = _read_json(Path(validated_path))
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != VALIDATED_SCHEMA:
        return None
    idmap = payload.get("idmap")
    if not isinstance(idmap, dict):
        return None
    digest = hashlib.sha256(_canonical(idmap).encode("utf-8")).hexdigest()
    if digest != payload.get("sha256"):
        return None
    return idmap


def rebaseline_validated_copy(
    idmap_path: str | os.PathLike[str],
    validated_path: str | os.PathLike[str],
) -> dict:
    """Accept the live idmap as the new baseline (operator decision).

    A change of the idmap (a new task, a new number) is only accepted
    when the operator re-baselines it explicitly; until then the
    dispatcher keeps using the last known good copy.

    Args:
        idmap_path: The live idmap.
        validated_path: The validated copy to refresh.

    Returns:
        The accepted idmap.

    Raises:
        ValueError: The live idmap is not usable on its own.
    """
    data = _read_json(Path(idmap_path))
    if data is None:
        raise ValueError(f"idmap_unreadable:{idmap_path}")
    validate_idmap(data)  # standalone check — no baseline comparison
    write_validated_copy(Path(validated_path), data)
    return data


def load_registry(
    idmap_path: str | os.PathLike[str],
    validated_path: str | os.PathLike[str] | None = None,
) -> TaskIdRegistry:
    """Load and validate the idmap.

    The live idmap wins — but only when it is valid **and** it did not
    drift away from the last known good copy (a dropped task or a changed
    number invalidates it: the reserved number space would silently
    differ from what the dispatcher believes).  When the live idmap is
    unusable the **validated copy** is used (and the live one is *not*
    silently accepted).  When neither is usable the registry raises
    :class:`TaskIdRegistryError` — the caller must stop dispatching
    (停发), never fall back to the old behaviour.

    Args:
        idmap_path: The live idmap.
        validated_path: The validated copy (kept next to the idmap).

    Returns:
        The validated registry.

    Raises:
        TaskIdRegistryError: No usable idmap exists.
    """
    live = Path(idmap_path)
    problems: list[str] = []
    baseline = _load_validated_copy(Path(validated_path)) if validated_path else None
    data = _read_json(live)
    if data is None:
        problems.append("idmap_unreadable")
    else:
        try:
            tasks, owners = validate_idmap(data, baseline=baseline)
        except ValueError as exc:
            problems.append(f"idmap_invalid:{exc}")
        else:
            if validated_path is not None:
                try:
                    write_validated_copy(Path(validated_path), data)
                except OSError:
                    pass  # a missing validated copy is not fatal *now*
            return TaskIdRegistry(
                idmap_path=live,
                source="idmap",
                tasks=tasks,
                slot_owners=owners,
                data=data,
            )
    if validated_path is not None:
        fallback = _load_validated_copy(Path(validated_path))
        if fallback is not None:
            try:
                tasks, owners = validate_idmap(fallback)
            except ValueError as exc:
                problems.append(f"validated_copy_invalid:{exc}")
            else:
                return TaskIdRegistry(
                    idmap_path=live,
                    source="validated_copy",
                    tasks=tasks,
                    slot_owners=owners,
                    data=fallback,
                )
    raise TaskIdRegistryError(
        "no_usable_idmap:" + ",".join(problems or ["unknown"]) + f":{live}"
    )


# ----------------------------------------------------------------------
# the final number registry
# ----------------------------------------------------------------------
@dataclass
class FinalNumberRecord:
    """One registered final number."""

    task_id: str
    agent: str
    date: str
    seq: int
    slot: int | None
    attempt_id: str | None
    registered_at: str
    request_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe representation."""
        return {
            "task_id": self.task_id,
            "agent": self.agent,
            "date": self.date,
            "seq": self.seq,
            "slot": self.slot,
            "attempt_id": self.attempt_id,
            "registered_at": self.registered_at,
            "request_key": self.request_key,
        }


class FinalNumberRegistry:
    """Registers the final number of a task **exactly once**.

    The record lives in ``<directory>/<date>/<seq>.json`` and is created
    with an atomic ``link`` — a second instance either finds the record
    (and re-uses it, when it is the very same task) or fails with a
    conflict.

    When a :class:`TaskIdRegistry` is passed, the **reserved numbers are
    exclusive** here as well: a number that belongs to another agent is
    refused even if it was never registered before.
    """

    def __init__(
        self,
        directory: str | os.PathLike[str],
        registry: "TaskIdRegistry | None" = None,
    ) -> None:
        self.directory = Path(directory)
        self.registry = registry

    def _path_for(self, date: str, seq: int) -> Path:
        return self.directory / date / f"{seq}.json"

    def read(self, task_id: str) -> FinalNumberRecord | None:
        """The record of a task id (``None`` when it was never registered)."""
        parsed = TaskIdRegistry.parse_task_id(task_id)
        if parsed is None:
            return None
        date, seq = parsed
        path = self._path_for(date, seq)
        payload = _read_json(path)
        if not isinstance(payload, dict):
            return None
        try:
            return FinalNumberRecord(
                task_id=str(payload["task_id"]),
                agent=str(payload["agent"]),
                date=str(payload["date"]),
                seq=int(payload["seq"]),
                slot=payload.get("slot"),
                attempt_id=payload.get("attempt_id"),
                registered_at=str(payload.get("registered_at") or ""),
                request_key=payload.get("request_key"),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _request_key_path(self, path: Path) -> Path:
        """Sidecar that carries the request key of a legacy record."""
        return path.with_suffix(".req")

    def _read_request_key(self, path: Path) -> str | None:
        """The request key of a record (sidecar for legacy records)."""
        try:
            text = self._request_key_path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return text or None

    def _write_request_key(self, path: Path, request_key: str) -> None:
        """Remember the request key of a legacy record (best effort)."""
        side = self._request_key_path(path)
        if side.exists():
            return
        try:
            side.parent.mkdir(parents=True, exist_ok=True)
            tmp = side.with_name(side.name + ".tmp")
            tmp.write_text(request_key + "\n", encoding="utf-8")
            os.chmod(tmp, 0o444)
            os.replace(tmp, side)
        except OSError:
            pass

    def claim(
        self,
        task_id: str,
        agent: str,
        *,
        slot: int | None = None,
        attempt_id: str | None = None,
        request_key: str | None = None,
    ) -> FinalNumberRecord:
        """Register the final number of a task — exactly once.

        Re-registering the **very same logical request** (same task id,
        same agent, same ``request_key``) returns the existing record — the
        winner of the number is never overwritten.  A *different* request
        that lands on an already registered number is refused with
        :class:`FinalNumberConflict`; the old rule (same agent + same
        slot, or either of them ``None`` ⇒ reuse) let a second card take
        over a number that was already handed out.

        Args:
            task_id: The task id (``T-YYYYMMDD-NNNN``).
            agent: The agent that owns the number.
            slot: The cron slot of the number (when it has one).
            attempt_id: The attempt that claims the number.
            request_key: Idempotency key of the request — normally the
                digest of the task card.  ``None`` keeps the legacy
                behaviour (same agent ⇒ reuse); a keyed claim of a number
                that another request already bound is refused
                (``final_number_request_mismatch``).

        Raises:
            FinalNumberConflict: The number belongs to somebody else or to
                a different request.
            TaskIdRegistryError: The task id is not parsable.
        """
        parsed = TaskIdRegistry.parse_task_id(task_id)
        if parsed is None:
            raise TaskIdRegistryError(f"unparsable_task_id:{task_id}")
        date, seq = parsed
        if self.registry is not None:
            owner = self.registry.owner_of(task_id)
            if owner is not None and owner != agent:
                raise FinalNumberConflict(f"final_number_not_owned:{owner}")
        path = self._path_for(date, seq)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = FinalNumberRecord(
            task_id=task_id,
            agent=agent,
            date=date,
            seq=seq,
            slot=slot,
            attempt_id=attempt_id,
            registered_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            request_key=request_key,
        )
        payload = json.dumps(record.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        handle = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(path.parent), prefix=".final-", delete=False
        )
        try:
            with handle:
                handle.write(payload)
            os.chmod(handle.name, 0o444)
            try:
                os.link(handle.name, path)
            except FileExistsError:
                existing = self.read(task_id)
                if existing is None:
                    raise FinalNumberConflict(
                        f"final_number_taken:{task_id}:unreadable"
                    ) from None
                if existing.agent != agent:
                    raise FinalNumberConflict(
                        f"final_number_taken:{task_id}:{existing.agent}"
                    ) from None
                existing_key = existing.request_key or self._read_request_key(path)
                if request_key is None:
                    # A keyless caller (the plane dispatching a card whose
                    # digest it cannot reproduce) re-uses the record of the
                    # same agent: the request key only discriminates when
                    # **both** sides know their key.  Without this the plane
                    # would refuse every card whose number the plugin had
                    # already claimed.
                    return existing
                if existing_key is not None and existing_key != request_key:
                    raise FinalNumberConflict(
                        f"final_number_request_mismatch:{task_id}"
                    ) from None
                if existing.request_key is None and existing_key is None:
                    # legacy record without any key: bind it to this
                    # request now (the record itself stays untouched).
                    self._write_request_key(path, request_key)
                return existing
        finally:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
        return record


def check_owner(registry: TaskIdRegistry, task_id: str, agent: str) -> str | None:
    """Does ``agent`` own the number of ``task_id``?

    Returns:
        ``None`` when the dispatch may go ahead, otherwise the reason
        (e.g. ``task_id_not_owned:kbscan``).
    """
    owner = registry.owner_of(task_id)
    if owner is None:
        return None
    if owner == agent:
        return None
    return f"task_id_not_owned:{owner}"


__all__ = [
    "TASK_ID_RE",
    "VALIDATED_SCHEMA",
    "TaskIdRegistry",
    "TaskIdRegistryError",
    "TaskSpec",
    "SlotOwner",
    "FinalNumberConflict",
    "FinalNumberRecord",
    "FinalNumberRegistry",
    "check_owner",
    "cron_slots",
    "rebaseline_validated_copy",
    "load_registry",
    "slot_index",
    "validate_idmap",
    "write_validated_copy",
]
