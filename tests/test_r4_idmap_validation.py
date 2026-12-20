"""R4-FIX · B3 — the idmap validation must refuse a corrupt table.

The independent review (``arch_review_gpt_astra_r3_20261220.md``) proved
with deep copies of the live idmap that :func:`validate_idmap` accepted
three corruptions of a perfectly valid table:

1. the block of the ``kbscan`` agent disappeared — the reserved number
   space silently shrank and the numbers of the agent became free;
2. a second agent received an **overlapping** slot range — the numbers
   would be handed out twice;
3. a cron expression was made invalid (``61 29 * * *`` — minute 61 and
   hour 29 do not exist) — the slot it owns was unusable.

A corrupt table must never be promoted into the validated copy either:
the validated copy is the baseline every later drift check is made
against, so a corrupt table in there would bless the corruption.

Every test works on a temporary directory — the production idmap, the
production validated copy and the production final directory are never
touched.
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.taskid_registry import (  # noqa: E402
    TaskIdRegistryError,
    load_registry,
    validate_idmap,
)

#: A valid idmap: two fixed tasks and one slot owner with 48 slots.
IDMAP = {
    "tasks": {
        "selfcheck": {
            "seq": 92,
            "schedule": "40 7 * * *",
            "agent": "selfcheck",
            "slot": False,
        },
        "cronwatch": {
            "seq": 93,
            "schedule": "45 7 * * *",
            "agent": "cronwatch",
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


class IdmapValidationTests(unittest.TestCase):
    """The three corruptions of the review and the validated copy."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="r4-idmap-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.idmap = self.tmp / "idmap.json"
        self.validated = self.tmp / "idmap.validated.json"
        self.idmap.write_text(json.dumps(IDMAP), encoding="utf-8")
        # the baseline of the drift check: the last known good table
        self.baseline = copy.deepcopy(IDMAP)

    def corrupt(self, mutate) -> dict:
        """A deep copy of the valid table with one corruption applied."""
        data = copy.deepcopy(IDMAP)
        mutate(data)
        return data

    # -- corruption 1: an owner disappears ---------------------------
    def test_a_dropped_owner_is_drift_not_a_silent_shrink(self) -> None:
        corrupt = self.corrupt(lambda data: data["tasks"].pop("kbscan"))
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt, baseline=self.baseline)
        self.assertIn("task_dropped", str(caught.exception))

    def test_a_dropped_fixed_task_is_drift(self) -> None:
        corrupt = self.corrupt(lambda data: data["tasks"].pop("cronwatch"))
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt, baseline=self.baseline)
        self.assertIn("task_dropped", str(caught.exception))

    def test_a_dropped_owner_keeps_the_reserved_number_space(self) -> None:
        # the corrupt table falls back to the validated copy — the slot
        # range of the dropped agent stays reserved
        registry = load_registry(self.idmap, self.validated)
        self.assertEqual(registry.source, "idmap")
        self.idmap.write_text(
            json.dumps(self.corrupt(lambda data: data["tasks"].pop("kbscan"))),
            encoding="utf-8",
        )
        registry = load_registry(self.idmap, self.validated)
        self.assertEqual(registry.source, "validated_copy")
        self.assertEqual(registry.owner_of("T-20261220-9641"), "kbscan")
        self.assertEqual(registry.reserved_ranges()[0]["from"], 9600)
        self.assertEqual(registry.reserved_ranges()[0]["to"], 9647)

    # -- corruption 2: overlapping slot ranges ----------------------
    def test_an_overlapping_slot_range_is_refused(self) -> None:
        corrupt = self.corrupt(
            lambda data: data["tasks"].update(
                {
                    "kbscan2": {
                        "seq": 9610,
                        "schedule": "*/30 * * * *",
                        "agent": "kbscan2",
                        "slot": True,
                    }
                }
            )
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt, baseline=self.baseline)
        self.assertIn("slot_range_overlap", str(caught.exception))

    def test_a_slot_range_that_starts_inside_another_one_is_refused(self) -> None:
        corrupt = self.corrupt(
            lambda data: data["tasks"].update(
                {
                    "kbscan2": {
                        "seq": 9601,
                        "schedule": "0 3 * * *",
                        "agent": "kbscan2",
                        "slot": True,
                    }
                }
            )
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt, baseline=self.baseline)
        self.assertIn("slot_range_overlap", str(caught.exception))

    # -- corruption 3: an invalid cron expression -------------------
    def test_an_invalid_cron_of_a_slot_task_is_refused(self) -> None:
        corrupt = self.corrupt(
            lambda data: data["tasks"]["kbscan"].__setitem__("schedule", "61 29 * * *")
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt, baseline=self.baseline)
        self.assertIn("bad_schedule", str(caught.exception))

    def test_an_invalid_cron_of_a_fixed_task_is_refused(self) -> None:
        # the check is not only for slot tasks: a fixed task with a broken
        # schedule is broken as well
        corrupt = self.corrupt(
            lambda data: data["tasks"]["selfcheck"].__setitem__("schedule", "61 29 * * *")
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt)
        self.assertIn("bad_schedule", str(caught.exception))

    def test_an_invalid_day_of_month_is_refused(self) -> None:
        corrupt = self.corrupt(
            lambda data: data["tasks"]["selfcheck"].__setitem__("schedule", "0 0 32 * *")
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt)
        self.assertIn("bad_schedule", str(caught.exception))

    def test_an_invalid_month_is_refused(self) -> None:
        corrupt = self.corrupt(
            lambda data: data["tasks"]["selfcheck"].__setitem__("schedule", "0 0 1 13 *")
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt)
        self.assertIn("bad_schedule", str(caught.exception))

    def test_a_cron_with_four_fields_is_refused(self) -> None:
        corrupt = self.corrupt(
            lambda data: data["tasks"]["selfcheck"].__setitem__("schedule", "0 7 * *")
        )
        with self.assertRaises(ValueError) as caught:
            validate_idmap(corrupt)
        self.assertIn("bad_schedule", str(caught.exception))

    def test_a_valid_cron_with_a_list_and_a_range_is_accepted(self) -> None:
        ok = self.corrupt(
            lambda data: data["tasks"]["selfcheck"].__setitem__(
                "schedule", "0,30 7-9 * * 1-5"
            )
        )
        validate_idmap(ok)  # must not raise

    # -- the validated copy ------------------------------------------
    def test_a_corrupt_idmap_does_not_overwrite_the_validated_copy(self) -> None:
        load_registry(self.idmap, self.validated)       # refreshes the copy
        before = self.validated.read_bytes()
        self.assertTrue(before)
        self.idmap.write_text(
            json.dumps(self.corrupt(lambda data: data["tasks"].pop("kbscan"))),
            encoding="utf-8",
        )
        load_registry(self.idmap, self.validated)
        self.assertEqual(self.validated.read_bytes(), before)

    def test_a_corrupt_idmap_is_never_promoted_into_the_validated_copy(self) -> None:
        load_registry(self.idmap, self.validated)
        payload = json.loads(self.validated.read_text(encoding="utf-8"))
        self.assertIn("kbscan", payload["idmap"]["tasks"])
        # three corruptions in a row — the validated copy stays the good one
        for mutate in (
            lambda data: data["tasks"].pop("kbscan"),
            lambda data: data["tasks"].update(
                {
                    "kbscan2": {
                        "seq": 9610,
                        "schedule": "*/30 * * * *",
                        "agent": "kbscan2",
                        "slot": True,
                    }
                }
            ),
            lambda data: data["tasks"]["kbscan"].__setitem__(
                "schedule", "61 29 * * *"
            ),
        ):
            self.idmap.write_text(
                json.dumps(self.corrupt(mutate)), encoding="utf-8"
            )
            registry = load_registry(self.idmap, self.validated)
            self.assertEqual(registry.source, "validated_copy")
        payload = json.loads(self.validated.read_text(encoding="utf-8"))
        self.assertEqual(payload["idmap"], IDMAP)

    def test_a_corrupt_idmap_without_any_validated_copy_stops_the_plane(self) -> None:
        # a *structural* corruption is refused even without a baseline —
        # there is nothing to compare against, but the table is broken
        corrupt = self.corrupt(
            lambda data: data["tasks"].update(
                {
                    "kbscan2": {
                        "seq": 9610,
                        "schedule": "*/30 * * * *",
                        "agent": "kbscan2",
                        "slot": True,
                    }
                }
            )
        )
        self.idmap.write_text(json.dumps(corrupt), encoding="utf-8")
        with self.assertRaises(TaskIdRegistryError):
            load_registry(self.idmap, self.validated)
        self.assertFalse(self.validated.exists())

    def test_a_dropped_owner_is_only_detectable_against_a_baseline(self) -> None:
        # a *missing* owner cannot be seen without a baseline — the very
        # first load has nothing to compare against.  The validated copy
        # written by that first load is the baseline of every later check:
        # from then on a drop is refused and the plane keeps using the last
        # known good table.
        corrupt = self.corrupt(lambda data: data["tasks"].pop("kbscan"))
        self.idmap.write_text(json.dumps(corrupt), encoding="utf-8")
        registry = load_registry(self.idmap, self.validated)
        self.assertEqual(registry.source, "idmap")
        self.assertTrue(self.validated.exists())  # the baseline of the next load
        # now the baseline exists — the next drop is refused
        self.idmap.write_text(
            json.dumps(self.corrupt(lambda data: data["tasks"].pop("cronwatch"))),
            encoding="utf-8",
        )
        registry = load_registry(self.idmap, self.validated)
        self.assertEqual(registry.source, "validated_copy")
        self.assertIn("cronwatch", registry.tasks)
        self.assertNotIn("kbscan", registry.tasks)  # the table of the first load

    # -- owner_task ---------------------------------------------------
    def test_owner_task_returns_the_owner_of_a_slot_number(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        spec = registry.owner_task("T-20261220-9641")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.name, "kbscan")
        self.assertEqual(spec.agent, "kbscan")

    def test_owner_task_returns_the_owner_of_a_fixed_number(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        spec = registry.owner_task("T-20261220-92")
        self.assertIsNotNone(spec)
        self.assertEqual(spec.agent, "selfcheck")

    def test_owner_task_of_a_free_number_is_none(self) -> None:
        registry = load_registry(self.idmap, self.validated)
        self.assertIsNone(registry.owner_task("T-20261220-9701"))
        self.assertIsNone(registry.owner_task("not-a-task-id"))

    def test_owner_task_does_not_raise_on_any_number(self) -> None:
        # the incident: 'TaskSpec' object has no attribute 'base_seq'
        registry = load_registry(self.idmap, self.validated)
        for seq in (92, 93, 9600, 9641, 9647, 9701):
            registry.owner_task(f"T-20261220-{seq}")


if __name__ == "__main__":
    unittest.main()
