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
    def _mixed(self, boundary, with_rows=True, count=12):
        # 0-1: legacy prefix, no op_id (one of them a session observation).
        events = [
            {"event": "attempt", "task_id": TASK, "epoch": 1},
            {"event": "session", "task_id": TASK, "epoch": 1},
        ]
        # 2..: modern prefix starts at index 2; boundary can sit inside it.
        for i in range(count):
            events.append(_modern("heartbeat", "op-%d" % i))
        rows = [_row("heartbeat", "op-%d" % i) for i in range(count)] if with_rows else []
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

    def test_mixed_zone_has_no_magic_slack_limit(self):
        # R29-FIX (M2): 9 (and far more) fully-proven mixed rows are readable.
        self._mixed(2 + 9)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        self.assertTrue(self.ledger.decision_snapshot().source_proven)
        self._mixed(2 + 40, count=45)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        self.assertTrue(self.ledger.decision_snapshot().source_proven)

    def test_ninth_mixed_line_without_receipt_is_still_unknown(self):
        self._mixed(2 + 9, with_rows=False)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
        self.assertFalse(self.ledger.decision_snapshot().source_proven)

    def test_mixed_zone_no_id_source_envelope_requires_legacy_receipt(self):
        # Repro from review Major 2: modern op-0, no-op_id final_unproven
        # envelope with actor/detail, modern op-1, boundary=2.
        for kind, extra in (
            ("final_unproven", {"final": "/repo/a.md", "sha256": None}),
            ("accepted_version", {"final": "/repo/a.md", "rel": "a.md",
                                  "kind": "file", "exists": True, "sha256": "a" * 64}),
        ):
            with self.subTest(kind=kind):
                events = [
                    _modern("note", "op-0"),
                    _event(kind, actor="foreman", detail={"legacy": True}, **extra),
                    _modern(kind, "op-1", **extra),
                ]
                modern_rows = []
                for e in events:
                    if "op_id" not in e:
                        continue
                    r = _row(e["event"], e["op_id"],
                             commit_id=e.get("commit_id"))
                    if e["event"] == "accepted_version":
                        r["source_digest"] = Ledger._source_digest(e)
                    modern_rows.append(r)
                self.fixture(events, modern_rows, 2)
                self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
                view = self.ledger.decision_snapshot()
                self.assertFalse(view.source_proven)
                self.assertNotIn(1, view._proven)
                self.assertFalse(view.terminal_is_proven(TASK, kind))

                # Supply a matching legacy receipt (no op_id) for the envelope:
                # now the envelope is proven by its own receipt, not the marker.
                legacy_row = _row(kind, None, commit_id=events[1].get("commit_id"))
                if kind == "accepted_version":
                    legacy_row["source_digest"] = Ledger._source_digest(events[1])
                self.fixture(events, [*modern_rows, legacy_row], 2)
                self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
                view = self.ledger.decision_snapshot()
                self.assertIn(1, view._proven)
                self.assertTrue(view.source_proven)

                # _index_proofs itself (called with non-empty rows and OK state
                # but WITHOUT the legacy receipt row) must also refuse to
                # blanket-prove the no-ID source envelope.
                view.receipt_state = ReceiptState.OK
                view._index_proofs([Ledger._migration_marker(2, 0), *modern_rows])
                self.assertNotIn(1, view._proven)
                self.assertFalse(view.source_proven)
                self.assertIn((TASK, kind), view._unverified)

    def test_mixed_zone_session_observation_exempt_and_envelope_untrusted(self):
        events = [
            _modern("note", "op-0"),
            {"event": "session", "task_id": TASK, "epoch": 1},  # pure observation
            {"event": "session", "task_id": OTHER, "epoch": 1,
             "actor": "foreman", "detail": {"note": "envelope"}},  # session envelope
            _modern("note", "op-1"),
        ]
        modern_rows = [_row("note", "op-0"), _row("note", "op-1")]
        self.fixture(events, modern_rows, 4)
        # Session observation is skipped, session envelope lacks its legacy
        # receipt -> not proven by marker, table fails closed.
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
        view = self.ledger.decision_snapshot()
        self.assertFalse(view.source_proven)
        self.assertNotIn(2, view._proven)

        legacy_env = _row("session", None, task_id=OTHER, attempt_id=None, epoch=1)
        self.fixture(events, [*modern_rows, legacy_env], 4)
        view = self.ledger.decision_snapshot()
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        self.assertIn(1, view._proven)
        self.assertIn(2, view._proven)  # proven by its own matched legacy receipt
        self.assertTrue(view.source_proven)

        # Post-boundary session envelope (boundary=2, first_modern=0): not
        # annotation, stays unverified, and is not source proof.
        self.fixture(events, modern_rows, 2)
        view = self.ledger.decision_snapshot()
        self.assertIn((OTHER, "session"), view._unverified)
        self.assertNotIn(2, view._proven)
        self.assertTrue(view.source_proven)

    def test_pre_modern_legacy_envelopes_remain_covered_by_marker(self):
        # Pure legacy prefix before first_modern keeps marker migration even
        # when actor/detail envelopes lack op_id and legacy rows.
        events = [
            {"event": "done", "task_id": OTHER, "epoch": 1,
             "actor": "foreman", "detail": {"epoch": 1}, "verdict": "pass"},
            _modern("note", "op-0"),
            {"event": "note", "task_id": TASK, "epoch": 1,
             "actor": "foreman", "detail": {"in": "mixed"}},  # mixed-zone envelope
        ]
        self.fixture(events, [_row("note", "op-0")], 3)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
        self.assertFalse(self.ledger.decision_snapshot().source_proven)
        # Same prefix without the unproven mixed-zone envelope is OK.
        self.fixture(events[:2], [_row("note", "op-0")], 2)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        self.assertTrue(self.ledger.decision_snapshot().source_proven)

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
    def test_valid_receipt_has_no_fixed_ancestry_length_cap(self):
        base = _row("heartbeat", "op-0")
        self.assertTrue(Ledger._valid_receipt(dict(base, retry_of_op_ids=["x"] * 1024)))
        self.assertTrue(Ledger._valid_receipt(dict(base, retry_of_op_ids=["x"] * 1025)))
        self.assertTrue(Ledger._valid_receipt(dict(base, retry_of_op_ids=["x"] * 4096)))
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
        # Build a real 65-row predecessor chain so the 64 listed ancestors of
        # the head row are genuinely reconstructible from replaces_op_id.
        self._chain_fixture(65)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        self.assertTrue(any(r.get("retry_of_op_ids") for r in self.ledger._read_receipts()))
        before = self.ledger._receipt_path().read_bytes()
        Ledger(self.path).append("note", TASK, attempt_id=TASK + "-a01",
                                 epoch=1, text="unrelated")
        rows = Ledger(self.path)._read_receipts()
        self.assertFalse(any(r.get("retry_of_op_ids") for r in rows))
        self.assertNotEqual(self.ledger._receipt_path().read_bytes(), before)
        self.assertEqual(Ledger(self.path).receipt_state(), ReceiptState.OK)
        self.assertTrue(Ledger(self.path).decision_snapshot().source_proven)

    def _chain_fixture(self, depth):
        """Build a historical R25-style table of ``depth`` linked note ops.

        Each row carries both the direct links and the redundant
        ``retry_of_op_ids`` ancestor array (length up to depth - 1).
        """
        events = []
        rows = []
        for i in range(depth):
            op_id = "op-%d" % i
            events.append(_modern("note", op_id, seq=i))
            row = _row("note", op_id)
            if i > 0:
                row["replaces_op_id"] = "op-%d" % (i - 1)
            if i + 1 < depth:
                row["superseded_by_op_id"] = "op-%d" % (i + 1)
            row["retry_of_op_ids"] = ["op-%d" % j for j in range(i - 1, -1, -1)]
            rows.append(row)
        self.fixture(events, rows, 0)
        return events, rows

    def test_1025_level_history_read_retry_compact_and_cross_instance(self):
        depth = 1026  # top row has 1025 ancestors (> the retired 1024 cap)
        self._chain_fixture(depth)
        ledger_a = Ledger(self.path)
        self.assertEqual(ledger_a.receipt_state(), ReceiptState.OK)
        snap_a = ledger_a.decision_snapshot()
        self.assertTrue(snap_a.source_proven)
        self.assertFalse(snap_a.has_unproven_operation(TASK))
        self.assertIn(depth - 1, snap_a._proven)
        self.assertNotIn(0, snap_a._proven)

        # Cross-instance read-only agreement before compaction.
        snap_b = Ledger(self.path).decision_snapshot()
        self.assertEqual(snap_b._proven, snap_a._proven)
        self.assertEqual(snap_b.source_proven, snap_a.source_proven)

        # A real retry/append triggers chain-verified compaction and links a
        # fresh direct predecessor without copying retry_of_op_ids.
        ledger_a.append("note", TASK, attempt_id=TASK + "-a01", epoch=1, text="after-1025")
        stored = ledger_a._read_receipts()
        self.assertFalse(any("retry_of_op_ids" in r for r in stored))
        by_id = {r["op_id"]: r for r in stored if r.get("op_id")}
        last_event = Ledger(self.path).events(strict=True)[-1]
        last_op = last_event["op_id"]
        # Walk the entire post-compaction chain from the newest operation.
        chain = []
        cur = by_id[last_op]
        while cur.get("replaces_op_id"):
            pred = cur["replaces_op_id"]
            self.assertEqual(by_id[pred]["superseded_by_op_id"], cur["op_id"])
            chain.append(pred)
            cur = by_id[pred]
        self.assertEqual(len(chain), depth)  # all 1026 predecessors recoverable

        for cls_ledger in (Ledger(self.path), Ledger(self.path)):
            self.assertEqual(cls_ledger.receipt_state(), ReceiptState.OK)
            view = cls_ledger.decision_snapshot()
            self.assertTrue(view.source_proven)
            self.assertFalse(view.has_unproven_operation(TASK))
            self.assertTrue(view.write_is_proven(
                TASK, "note", last_event.get("attempt_id"),
                last_event.get("epoch"), last_event.get("commit_id"),
                op_id=last_op,
            ))
            self.assertEqual(len(chain), depth)

    def test_compaction_keeps_ancestry_when_chain_cannot_reconstruct_it(self):
        events, rows = self._chain_fixture(8)
        # Row 3 claims an ancestor "ghost-op" that is not in its link chain.
        rows[3]["retry_of_op_ids"] = list(rows[3]["retry_of_op_ids"]) + ["ghost-op"]
        # Corrupt a mid-chain back-link on row 5 so its chain is broken too.
        rows[4]["superseded_by_op_id"] = "op-99"
        self.fixture(events, rows, 0)
        ledger = Ledger(self.path)
        self.assertEqual(ledger.receipt_state(), ReceiptState.OK)
        ledger.append("note", TASK, text="trigger")
        stored = ledger._read_receipts()
        by_id = {r["op_id"]: r for r in stored if r.get("op_id")}
        # Unverifiable rows retain retry_of_op_ids (audit never silently lost).
        self.assertIn("retry_of_op_ids", by_id["op-3"])
        self.assertIn("ghost-op", by_id["op-3"]["retry_of_op_ids"])
        # Verifiable rows (incl. long lists on clean chains) are compacted.
        self.assertNotIn("retry_of_op_ids", by_id["op-1"])
        self.assertEqual(ledger.receipt_state(), ReceiptState.OK)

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
