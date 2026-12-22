"""R24 review §3/§5.1: real old writers, real append faults, fresh readers."""

from __future__ import annotations

import json
import subprocess
import sys
from types import ModuleType
from unittest import mock

from test_r23_unproven_release import DEP, NEXT, REAL_FSYNC, ROOT, TASK, _Base

from foreman_plane.ledger import Ledger, LedgerRepairError, ReceiptState, WriteOutcome


# Immutable blobs of src/foreman_plane/ledger.py at 8b7fec7 and beb732e.
# Run the actual writers in memory, not a reimplementation of their formats.
R22 = "d2df8fc2384f5b3797e7e1fad278ee8712ac00be"
R23 = "3392a56154d82d54b5e931a439370445e580a126"


R23_RUNNER = "a12044bfcea28d9b222ab0f47818a72d51f1e95c"


def _historical(blob: str) -> ModuleType:
    source = subprocess.check_output(["git", "cat-file", "blob", blob], cwd=ROOT)
    module = ModuleType("foreman_plane._old_ledger")
    module.__package__ = "foreman_plane"
    with mock.patch.dict(sys.modules, {module.__name__: module}):
        exec(compile(source, f"historical-{blob}.py", "exec"), vars(module))
    return module


class UpgradeTests(_Base):
    def _old_pass(self, blob):
        old = _historical(blob).Ledger(self.path)
        old.append("attempt", DEP, epoch=1)
        old.append("blocked", NEXT, depends_on=[DEP])
        # R23 keeps only the last receipt of a repeated key.
        old.append("heartbeat", DEP, epoch=1, lease_s=10)
        old.append("heartbeat", DEP, epoch=1, lease_s=30)
        record = old.append("done", DEP, **self.done_fields(commit_id="c1"))
        self.assertTrue(old.is_dependency_satisfied(DEP))
        return record

    def test_r23_read_only_then_upgrade_and_new_generation(self):
        record = self._old_pass(R23)
        receipts = self.ledger._receipt_path()
        before = receipts.read_bytes()
        self.allowed(Ledger(self.path))
        self.assertTrue(Ledger(self.path).write_is_proven(
            DEP, "done", None, 1, "c1", record["op_id"]
        ))
        self.assertFalse(self.ledger._sync_anchor_path().exists())
        self.assertEqual(receipts.read_bytes(), before)
        Ledger(self.path).append("note", TASK)
        self.assertTrue(self.ledger._sync_anchor_path().exists())
        self.allowed(Ledger(self.path))
        Ledger(self.path).append("attempt", DEP, attempt_id="a2", epoch=2)
        self.blocked(Ledger(self.path))
        Ledger(self.path).append("done", DEP, **self.done_fields(attempt_id="a2", epoch=2))
        self.allowed(Ledger(self.path))

    def test_r23_full_generation_needs_an_independent_closed_version(self):
        cls = _historical(R23_RUNNER).Dispatcher
        plane = object.__new__(cls)
        plane.ledger = _historical(R23).Ledger(self.path)
        plane.ledger.append("attempt", DEP, epoch=1, attempt_id="a1")
        files = {"a": "a" * 64, "b": "b" * 64}
        version = {"files": {}, "dirs": {"/repo": files}}
        manifest = {"/repo": {"kind": "dir", "exists": True, "files": files}}
        commit = plane._commit_id(DEP, "a1", 1, version)
        self.assertTrue(plane._close_accepted_version(DEP, "a1", 1, version, manifest, commit_id=commit))
        first = plane.ledger.events()[1]
        self.assertFalse(Ledger(self.path).decision_snapshot().source_proven)
        plane.ledger.append("done", DEP, epoch=1, attempt_id="a1", verdict="pass",
                            acceptance_ok=True, commit_id=commit, commit="published", published_version=version)
        for _ in range(2):
            view = Ledger(self.path).decision_snapshot()
            self.assertTrue(view.source_proven)
            self.assertTrue(view.is_dependency_satisfied(DEP))
            self.assertFalse(view.write_is_proven(DEP, "accepted_version", "a1", 1, commit, first["op_id"]))
            Ledger(self.path).append("note", TASK)
        self.path.write_bytes(self.path.read_bytes().replace(b"a" * 64, b"c" * 64, 1))
        self.assertFalse(Ledger(self.path).decision_snapshot().source_proven)

    def test_r23_mismatched_receipt_cannot_be_upgraded(self):
        self._old_pass(R23)
        receipts = self.ledger._receipt_path()
        rows = json.loads(receipts.read_bytes())
        rows[-1]["op_id"] = "another-write"
        receipts.write_text(json.dumps(rows))
        before = receipts.read_bytes()
        self.blocked(Ledger(self.path))
        with self.assertRaises(LedgerRepairError):
            Ledger(self.path).append("note", TASK)
        self.assertEqual(receipts.read_bytes(), before)

    def test_r22_with_receipts_stays_readable_and_writable(self):
        self._old_pass(R22)
        self.allowed(Ledger(self.path))
        Ledger(self.path).append("note", TASK)
        self.allowed(Ledger(self.path))
        self.assertTrue(Ledger(self.path).write_is_proven(DEP, "done", None, 1, "c1"))

    def test_r22_failed_pass_copied_without_table_never_becomes_legacy(self):
        old_module = _historical(R22)
        self.seed()
        old = old_module.Ledger(self.path)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(old_module.LedgerRepairError):
                old.append("done", DEP, **self.done_fields())
        self.blocked(Ledger(self.path))
        self.assertTrue(old._receipt_path().exists())
        copy = self.path.with_name("copy.jsonl")
        copy.write_bytes(self.path.read_bytes())
        self.assertEqual(Ledger(copy).receipt_state(), ReceiptState.UNKNOWN)
        self.blocked(Ledger(copy))
        with self.assertRaises(LedgerRepairError):
            Ledger(copy).append("note", TASK)
        self.assertFalse(Ledger(copy)._receipt_path().exists())
        self.blocked(Ledger(copy))

    def test_modern_missing_table_or_anchor_does_not_downgrade(self):
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))
        for path in (self.ledger._sync_anchor_path(), self.ledger._receipt_path()):
            path.unlink()
            self.blocked(Ledger(self.path))
            with self.assertRaises(LedgerRepairError):
                Ledger(self.path).append("note", TASK)


