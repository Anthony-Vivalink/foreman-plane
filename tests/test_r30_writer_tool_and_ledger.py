"""R30-FIX: CLI writer-receipt tool, legacy index sharing, real-ledger shape drill.

Covers review arch_review_deepseek_v4pro_r29_20261224.md §7 items 1-3:

1. ``foreman-plane write file SRC DST`` and ``foreman-plane write tree SRC DST``
   (``foreman_plane.cli:main``) wrap ``write_direct_bytes`` / ``write_direct_tree``
   over the inherited ``FOREMAN_WRITE_RECEIPT_FD`` so a shell execution body can
   write a file or sync a tree like ``cp`` while leaving writer receipts.
   Preflight checks the fd *before* opening any destination; without a valid
   descriptor or without using the tool, writes stay ``unattributed``.
2. ``DecisionSnapshot._index_proofs`` delegates legacy receipt indexing to
   ``Ledger._legacy_receipt_index`` (marker-safe), proven by spy and equivalence
   assertions.
3. Real-ledger shape fixture (boundary == first_modern, pre_anchor=0, bare legacy
   actor/detail envelopes, session annotations, residual legacy receipt rows)
   plus an opt-out read-only drill on the production ledger verifying receipts_ok,
   source_proven, and zero sha256 change of ledger/receipts/anchor.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = str(ROOT / "src")
sys.path.insert(0, SRC_ROOT)

import test_r25_authorized_direct_directories as tree_case  # noqa: E402
from foreman_plane import cli  # noqa: E402
from foreman_plane.isolation import Isolation  # noqa: E402
from foreman_plane.ledger import (  # noqa: E402
    Ledger, ReceiptState, WriteOutcome,
)
from foreman_plane.runner import Dispatcher, Runner  # noqa: E402

REAL_HOME = Path(
    os.environ.get("FOREMAN_HOME") or (Path.home() / "foreman-tasks" / "home")
)
REAL_LEDGER = REAL_HOME / "ledger.jsonl"
REAL_RECEIPTS = REAL_HOME / "ledger.jsonl.receipts.json"
REAL_ANCHOR = REAL_HOME / "ledger.jsonl.receipts.json.synced"


def _read_fd_pipe():
    r, w = os.pipe()
    os.set_inheritable(w, True)
    return r, w


class WriterToolUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_missing_or_closed_fd_fails_before_touching_destination(self) -> None:
        dst = self.dir / "out.md"
        dst.write_bytes(b"ORIGINAL")
        src = self.dir / "src.md"
        src.write_bytes(b"NEW")
        with mock.patch.dict(os.environ, {}, clear=True):
            rc = cli.main(["write", "file", str(src), str(dst)])
        self.assertEqual(rc, cli.EXIT_ERROR)
        self.assertEqual(dst.read_bytes(), b"ORIGINAL")

        # Env var present but descriptor is not open (the classic bare-attempt shell).
        with mock.patch.dict(os.environ, {"FOREMAN_WRITE_RECEIPT_FD": "93"}):
            rc = cli.main(["write", "file", str(src), str(dst)])
        self.assertEqual(rc, cli.EXIT_ERROR)
        self.assertEqual(dst.read_bytes(), b"ORIGINAL")
        self.assertFalse((self.dir / "new_out.md").exists())
        with mock.patch.dict(os.environ, {"FOREMAN_WRITE_RECEIPT_FD": "93"}):
            rc = cli.main(["write", "file", str(src), str(self.dir / "new_out.md")])
        self.assertEqual(rc, cli.EXIT_ERROR)
        self.assertFalse((self.dir / "new_out.md").exists())

    def test_file_and_tree_emit_valid_receipts_and_do_not_delete(self) -> None:
        r, w = _read_fd_pipe()
        try:
            with mock.patch.dict(os.environ, {"FOREMAN_WRITE_RECEIPT_FD": str(w)}):
                src = self.dir / "src.md"
                src.write_bytes(b"HELLO RECEIPT\n")
                dst = self.dir / "nested" / "out.md"
                self.assertEqual(cli.main(["write", "file", str(src), str(dst)]), 0)
                self.assertEqual(dst.read_bytes(), b"HELLO RECEIPT\n")

                # stdin mode
                dst_stdin = self.dir / "stdin.md"
                with mock.patch.object(sys, "stdin") as fake_stdin:
                    fake_stdin.buffer.read.return_value = b"FROM STDIN\n"
                    self.assertEqual(
                        cli.main(["write", "file", "-", str(dst_stdin)]), 0,
                    )
                self.assertEqual(dst_stdin.read_bytes(), b"FROM STDIN\n")

                src_tree = self.dir / "pkg_src"
                (src_tree / "sub").mkdir(parents=True)
                (src_tree / "__pycache__").mkdir()
                (src_tree / "a.py").write_bytes(b"A = 1\n")
                (src_tree / "sub" / "b.py").write_bytes(b"B = 2\n")
                (src_tree / "__pycache__" / "a.pyc").write_bytes(b"\x00pyc")
                (src_tree / "old.py.bak-1").write_bytes(b"BAK")
                dst_tree = self.dir / "pkg_dst"
                dst_tree.mkdir()
                (dst_tree / "keep_untouched.py").write_bytes(b"KEEP = 1\n")
                self.assertEqual(
                    cli.main(["write", "tree", str(src_tree), str(dst_tree)]), 0,
                )
                self.assertEqual((dst_tree / "a.py").read_bytes(), b"A = 1\n")
                self.assertEqual((dst_tree / "sub" / "b.py").read_bytes(), b"B = 2\n")
                self.assertFalse((dst_tree / "__pycache__").exists())
                self.assertFalse((dst_tree / "old.py.bak-1").exists())
                self.assertEqual(
                    (dst_tree / "keep_untouched.py").read_bytes(), b"KEEP = 1\n",
                )
        finally:
            os.close(w)
        raw = b""
        while True:
            chunk = os.read(r, 65536)
            if not chunk:
                break
            raw += chunk
        os.close(r)
        receipts = [json.loads(line) for line in raw.splitlines() if line.strip()]
        self.assertEqual(len(receipts), 4)
        for rec in receipts:
            self.assertTrue(Isolation._valid_channel_receipt(rec))
            self.assertEqual(
                rec["sha256"], hashlib.sha256(Path(rec["path"]).read_bytes()).hexdigest(),
            )


class CliWriteToolDispatchTests(tree_case._Case):
    """End-to-end dispatch of a real external CLI body using the new tool."""

    def _run_body(self, body_python: str):
        script = self.home / "r30_body.py"
        script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {SRC_ROOT!r})\n"
            "import os, shutil, subprocess\n"
            f"src_root = {str(self.production / 'pkg_src')!r}\n"
            "os.makedirs(src_root, exist_ok=True)\n"
            f"open(os.path.join(src_root, 'old.py'), 'w').write('NEW = True\\n')\n"
            "open(os.path.join(src_root, 'new.py'), 'w').write('ADDED = True\\n')\n"
            + body_python,
            encoding="utf-8",
        )
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": f'"{sys.executable}" "{script}" {{task}}'}}}),
            encoding="utf-8",
        )
        from foreman_plane.config import load_config
        config = load_config({
            "FOREMAN_HOME": str(self.home),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
        return dispatcher, dispatcher.dispatch(self.card(), agent="writer", workdir=str(self.home))

    def test_cli_tool_file_and_tree_all_three_finals_authorized(self) -> None:
        body = (
            "from foreman_plane.cli import main\n"
            f"open({str(self.report) + '.src'!r}, 'w').write('GOOD\\n')\n"
            f"assert main(['write', 'file', {str(self.report) + '.src'!r}, {str(self.report)!r}]) == 0\n"
            f"assert main(['write', 'tree', src_root, {str(self.source)!r}]) == 0\n"
            f"assert main(['write', 'tree', src_root, {str(self.venv)!r}]) == 0\n"
        )
        _dispatcher, receipt = self._run_body(body)
        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        self.assertEqual(receipt.get("commit"), "published")
        self.assertTrue(receipt.get("acceptance_ok"), receipt.get("acceptance_reason"))
        direct = [
            c["final"] for c in receipt.get("change_classification") or []
            if c.get("class") == "authorized_direct_write"
        ]
        self.assertIn(str(self.report), direct)
        self.assertIn(str(self.source), direct)
        for c in receipt.get("change_classification") or []:
            if c.get("class") == "authorized_direct_write":
                self.assertIs(c["evidence"]["writer_verified"], True)
                self.assertEqual(c["evidence"]["attribution_basis"], "writer_receipt")

    def test_grandchild_subprocess_cli_tool_via_pass_fds_is_authorized(self) -> None:
        """Thin-shell bodies spawning python grandchildren must pass_fds the fd."""
        code_str = (
            'from foreman_plane.cli import main; '
            'raise SystemExit(main(["write", "file", "-", ' + json.dumps(str(self.report)) + ']))'
        )
        body = (
            "from foreman_plane.cli import main\n"
            f"code = {code_str!r}\n"
            "fd = int(os.environ['FOREMAN_WRITE_RECEIPT_FD'])\n"
            f"p = subprocess.run([sys.executable, '-c', code], input=b'GOOD\\n', pass_fds=(fd,), env={{**os.environ, 'PYTHONPATH': {SRC_ROOT!r}}})\n"
            "assert p.returncode == 0\n"
            f"assert main(['write', 'tree', src_root, {str(self.source)!r}]) == 0\n"
        )
        _dispatcher, receipt = self._run_body(body)
        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        classes = [c.get("class") for c in receipt.get("change_classification") or []]
        self.assertIn("authorized_direct_write", classes)

    def test_bare_cp_next_to_emitter_still_unattributed_and_refused(self) -> None:
        """No receipt-free regression: bare `cp` still fails closed."""
        body = (
            "from foreman_plane.cli import main\n"
            f"open({str(self.report) + '.src'!r}, 'w').write('GOOD\\n')\n"
            f"assert main(['write', 'file', {str(self.report) + '.src'!r}, {str(self.report)!r}]) == 0\n"
            f"subprocess.run(['cp', os.path.join(src_root, 'old.py'), {str(self.source / 'old.py')!r}], check=True)\n"
            f"subprocess.run(['cp', os.path.join(src_root, 'old.py'), {str(self.venv / 'old.py')!r}], check=True)\n"
        )
        _dispatcher, receipt = self._run_body(body)
        classes = [c.get("class") for c in receipt.get("change_classification") or []]
        self.assertIn("authorized_direct_write", classes)  # report had a receipt
        self.assertIn("unattributed", classes)             # cp'd dirs did not
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertNotEqual(receipt.get("commit"), "published")


class LegacyIndexSharingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = Ledger(Path(self._tmp.name) / "ledger.jsonl")

    def _fixture(self):
        events = [
            {"event": "dispatch", "task_id": "T-1", "actor": "foreman", "detail": {}},
            {"event": "running", "task_id": "T-1", "op_id": "op-1",
             "actor": "foreman", "attempt_id": "T-1-a01", "epoch": 1, "detail": {}},
        ]
        marker = Ledger._migration_marker(1, 0)
        rows = [
            marker,
            {"event": "running", "task_id": "T-1", "attempt_id": "T-1-a01",
             "epoch": 1, "commit_id": None, "op_id": "op-1", "stage": "append",
             "outcome": WriteOutcome.PERSISTED, "ts": "2026-12-24T00:00:00+00:00"},
            {"event": "dispatch", "task_id": "T-1", "attempt_id": None,
             "epoch": None, "commit_id": None, "stage": "append",
             "outcome": WriteOutcome.PERSISTED, "ts": "2026-12-23T00:00:00+00:00"},
        ]
        raw = json.dumps([marker, *rows[1:]], ensure_ascii=False, sort_keys=True).encode()
        self.ledger._receipt_path().write_bytes(raw)
        self.ledger._sync_anchor_path().write_text(
            json.dumps({"sha256": hashlib.sha256(raw).hexdigest()}), encoding="utf-8",
        )
        self.path = self.ledger.path
        self.path.write_text(
            "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8",
        )
        return rows

    def test_index_proofs_delegates_to_legacy_receipt_index(self) -> None:
        rows = self._fixture()
        expected = self.ledger._legacy_receipt_index(rows)
        self.assertTrue(expected)
        self.assertNotIn("", [k[0] for k in expected])
        # Marker carries op_id="" -> key[0] would be "" if ever indexed; must be absent.
        self.assertFalse(any(k and k[0] == "" and v.get("event") == ReceiptState.MIGRATION_EVENT
                             for k, v in expected.items()))

        calls = []
        original = self.ledger._legacy_receipt_index

        def spy(r):
            result = original(r)
            calls.append((r, result))
            return result

        self.ledger._legacy_receipt_index = spy  # type: ignore[method-assign]
        view = self.ledger.decision_snapshot()
        self.assertTrue(calls, "_index_proofs must call Ledger._legacy_receipt_index")
        self.assertEqual(calls[0][1], expected)
        self.assertTrue(view.source_proven)

    def test_helper_excludes_marker_even_if_marker_lacks_op_id(self) -> None:
        # Guards against future marker shape changes (dropping "op_id": "").
        future_marker = dict(Ledger._migration_marker(5, 0))
        future_marker.pop("op_id", None)
        legacy_row = {"event": "done", "task_id": "T-1", "ts": "t"}
        out = self.ledger._legacy_receipt_index([future_marker, legacy_row])
        self.assertEqual(len(out), 1)
        self.assertEqual(list(out.values()), [legacy_row])


def _real_shape_row(event: dict) -> dict:
    return {
        "event": event["event"],
        "task_id": event.get("task_id"),
        "attempt_id": event.get("attempt_id"),
        "epoch": event.get("epoch"),
        "commit_id": event.get("commit_id"),
        "stage": "append",
        "outcome": WriteOutcome.PERSISTED,
        "ts": event.get("ts") or "2026-12-21T07:30:15.972775+00:00",
    }


class RealLedgerShapeTests(unittest.TestCase):
    """Regression fixture derived from the production ledger's measured shape.

    Measured on 2026-12-24 (read-only): 13,171 events, migration_boundary ==
    first_modern == 9591, pre_anchor_event_count == 0, mixed zone length 0;
    events [0, 9591) are bare no-op_id envelopes (actor/detail, 95 `session`
    observations exempt); receipt table holds 3,599 rows = 1 marker + 3,556
    modern op_id rows + 42 residual legacy six-field rows.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = Ledger(Path(self._tmp.name) / "ledger.jsonl")

    def _build(self, boundary, modern_rows, extra_legacy_rows=()):
        marker = Ledger._migration_marker(boundary, 0)
        table = [marker, *modern_rows, *extra_legacy_rows]
        raw = json.dumps(table, ensure_ascii=False, sort_keys=True).encode()
        self.ledger._receipt_path().write_bytes(raw)
        self.ledger._sync_anchor_path().write_text(
            json.dumps({"sha256": hashlib.sha256(raw).hexdigest()}), encoding="utf-8",
        )
        return marker

    def _write_events(self, events):
        self.ledger.path.write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events),
            encoding="utf-8",
        )

    def _real_shaped_prefix(self):
        # Bare pre-modern legacy envelopes (actor/detail, no op_id) + session note.
        return [
            {"ts": "2026-11-10T09:41:08.931967+00:00", "event": "dispatch",
             "task_id": "T-20261110-91", "actor": "foreman", "attempt_id": None,
             "epoch": None, "acceptance": "/a.json::exit_code=0", "detail": {"agent": "selfcheck"}},
            {"ts": "2026-12-21T06:39:57+00:00", "event": "session",
             "task_id": "T-20261221-9745", "session_id": "session-1",
             "verdict": "amber", "dispatch_state": "dispatched"},
        ]

    def _modern_attempt(self, i):
        return {
            "ts": "2026-12-21T08:48:47.210013+00:00", "event": "attempt",
            "task_id": f"T-20261221-97{i:02d}", "actor": "foreman",
            "attempt_id": f"T-20261221-97{i:02d}-a01", "epoch": 1,
            "op_id": f"op-real-shape-{i}",
            "detail": {"attempt_id": f"T-20261221-97{i:02d}-a01", "epoch": 1},
        }

    def test_real_boundary_zero_mixed_zone_with_residual_legacy_receipts(self):
        prefix = self._real_shaped_prefix()
        modern = [self._modern_attempt(i) for i in range(5)]
        modern_receipts = []
        for e in modern:
            r = _real_shape_row(e)
            r["op_id"] = e["op_id"]
            modern_receipts.append(r)
        # 42 residual legacy receipt rows, as in the real table.
        legacy_rows = []
        for i in range(42):
            legacy_rows.append({
                "attempt_id": f"T-20261221-96{i:02d}-a01", "commit_id": None,
                "epoch": 1, "event": "attempt", "outcome": "persisted",
                "stage": "append", "task_id": f"T-20261221-96{i:02d}",
                "ts": "2026-12-21T07:30:15.972775+00:00",
            })
        boundary = len(prefix)
        self._build(boundary, modern_receipts, legacy_rows)
        self._write_events(prefix + modern)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        view = self.ledger.decision_snapshot()
        self.assertEqual(view.migration_boundary, boundary)
        self.assertEqual(view.migration_boundary, self.ledger._first_modern_index(self.ledger.events()))
        self.assertTrue(view.source_proven)
        self.assertEqual(len(self.ledger._legacy_receipt_index([self._migration_marker_only(boundary), *legacy_rows])), 42)

    def _migration_marker_only(self, boundary):
        return Ledger._migration_marker(boundary, 0)

    def test_real_shape_mixed_zone_opened_requires_legacy_receipts(self):
        # Open a mixed zone on the real shape: legacy bare envelope (no op_id)
        # and session observation fall between first_modern and boundary.
        prefix = self._real_shaped_prefix()
        m0 = self._modern_attempt(10)
        m1 = self._modern_attempt(11)
        legacy_envelope = {
            "ts": "2026-12-21T08:49:00.000000+00:00", "event": "refused",
            "task_id": "T-20261221-9745", "actor": "foreman",
            "attempt_id": "T-20261221-9745-a01", "epoch": 1,
            "reason": "unattributed_change", "verdict": "fail", "detail": {},
        }
        session_obs = {
            "ts": "2026-12-21T08:49:01.000000+00:00", "event": "session",
            "task_id": "T-20261221-9745", "session_id": "session-2", "verdict": "green",
        }
        events = [prefix[0], m0, legacy_envelope, session_obs, m1, *prefix[1:]]
        # indices: 0 prefix(legacy), 1 m0 (first_modern=1), 2 legacy_envelope,
        #          3 session_obs, 4 m1, 5 session_obs; boundary = 5 -> mixed [1, 5).
        boundary = 5
        modern_receipts = []
        for e in (m0, m1):
            r = _real_shape_row(e)
            r["op_id"] = e["op_id"]
            modern_receipts.append(r)
        legacy_receipt = _real_shape_row(legacy_envelope)

        # With legacy receipt -> proven; without -> not proven.
        self._build(boundary, modern_receipts, [legacy_receipt])
        self._write_events(events)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        view = self.ledger.decision_snapshot()
        self.assertTrue(view.source_proven)
        self.assertIn(2, view._proven)
        self.assertIn(3, view._proven)  # session observation exempt in mixed zone

        self._build(boundary, modern_receipts, [])
        self._write_events(events)
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
        self.assertFalse(self.ledger.decision_snapshot().source_proven)


@unittest.skipUnless(
    REAL_LEDGER.exists() and REAL_RECEIPTS.exists() and REAL_ANCHOR.exists(),
    "production ledger snapshot files are not present on this machine",
)
class ProductionLedgerReadOnlyDrillTests(unittest.TestCase):
    def test_real_ledger_receipts_ok_source_proven_and_zero_write(self):
        def digests():
            return tuple(
                hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (REAL_LEDGER, REAL_RECEIPTS, REAL_ANCHOR)
            )

        before = digests()
        ledger = Ledger(REAL_LEDGER)
        self.assertEqual(ledger.receipt_state(), ReceiptState.OK)
        view = ledger.decision_snapshot()
        self.assertTrue(view.source_proven)
        events = ledger.events()
        first_modern = ledger._first_modern_index(events)
        self.assertEqual(view.migration_boundary, 9591)
        self.assertEqual(first_modern, view.migration_boundary)
        self.assertGreater(len(events), view.migration_boundary)
        self.assertEqual(digests(), before, "read-only drill must not write any of the 3 files")


if __name__ == "__main__":
    unittest.main()
