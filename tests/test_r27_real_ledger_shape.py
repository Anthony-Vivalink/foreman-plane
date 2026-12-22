"""R27-FIX: synthetic fixtures shaped like the real production ledger.

The production ledger is a *migration* ledger: a legacy prefix without
``op_id``, an anchored boundary that sits a few lines inside the modern
prefix, post-boundary ``session`` observation lines without ``op_id``,
old tables that kept only the last receipt per six-field key, and
r25/r26-era ``retry_of_op_ids`` ancestry lists. None of these shapes can
be produced by a fresh writer, so they are built here explicitly.

The production ledger is never read or written by this module.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from foreman_plane.ledger import (  # noqa: E402
    DecisionSnapshot, Ledger, ReceiptState, WriteOutcome,
    _MAX_RETRY_OF_OP_IDS, _MIGRATION_MIXED_SLACK,
)

TASK = "T-20261221-9754"
OTHER = "T-20261221-9755"
TS = "2026-12-21T09:10:41.395283+00:00"


def _event(event, **extra):
    row = {"event": event, "task_id": TASK, "epoch": 1, "attempt_id": TASK + "-a01"}
    row.update(extra)
    return row


def _modern(event, op_id, **extra):
    return _event(event, op_id=op_id, actor="foreman",
                  detail={"op_id": op_id, "epoch": 1}, **extra)


def _row(event, op_id=None, **extra):
    row = {
        "event": event, "task_id": TASK, "epoch": 1,
        "attempt_id": TASK + "-a01", "commit_id": None,
        "stage": "append", "outcome": WriteOutcome.PERSISTED, "ts": TS,
    }
    if op_id:
        row["op_id"] = op_id
    row.update(extra)
    return row


class _Shape(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def fixture(self, events, rows, boundary, pre_anchor=0):
        """Write a real anchored receipt table plus a matching JSONL ledger."""
        marker = Ledger._migration_marker(boundary, pre_anchor)
        table = [marker, *rows]
        raw = json.dumps(table, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.ledger._receipt_path().write_bytes(raw)
        self.ledger._sync_anchor_path().write_text(
            json.dumps({"sha256": hashlib.sha256(raw).hexdigest()}), encoding="utf-8"
        )
        self.path.write_text(
            "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events),
            encoding="utf-8",
        )
        return marker


class MixedBoundaryTests(_Shape):
    def _mixed(self, boundary, with_rows=True):
        # 0-1: legacy prefix, no op_id (one of them a session observation).
        events = [
            {"event": "attempt", "task_id": TASK, "epoch": 1},
            {"event": "session", "task_id": TASK, "epoch": 1},
        ]
        # 2-13: modern prefix starts at index 2; boundary can sit inside it.
        for i in range(12):
            events.append(_modern("heartbeat", "op-%d" % i))
        rows = [_row("heartbeat", "op-%d" % i) for i in range(12)] if with_rows else []
        events.append({"event": "session", "task_id": OTHER, "epoch": 1})
        self.fixture(events, rows, boundary)

    def test_boundary_inside_modern_prefix_needs_a_receipt_for_each_id_line(self):
        self._mixed(4)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        view = self.ledger.decision_snapshot()
        self.assertEqual(view.migration_boundary, 4)
        self.assertTrue(view.source_proven)

    def test_missing_anchored_receipt_in_mixed_zone_is_unknown(self):
        self._mixed(4, with_rows=False)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)

    def test_mixed_zone_is_bounded_by_the_anchored_slack(self):
        self._mixed(2 + _MIGRATION_MIXED_SLACK + 1)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
        self._mixed(2 + _MIGRATION_MIXED_SLACK)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)

    def test_legacy_prefix_and_post_boundary_annotations(self):
        events = [
            {"event": "attempt", "task_id": TASK, "epoch": 1},
            {"event": "session", "task_id": TASK, "epoch": 1},
            _modern("done", "op-0", verdict="pass", acceptance_ok=True),
            {"event": "session", "task_id": OTHER, "epoch": 1},
            _modern("note", "op-1"),
            {"event": "session", "task_id": TASK, "epoch": 2},
        ]
        self.fixture(events, [_row("done", "op-0"), _row("note", "op-1")], 2)
        view = self.ledger.decision_snapshot()
        self.assertTrue(view.source_proven)
        self.assertEqual(view._unverified, frozenset())
        self.assertTrue(view.terminal_is_proven(TASK, "done"))

    def test_annotation_envelope_is_not_a_session_observation(self):
        events = [
            _modern("done", "op-0", verdict="pass", acceptance_ok=True),
            {"event": "session", "task_id": OTHER, "actor": "foreman",
             "detail": {"op_id": "op-1"}},
        ]
        self.fixture(events, [_row("done", "op-0")], 0)
        view = self.ledger.decision_snapshot()
        # A session envelope is not an observation, so it stays unverified;
        # it is not a source event, so it cannot poison the source proof.
        self.assertTrue(view.source_proven)
        self.assertIn((OTHER, "session"), view._unverified)
        self.assertFalse(Ledger._is_annotation(
            {"event": "session", "actor": "foreman", "detail": {"op_id": "op-1"}}))


class LegacyReceiptTests(_Shape):
    def _mark_pair(self, with_second_row=True):
        """Two isolation marks share one six-field key; only the last row survived."""
        events = [
            _modern("final_unproven", "op-first", final="/repo/a", sha256=None,
                    reason="unattributed_change"),
            _modern("final_unproven", "op-last", final="/repo/b", sha256=None,
                    reason="unattributed_change"),
        ]
        rows = [_row("final_unproven", "op-last")] if with_second_row else []
        self.fixture(events, rows, 0)
        return events, rows

    def test_later_persisted_mark_covers_orphaned_mark_of_same_group(self):
        self._mark_pair()
        view = self.ledger.decision_snapshot()
        self.assertTrue(view.source_proven)
        self.assertEqual(view._unproven_tasks, frozenset())

    def test_orphaned_mark_without_any_later_row_stays_unproven(self):
        self._mark_pair(with_second_row=False)
        self.assertFalse(self.ledger.decision_snapshot().source_proven)

    def test_sibling_manifest_item_is_not_covered_by_a_mark(self):
        events, rows = self._mark_pair()
        # Same six-field key as the marks is impossible for a different event,
        # but a sibling accepted_version item must not borrow the mark's proof.
        events.append(_modern("accepted_version", "op-item", final="/repo", rel="a.md",
                             commit_id="c1", kind="file", exists=True, sha256="a" * 64))
        self.fixture(events, rows, 0)
        view = self.ledger.decision_snapshot()
        self.assertFalse(view.source_proven)
        self.assertIn((TASK, "accepted_version"), view._unverified)


class RetryAncestryTests(_Shape):
    def test_valid_receipt_bounds_the_historical_ancestry_list(self):
        base = _row("heartbeat", "op-0")
        self.assertTrue(Ledger._valid_receipt(dict(base, retry_of_op_ids=["x"] * _MAX_RETRY_OF_OP_IDS)))
        self.assertFalse(Ledger._valid_receipt(dict(base, retry_of_op_ids=["x"] * (_MAX_RETRY_OF_OP_IDS + 1))))
        self.assertFalse(Ledger._valid_receipt(dict(base, retry_of_op_ids=["x", 7])))
        self.assertFalse(Ledger._valid_receipt(dict(base, retry_of_op_ids="x")))

    def test_compact_receipt_only_drops_the_ancestry_field(self):
        row = _row("heartbeat", "op-0", retry_of_op_ids=["a", "b"], superseded_reason="x")
        out = Ledger._compact_receipt(row)
        self.assertNotIn("retry_of_op_ids", out)
        for key in ("op_id", "event", "outcome", "superseded_reason"):
            self.assertEqual(out[key], row[key])
        plain = _row("heartbeat", "op-1")
        self.assertIs(Ledger._compact_receipt(plain), plain)

    def test_historical_table_is_accepted_read_only_and_compacted_on_next_write(self):
        events = [
            _modern("done", "op-0", verdict="pass", acceptance_ok=True),
            {"event": "session", "task_id": OTHER, "epoch": 1},
        ]
        rows = [_row("done", "op-0", retry_of_op_ids=["ancestor-%d" % i for i in range(64)])]
        self.fixture(events, rows, 0)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        self.assertTrue(any(r.get("retry_of_op_ids") for r in self.ledger._read_receipts()))
        before = self.ledger._receipt_path().read_bytes()
        Ledger(self.path).append("note", OTHER, text="unrelated")
        rows = Ledger(self.path)._read_receipts()
        self.assertFalse(any(r.get("retry_of_op_ids") for r in rows))
        self.assertNotEqual(self.ledger._receipt_path().read_bytes(), before)
        self.assertEqual(Ledger(self.path).receipt_state(), ReceiptState.OK)
        self.assertTrue(Ledger(self.path).decision_snapshot().source_proven)

    def test_pre_anchor_session_line_does_not_invent_a_boundary(self):
        events = [
            {"event": "attempt", "task_id": TASK, "epoch": 1},
            _modern("done", "op-0", verdict="pass", acceptance_ok=True),
            {"event": "session", "task_id": OTHER, "epoch": 1},
        ]
        rows, state = self.ledger._resolve_receipts(
            events, [_row("done", "op-0")], ReceiptState.PRE_ANCHOR)
        self.assertEqual(state, ReceiptState.OK)
        self.assertEqual(rows[0]["legacy_event_count"], 1)


if __name__ == "__main__":
    unittest.main()