class PublicationTests(_Base):
    def _fault(self, failures):
        self.seed()
        calls = []
        seen = []

        def fsync(fd):
            calls.append(fd)
            if len(calls) in failures:
                seen.append(len(calls))
                other = Ledger(self.path)
                self.assertEqual(other.receipt_state(), ReceiptState.UNKNOWN)
                self.assertFalse(other.write_is_proven(DEP, "done", None, 1))
                self.blocked(other)
                raise OSError("sync fault")
            return REAL_FSYNC(fd)

        with mock.patch("foreman_plane.ledger._OS_FSYNC", side_effect=fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields())
        self.assertEqual(seen, failures)
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        for led in (self.ledger, Ledger(self.path)):
            self.assertFalse(led.write_is_proven(DEP, "done", None, 1))
            self.blocked(led)

    def test_anchor_directory_fsync_and_retry_from_another_writer(self):
        self._fault([8])
        Ledger(self.path).append("done", DEP, **self.done_fields())
        self.allowed(self.ledger)
        self.allowed(Ledger(self.path))

    def test_failed_anchor_and_failed_rollback_remain_fenced(self):
        self._fault([8, 9])
        with self.assertRaises(LedgerRepairError):
            Ledger(self.path).append("note", TASK)
        self.blocked(Ledger(self.path))

    def test_real_short_cancel_then_real_retry(self):
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))
        before = self.path.stat().st_size
        real_open = open

        def short(path, mode="r", *args, **kwargs):
            stream = real_open(path, mode, *args, **kwargs)
            if path == self.path and mode == "a":
                write = stream.write

                def partial(text):
                    write(text[:15])
                    stream.flush()
                    raise OSError("partial cancel")

                stream.write = partial
            return stream

        with mock.patch("builtins.open", side_effect=short):
            with self.assertRaises(LedgerRepairError):
                self.ledger.cancel(DEP)
        self.assertEqual(self.path.stat().st_size - before, 15)
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        self.assertEqual(Ledger(self.path)._read_receipts()[-1]["outcome"], WriteOutcome.WRITTEN_PENDING)
        self.blocked(Ledger(self.path))
        Ledger(self.path).cancel(DEP)
        self.assertEqual(self.ledger.state_of(DEP)["status"], "cancelled")
        self.assertTrue(self.ledger.write_is_proven(DEP, "cancelled"))
        self.blocked(self.ledger)

    def test_complete_cancel_followed_by_fragment_is_preserved(self):
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))
        with self.path.open("ab") as stream:
            stream.write(json.dumps({"event": "cancelled", "task_id": DEP}).encode() + b"{")
        before = self.path.read_bytes()
        self.blocked(Ledger(self.path))
        with self.assertRaises(LedgerRepairError):
            Ledger(self.path).append("note", TASK)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.ledger.quarantine_path().exists())


