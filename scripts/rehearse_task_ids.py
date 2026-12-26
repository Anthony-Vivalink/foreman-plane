#!/usr/bin/env python3
"""Rehearse the task-number rules — R3-FIX · P0-2.

Five scenarios, printed as a table; the script exits non-zero when one of
them fails.

1. **48 slots** — the kbscan schedule expands into 48 half-hour slots
   (9600..9647) and every slot number belongs to kbscan.
2. **5 fixed numbers** — the cron tasks keep their own numbers
   (92..96), each owned by its own agent.
3. **Dual instance** — two registry instances register the same final
   number: the second one gets *the same record* (registered once).
4. **Explicit number** — an interactive agent asks for a reserved number
   → refused (``task_id_not_owned``).
5. **Broken table** — a corrupt idmap → the validated copy is used; with
   no usable copy the caller must **stop** (never guess a number).

Usage::

    python3 scripts/rehearse_task_ids.py [--idmap <HOME>/foreman-tasks/idmap.json]
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from foreman_plane.taskid_registry import (  # noqa: E402
    FinalNumberConflict,
    FinalNumberRegistry,
    TaskIdRegistryError,
    check_owner,
    load_registry,
)

DEFAULT_IDMAP = Path(
    os.environ.get("FOREMAN_TASKS_ROOT") or (Path.home() / "foreman-tasks")
) / "idmap.json"
FALLBACK_IDMAP = {
    "tasks": {
        "selfcheck": {"seq": 92, "schedule": "40 7 * * *", "agent": "selfcheck", "slot": False},
        "cronwatch": {"seq": 93, "schedule": "45 7 * * *", "agent": "cronwatch", "slot": False},
        "stockhealth": {"seq": 94, "schedule": "20 7 * * *", "agent": "stockhealth", "slot": False},
        "reversalab": {"seq": 95, "schedule": "40 15 * * 1-5", "agent": "reversalab", "slot": False},
        "kbscan": {"seq": 9600, "schedule": "*/30 * * * *", "agent": "kbscan", "slot": True},
        "reconcile": {"seq": 96, "schedule": "52 23 * * *", "agent": "reconcile", "slot": False},
    }
}


def _report(name: str, ok: bool, detail: str) -> bool:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}: {detail}")
    return ok


def scenario_slots(registry) -> bool:
    """48 half-hour slots, all owned by kbscan."""
    slots = registry.slots_of(datetime.datetime(2026, 12, 20))
    numbers = [slot["task_id"] for slot in slots]
    unique = len(set(numbers)) == len(numbers) == 48
    owned = all(registry.owner_of(tid) == "kbscan" for tid in numbers)
    return _report(
        "48 个半小时槽位",
        unique and owned,
        f"{len(numbers)} 个槽位，号段 {numbers[0]}..{numbers[-1]}，"
        f"唯一={unique}，全部归 kbscan={owned}",
    )


def scenario_fixed(registry) -> bool:
    """The five fixed cron numbers stay with their own agent."""
    fixed = [spec for spec in registry.tasks.values() if not spec.slot]
    ok = len(fixed) == 5
    details = []
    for spec in sorted(fixed, key=lambda s: s.seq):
        owner = registry.owner_of(f"T-20261220-{spec.seq}")
        ok = ok and owner == spec.agent
        details.append(f"{spec.seq}→{owner}")
    return _report("5 个固定号", ok, "，".join(details))


def scenario_dual(tmp: Path) -> bool:
    """Two instances register the same final number — exactly once."""
    first = FinalNumberRegistry(tmp / "dual")
    record_a = first.claim("T-20261220-9641", "kbscan")
    record_b = FinalNumberRegistry(tmp / "dual").claim("T-20261220-9641", "kbscan")
    same = record_a.task_id == record_b.task_id
    same_time = record_a.registered_at == record_b.registered_at
    files = sorted(p.name for p in (tmp / "dual").rglob("*.json"))
    return _report(
        "双实例登记同一个最终号",
        same and same_time and len(files) == 1,
        f"两条记录一致={same}，登记时间一致={same_time}，落盘文件={files}",
    )


def scenario_explicit(registry, tmp: Path) -> bool:
    """An interactive agent may not take a reserved number."""
    reason = check_owner(registry, "T-20261220-9641", "dshagent")
    refused = reason == "task_id_not_owned:kbscan"
    # 登记器只存号；归属由守卫（check_owner / TaskIdGuard.admit）判定。
    stored = False
    try:
        FinalNumberRegistry(tmp / "explicit", registry=registry).claim(
            "T-20261220-9641", "dshagent"
        )
        stored = True
    except FinalNumberConflict:
        stored = False
    return _report(
        "交互任务显式要保留号",
        refused and not stored,
        f"归属检查={reason}（守卫据此拒跑）；登记器（带登记表）登记成功={stored}",
    )


def scenario_broken(tmp: Path) -> bool:
    """A broken table → validated copy; without it → stop."""
    live = tmp / "broken" / "idmap.json"
    validated = tmp / "broken" / "idmap.validated.json"
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text(json.dumps(FALLBACK_IDMAP), encoding="utf-8")
    load_registry(live, validated)             # refresh the validated copy
    live.write_text("{not json", encoding="utf-8")
    fallback_source = load_registry(live, validated).source
    stopped = False
    try:
        load_registry(live, tmp / "broken" / "none.json")
    except TaskIdRegistryError:
        stopped = True
    return _report(
        "坏表即停",
        fallback_source == "validated_copy" and stopped,
        f"坏表时来源={fallback_source}，无可用表时停发={stopped}",
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--idmap", default=str(DEFAULT_IDMAP))
    args = parser.parse_args()

    idmap_path = Path(args.idmap)
    if idmap_path.is_file():
        print(f"# idmap: {idmap_path}（生产活表）")
        registry = load_registry(idmap_path, idmap_path.parent / "idmap.validated.json")
    else:
        print(f"# idmap: {idmap_path} 不存在 → 用内置样本")
        tmp_idmap = Path(tempfile.mkdtemp(prefix="rehearse-idmap-")) / "idmap.json"
        tmp_idmap.write_text(json.dumps(FALLBACK_IDMAP), encoding="utf-8")
        registry = load_registry(tmp_idmap)

    tmp = Path(tempfile.mkdtemp(prefix="rehearse-ids-"))
    try:
        results = [
            scenario_slots(registry),
            scenario_fixed(registry),
            scenario_dual(tmp),
            scenario_explicit(registry, tmp),
            scenario_broken(tmp),
        ]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    ok = all(results)
    print(f"# {'全部通过' if ok else '存在失败项'}（{sum(results)}/{len(results)}）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
