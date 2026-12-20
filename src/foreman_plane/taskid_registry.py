"""Task-id registry: validated idmap, slot ownership, one final number.

R3-FIX · P0-2 (2026-12-20)
===========================

The problem
-----------
``/root/foreman-tasks/idmap.json`` is the single source of truth for the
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

    Args:
        field_text: The field (``*``, ``*/30``, ``1-5``, ``1,2``, ``7``).
        lo: Lowest value of the field (0 for minutes, 0 for hours).
        hi: Highest value of the field (59 for minutes, 23 for hours).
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
            if step <= 0:
                raise ValueError(f"bad cron field: {field_text}")
            out.extend(range(lo, hi + 1, step))
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            try:
                start, end = int(bounds[0]), int(bounds[1])
            except ValueError:
                raise ValueError(f"bad cron field: {field_text}") from None
            out.extend(range(start, end + 1))
            continue
        try:
            out.append(int(part))
        except ValueError:
            raise ValueError(f"bad cron field: {field_text}") from None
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
        """The idmap task a number belongs to (``None`` = free number)."""
        parsed = self.parse_task_id(task_id)
        if parsed is None:
            return None
        _date, seq = parsed
        for spec in self.tasks.values():
            if spec.slot and spec.base_seq <= seq <= spec.base_seq + spec.slots_per_day - 1:
                return spec
            if not spec.slot and spec.seq == seq:
                return spec
        return None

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


def validate_idmap(data: Any) -> tuple[dict[str, TaskSpec], dict[str, SlotOwner]]:
    """Validate an idmap and return its tasks and slot owners.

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
        if slot:
            try:
                slots = tuple(cron_slots(schedule))
            except ValueError as exc:
                raise ValueError(f"bad_schedule:{name}:{exc}") from None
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


def load_registry(
    idmap_path: str | os.PathLike[str],
    validated_path: str | os.PathLike[str] | None = None,
) -> TaskIdRegistry:
    """Load and validate the idmap.

    The live idmap wins; when it is corrupt the **validated copy** is used
    (and the live one is *not* silently accepted).  When neither is usable
    the registry raises :class:`TaskIdRegistryError` — the caller must stop
    dispatching (停发), never fall back to the old behaviour.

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
    data = _read_json(live)
    if data is None:
        problems.append("idmap_unreadable")
    else:
        try:
            tasks, owners = validate_idmap(data)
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
            )
        except (KeyError, TypeError, ValueError):
            return None

    def claim(
        self,
        task_id: str,
        agent: str,
        *,
        slot: int | None = None,
        attempt_id: str | None = None,
    ) -> FinalNumberRecord:
        """Register the final number of a task — exactly once.

        Re-registering the very same task (same agent, same slot) returns
        the existing record; a different owner raises
        :class:`FinalNumberConflict`.

        Raises:
            FinalNumberConflict: The number belongs to somebody else.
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
                if existing is not None and existing.agent == agent and (
                    existing.slot == slot or slot is None or existing.slot is None
                ):
                    return existing
                raise FinalNumberConflict(
                    f"final_number_taken:{task_id}:{existing.agent if existing else 'unknown'}"
                ) from None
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
    "load_registry",
    "slot_index",
    "validate_idmap",
    "write_validated_copy",
]