class CurrentOperationTests(_Base):
    def test_same_commit_old_success_does_not_prove_new_failure(self):
        self.seed()
        first = self.ledger.append("done", DEP, **self.done_fields(commit_id="c1", verdict="fail"))
        op = first["op_id"]
        self.assertTrue(Ledger(self.path).write_is_proven(DEP, "done", None, 1, "c1", op))
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields(commit_id="c1"))
        for led in (self.ledger, Ledger(self.path)):
            self.assertFalse(led.write_is_proven(DEP, "done", None, 1, "c1"))
            self.assertFalse(led.write_is_proven(DEP, "done", None, 1, "c1", op))
            self.assertFalse(led.decision_snapshot().terminal_is_proven(DEP, "done"))
            self.blocked(led)
        new = Ledger(self.path).append("done", DEP, **self.done_fields(commit_id="c1"))
        self.assertTrue(self.ledger.write_is_proven(DEP, "done", None, 1, "c1", new["op_id"]))
        self.allowed(self.ledger)
        self.allowed(Ledger(self.path))

    def test_single_candidate_commit_and_task_are_mandatory_even_for_legacy(self):
        self.seed()
        with self.path.open("a") as stream:
            stream.write(json.dumps({"event": "done", "task_id": DEP, **self.done_fields(commit_id="c1")}) + "\n")
        for op in (None, "modern"):
            if op:
                op = self.ledger.append("done", DEP, **self.done_fields(commit_id="c1"))["op_id"]
            led = Ledger(self.path)
            self.assertTrue(led.write_is_proven(DEP, "done", None, 1, "c1", op))
            self.assertFalse(led.write_is_proven(TASK, "done", None, 1, "c1", op))
            self.assertFalse(led.write_is_proven(DEP, "done", None, 1, "c2", op))
            self.assertFalse(led.write_is_proven(DEP, "done", None, 1, "c2"))
            self.assertFalse(led.write_is_proven(DEP, "done", None, 1))

    def test_new_attempt_resets_old_proofs_and_ignores_late_receipts(self):
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("note", DEP)
        self.blocked(Ledger(self.path))
        Ledger(self.path).append("attempt", DEP, epoch=2, attempt_id="a2")
        self.blocked(Ledger(self.path))
        self.assertFalse(self.ledger.write_is_proven(DEP, "done", None, 1))
        self.assertIsNone(self.ledger.decision_snapshot().effective_operation(DEP, "done"))
        valid = self.ledger.append("done", DEP, **self.done_fields(epoch=2, attempt_id="a2"))
        self.allowed(Ledger(self.path))
        for attempt, epoch in (("a1", 1), ("wrong", 2)):
            Ledger(self.path).append("done", DEP, attempt_id=attempt, epoch=epoch, verdict="fail")
            snap = Ledger(self.path).decision_snapshot()
            self.assertEqual(snap.effective_operation(DEP, "done"), valid)
            self.assertTrue(snap.write_is_proven(DEP, "done", "a2", 2, op_id=valid["op_id"]))
            self.assertFalse(snap.write_is_proven(DEP, "done", attempt, epoch))
            self.allowed(Ledger(self.path))

    def test_source_proof_tracks_intents_and_exact_items_across_generations(self):
        self.seed()
        fields = {"epoch": 1, "commit_id": "c1", "final": "/repo", "rel": "a"}
        self.assertTrue(self.ledger.decision_snapshot().source_proven)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("accepted_version", DEP, **fields)
        other = Ledger(self.path)
        other.append("accepted_version", DEP, **dict(fields, rel="b"))
        other.append("attempt", DEP, epoch=2, attempt_id="a2")
        self.assertFalse(Ledger(self.path).decision_snapshot().source_proven)
        other.append("accepted_version", DEP, **fields)
        self.assertTrue(self.ledger.decision_snapshot().source_proven)
        mark = dict(fields, mark_seq=10)
        self.assertIsNotNone(other.record_write_intent(DEP, "final_proven", mark))
        other.append("final_proven", DEP, **dict(mark, mark_seq=11))
        self.assertFalse(Ledger(self.path).decision_snapshot().source_proven)
        other.append("final_proven", DEP, **mark)
        self.assertTrue(self.ledger.decision_snapshot().source_proven)

    def test_missing_identity_cannot_complete_a_live_attempt(self):
        self.seed()
        self.ledger.append("attempt", DEP, attempt_id="a2", epoch=2)
        for fields in ({}, {"epoch": 2}, {"attempt_id": "a2"}):
            Ledger(self.path).append("done", DEP, verdict="pass", **fields)
            self.assertIsNone(self.ledger.decision_snapshot().effective_operation(DEP, "done"))
            self.blocked(Ledger(self.path))
        Ledger(self.path).append("done", DEP, **self.done_fields(epoch=2, attempt_id="a2"))
        self.allowed(self.ledger)

    def test_per_item_receipts_do_not_cross_replace_or_copy_ancestry(self):
        sizes = []
        for index in range(100):
            self.ledger.append("accepted_version", DEP, final="/repo", rel=f"item{index}.md",
                               commit_id="c1", attempt_id="a1", epoch=1)
            if index in (24, 49, 99):
                sizes.append(self.ledger._receipt_path().stat().st_size)
        rows = Ledger(self.path)._read_receipts()
        self.assertEqual(len([r for r in rows if r["event"] == "accepted_version"]), 100)
        self.assertFalse(any(r.get("superseded_by_op_id") or r.get("retry_of_op_ids") for r in rows))
        self.assertLess(sizes[2], 5 * sizes[0])
        for _ in range(12):
            self.ledger.append("heartbeat", TASK, epoch=1)
        rows = [r for r in Ledger(self.path)._read_receipts() if r["event"] == "heartbeat"]
        self.assertEqual(sum(bool(r.get("replaces_op_id")) for r in rows), 11)
        self.assertFalse(any(r.get("retry_of_op_ids") for r in rows))
