"""Task numbers — R3-FIX · P0-2.

The incident this covers: on 2026-12-20 the interactive dispatch path
handed out task numbers inside the **reserved** kbscan range
(``9600..9647``).  Six of the 48 half-hour slots were therefore stolen:
42 real runs, 6 gaps — and the daily reconciliation did not see it,
because it matched the ledger by task id only.

The fix:

* the reserved numbers are exclusive — ``owner_of`` tells who may use a
  number, and a foreign dispatch is refused;
* the idmap is **validated** before use; a broken table falls back to the
  validated copy and, when that is unusable too, the caller must **stop**
  (never fall back to "compute a number from the wall clock");
* the final number of a task is registered **exactly once** (atomic link),
  so two instances cannot pick the same number.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.taskid_registry import (  # noqa: E402
    FinalNumberConflict,
    FinalNumberRegistry,
    TaskIdRegistryError,
    check_owner,
    load_registry,
    validate_idmap,
)

IDMAP = {
    "tasks": {
        "selfcheck": {
            "seq": 92,
            "schedule": "40 7 * * *",
            "agent": "selfcheck",
            "slot": False,
        },
        "kbscan": {
            "seq": 9600,
            "schedule": "*/30 * * * *",
            "agent": "kbscan",
            "slot": True,
        },
    },
    "_segments": {"92-96": "cron", "9600+slot": "kbscan slots"},
}


class TaskIdRegistryTests(unittest.TestCase):
    """The numbering rules are exclusive, validated and registered once."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="taskids-"))
        self.idmap = self.tmp / "idmap.json"
        self.validated = self.tmp / "idmap.validated.json"
        self.idmap.write_text(json.dumps(IDMAP), encoding="utf-8")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- ownership ----------------------------------------------------
    def test_reserved_slot_range_belongs_to_its_agent(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        self.assertEqual(registry.owner_of("T-20261220-9600"), "kbscan")
        self.assertEqual(registry.owner_of("T-20261220-9647"), "kbscan")
        self.assertEqual(registry.owner_of("T-20261220-9641"), "kbscan")
        self.assertEqual(registry.owner_of("T-20261220-92"), "selfcheck")

    def test_free_numbers_have_no_owner(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        self.assertIsNone(registry.owner_of("T-20261220-910"))
        self.assertIsNone(registry.owner_of("T-20261220-9701"))
        self.assertIsNone(registry.owner_of("not-a-task-id"))

    def test_check_owner_refuses_a_foreign_agent(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        self.assertIsNone(check_owner(registry, "T-20261220-9641", "kbscan"))
        reason = check_owner(registry, "T-20261220-9641", "dshagent")
        self.assertEqual(reason, "task_id_not_owned:kbscan")

    def test_reserved_ranges_are_reported(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        ranges = registry.reserved_ranges()
        self.assertEqual(len(ranges), 1)
        self.assertEqual(ranges[0]["from"], 9600)
        self.assertEqual(ranges[0]["to"], 9647)
        self.assertEqual(ranges[0]["slots_per_day"], 48)

    # -- validation ----------------------------------------------------
    def test_a_broken_table_is_refused(self) -> None:
        self.idmap.write_text("{not json", encoding="utf-8")
        with self.assertRaises(TaskIdRegistryError):
            load_registry(self.idmap, self.validated)

    def test_a_broken_table_falls_back_to_the_validated_copy(self) -> None:
        load_registry(self.idmap, self.validated)          # refreshes the copy
        self.assertTrue(self.validated.is_file())
        self.idmap.write_text("{not json", encoding="utf-8")
        registry = load_registry(self.idmap, self.validated)
        self.assertEqual(registry.source, "validated_copy")
        self.assertEqual(registry.owner_of("T-20261220-9641"), "kbscan")

    def test_a_fixed_number_inside_a_reserved_range_is_refused(self) -> None:
        broken = json.loads(json.dumps(IDMAP))
        broken["tasks"]["selfcheck"]["seq"] = 9605
        with self.assertRaises(ValueError) as caught:
            validate_idmap(broken)
        self.assertIn("seq_inside_reserved_range", str(caught.exception))

    def test_a_duplicate_fixed_number_is_refused(self) -> None:
        broken = json.loads(json.dumps(IDMAP))
        broken["tasks"]["selfcheck"]["seq"] = 92
        broken["tasks"]["other"] = {
            "seq": 92,
            "schedule": "0 6 * * *",
            "agent": "other",
            "slot": False,
        }
        with self.assertRaises(ValueError):
            validate_idmap(broken)

    # -- the final number ----------------------------------------------
    def test_the_final_number_is_registered_exactly_once(self) -> None:
        registry = FinalNumberRegistry(self.tmp / "final")
        first = registry.claim("T-20261220-9641", "kbscan")
        second = registry.claim("T-20261220-9641", "kbscan")
        self.assertEqual(first.task_id, second.task_id)
        self.assertEqual(first.registered_at, second.registered_at)

    def test_a_foreign_agent_cannot_take_a_registered_number(self) -> None:
        registry = FinalNumberRegistry(self.tmp / "final")
        registry.claim("T-20261220-9641", "kbscan")
        with self.assertRaises(FinalNumberConflict):
            registry.claim("T-20261220-9641", "dshagent")

    def test_the_record_survives_a_new_registry_instance(self) -> None:
        FinalNumberRegistry(self.tmp / "final").claim("T-20261220-9641", "kbscan")
        record = FinalNumberRegistry(self.tmp / "final").read("T-20261220-9641")
        self.assertIsNotNone(record)
        self.assertEqual(record.agent, "kbscan")

    def test_a_reserved_number_is_refused_by_the_registry_itself(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        finals = FinalNumberRegistry(self.tmp / "owned", registry=registry)
        with self.assertRaises(FinalNumberConflict) as caught:
            finals.claim("T-20261220-9641", "dshagent")
        self.assertIn("final_number_not_owned:kbscan", str(caught.exception))
        # the owner may take it
        record = finals.claim("T-20261220-9641", "kbscan")
        self.assertEqual(record.agent, "kbscan")


if __name__ == "__main__":
    unittest.main()
