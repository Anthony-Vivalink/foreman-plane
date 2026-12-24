"""R29-FIX (M1/M4) — CLI direct-write attribution requires writer receipts.

R28 fell back to four-factor evidence (declared permission, snapshot delta,
in-window mtime, stage byte equality) when a CLI body emitted no receipts.
Review arch_review_kimi_k31pro_r28_20261224.md (Major 1) showed this lets an
external process impersonate the body (even for directories without any byte
match). R29 removes that fallback entirely:

* without a writer receipt, CLI direct writes stay ``unattributed`` (or go
  through stage); ``writer_verified=false`` is diagnostic only;
* the cooperative CLI writer receipt emitters ``write_direct_bytes`` and
  ``write_direct_tree`` emit per-file receipts on the private inherited
  FOREMAN_WRITE_RECEIPT_FD and are authorized with ``attribution_basis``
  ``writer_receipt`` and ``writer_verified=True``;
* silent, malformed and oversized receipt channels are distinct; a malformed
  or oversized channel fails closed;
* attribution evidence types and the three capabilities (bytes adopted,
  author proven, compensatable) are persisted in direct_write_authorized,
  done, authority/published_version and commit binding.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import test_r24_authorized_direct_write as single  # noqa: E402
import test_r25_authorized_direct_directories as tree_case  # noqa: E402
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import (  # noqa: E402
    Isolation, Target, WriteSet,
)
from foreman_plane.runner import Dispatcher, Runner  # noqa: E402

GOOD = b"GOOD\n"
SHA = hashlib.sha256(GOOD).hexdigest()
OTHER = hashlib.sha256(b"GOOD staged\n").hexdigest()


class CliShapeUnitTests(unittest.TestCase):
    """The synthetic CLI shape at the classification / witness boundary."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.iso = Isolation(self._tmp.name)
        self.final = str(Path(self._tmp.name) / "out.md")
        self.stat = {"mtime_ns": time.time_ns(), "ino": 7, "dev": 1,
                     "size": len(GOOD), "ctime_ns": time.time_ns()}
        self.start = self.stat["mtime_ns"] / 1_000_000_000.0 - 5
        self.end = self.stat["mtime_ns"] / 1_000_000_000.0 + 5
        self.basis = {
            "permission_basis": "declared_high_risk",
            "scope": "system",
            "permission": "danger-full-access",
            "permission_declared": True,
            "declared": True,
            "snapshot_readable": True,
            "snapshot_exists": False,
            "staged": str(Path(self._tmp.name) / "_stage" / "out.md"),
            "window_start": self.start,
            "window_end": self.end,
            "target_kind": "file",
            "snapshot_sha256": None,
            "live_sha256": SHA,
            "stat": self.stat,
            "mtime_ns": self.stat["mtime_ns"],
            "staged_bytes_match": True,
            "attribution_basis": "unproven",
            "acceptance_sha256": SHA,
            "acceptance_ok": True,
        }
        self.change = {
            "final": self.final, "kind": "written", "sha256": SHA,
            "stat": self.stat, "size": len(GOOD),
        }
        self.snapshot = {self.final: {"exists": False, "sha256": None,
                                      "readable": True}}
        self.write_set = WriteSet(targets=(
            Target(literal=self.final, relative=False, final=self.final,
                   key=self.final, staged=self.basis["staged"], declared=True),
        ))

    def cli_shape(self) -> None:
        """Exactly the dispatch shape of an external CLI body with no receipts."""
        self.iso._body_writes = {}
        self.iso._subprocess_body = True
        self.iso._receipt_channel_state = "silent"

    def classify(self, body_digests=(SHA,)):
        return self.iso.classify_changes(
            [self.change],
            window=(self.start, self.end),
            snapshot=self.snapshot,
            body_digests=body_digests,
            direct_writes={self.final: self.basis},
        )[0]

    def test_cli_shape_without_receipt_is_unattributed(self) -> None:
        self.cli_shape()
        self.assertTrue(self.iso._cli_body_no_receipt_channel())
        self.assertFalse(self.iso.witnessed_basis(self.final, self.basis))
        self.assertFalse(self.iso.author_proven(self.final, self.basis))
        self.assertEqual(self.iso.attribution_basis_for(self.final, self.basis),
                         "unproven")
        record = self.classify()
        self.assertEqual(record["class"], "unattributed")
        evidence = record["evidence"]
        self.assertFalse(evidence["attributed"])
        self.assertNotEqual(evidence["author"], "execution_body")
        self.assertIs(evidence["writer_verified"], False)
        self.assertNotEqual(evidence["attribution_basis"], "writer_receipt")
        self.assertIs(evidence["body_digest_match"], True)  # stage bytes diagnostic only

    def test_stage_bytes_mismatch_stays_unattributed(self) -> None:
        self.cli_shape()
        record = self.classify(body_digests=(OTHER,))
        self.assertEqual(record["class"], "unattributed")
        evidence = record["evidence"]
        self.assertIs(evidence["attributed"], False)
        self.assertIs(evidence["writer_verified"], False)
        self.assertIs(evidence["body_digest_match"], False)

    def test_out_of_window_mtime_stays_external_conflict(self) -> None:
        self.cli_shape()
        self.basis["stat"] = dict(self.stat, mtime_ns=self.stat["mtime_ns"] - 60_000_000_000)
        self.basis["mtime_ns"] = self.basis["stat"]["mtime_ns"]
        self.change["stat"] = self.basis["stat"]
        self.assertFalse(self.iso.witnessed_basis(self.final, self.basis))
        record = self.classify()
        self.assertEqual(record["class"], "external_conflict")

    def test_no_snapshot_delta_stays_unattributed(self) -> None:
        self.cli_shape()
        self.basis["snapshot_sha256"] = SHA
        self.assertFalse(self.iso.witnessed_basis(self.final, self.basis))
        record = self.classify()
        self.assertEqual(record["class"], "unattributed")

    def test_embedded_python_body_keeps_the_strict_r25_witness(self) -> None:
        self.iso._body_writes = {}  # profiler saw no write
        self.iso._subprocess_body = False
        self.iso._receipt_channel_state = "none"
        self.assertFalse(self.iso._cli_body_no_receipt_channel())
        self.assertFalse(self.iso.witnessed_basis(self.final, self.basis))
        record = self.classify()
        self.assertEqual(record["class"], "unattributed")
        self.assertIs(record["evidence"]["writer_verified"], False)

    def test_directory_four_factors_never_substitute_for_receipts(self) -> None:
        # Exact Major 1 review shape: body_digests=() and directory live bytes
        # differ from snapshot with per-item in-window stats and no receipts.
        self.cli_shape()
        directory = str(Path(self._tmp.name) / "tree")
        files = {"isolation.py": hashlib.sha256(b"SHA(EVIL)").hexdigest()}
        stats = {"isolation.py": self.stat}
        basis = dict(self.basis, target_kind="dir", live_files=files,
                     file_stats=stats, snapshot_files={"isolation.py": "old"},
                     staged_bytes_match=None, mtime_ns=self.stat["mtime_ns"])
        basis.pop("stat", None)
        basis.pop("live_sha256", None)
        basis.pop("acceptance_sha256", None)
        change = {"final": directory, "kind": "dir_written", "files": files,
                  "stats": stats}
        self.assertFalse(self.iso.witnessed_basis(directory, basis))
        record = self.iso.classify_changes(
            [change], window=(self.start, self.end), snapshot={directory: {}},
            body_digests=(), direct_writes={directory: basis},
        )[0]
        self.assertNotEqual(record["class"], "authorized_direct_write")
        self.assertEqual(record["class"], "unattributed")
        evidence = record["evidence"]
        self.assertIs(evidence["writer_verified"], False)
        self.assertFalse(evidence["attributed"])
        self.assertNotEqual(evidence["author"], "execution_body")

    def _run_channel(self, payload: bytes):
        with self.iso.capture_writes(self.write_set, subprocess_body=True) as fd:
            if payload:
                os.write(fd, payload)
        return self.iso._receipt_channel_state

    def test_silent_malformed_and_oversized_channels_are_distinct_and_fail_closed(self):
        good_line = (json.dumps({
            "path": self.final, "sha256": SHA, "stat": self.stat,
        }) + "\n").encode()

        state = self._run_channel(b"")
        self.assertEqual(state, "silent")
        self.assertTrue(self.iso._cli_body_no_receipt_channel())

        # Malformed JSON line, even after a valid receipt line -> fail closed.
        self.assertEqual(self._run_channel(good_line + b"{not json}\n"), "malformed")
        self.assertFalse(self.iso._cli_body_no_receipt_channel())
        self.assertEqual(self.iso._body_writes, {})
        self.assertFalse(self.iso.witnessed(self.final, SHA, self.stat))

        # Valid-looking JSON with wrong field types / relative path -> malformed.
        bad_shape = (json.dumps({"path": "rel/out.md", "sha256": SHA, "stat": {}}) + "\n").encode()
        self.assertEqual(self._run_channel(bad_shape), "malformed")
        self.assertFalse(self.iso.author_proven(self.final, self.basis))

        # Malformed channel never authorizes, even if direct_writes supplied.
        record = self.classify()
        self.assertEqual(record["class"], "unattributed")
        self.assertEqual(record["reason"], "writer_receipt_channel_invalid")
        self.assertIs(record["evidence"]["writer_verified"], False)

        # Oversized channel -> distinct state and fail closed.
        self.assertEqual(self._run_channel(b"x" * (4 * 1024 * 1024 + 32)), "oversized")
        self.assertFalse(self.iso._cli_body_no_receipt_channel())
        self.assertFalse(self.iso.witnessed(self.final, SHA, self.stat))
        record = self.classify()
        self.assertEqual(record["class"], "unattributed")
        self.assertEqual(record["reason"], "writer_receipt_channel_invalid")


class CliDispatchTests(single._Case):
    """End-to-end CLI subprocess dispatch (subprocess_body=True)."""

    def _write_agent(self, script_text: str) -> None:
        script = self.home / "cli_body.py"
        script.write_text(script_text, encoding="utf-8")
        agents = {"agents": {"writer": {"command": f'"{sys.executable}" "{script}" {{task}}'}}}
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")

    def _dispatch(self, script_text: str):
        self._write_agent(script_text)
        config = load_config({
            "FOREMAN_HOME": str(self.home),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
        receipt = dispatcher.dispatch(self.card(), agent="writer", workdir=str(self.home))
        return dispatcher, receipt

    def dispatch_cli(self, staged_bytes: bytes = GOOD, final_bytes: bytes = GOOD):
        return self._dispatch(
            "import os, pathlib\n"
            f"final = pathlib.Path({str(self.final)!r})\n"
            f"staged = pathlib.Path(os.environ['FOREMAN_ATTEMPT_DIR']) / '_stage' / "
            f"{str(self.final).lstrip('/')!r}\n"
            "staged.parent.mkdir(parents=True, exist_ok=True)\n"
            f"staged.write_bytes({staged_bytes!r})\n"
            "final.parent.mkdir(parents=True, exist_ok=True)\n"
            f"final.write_bytes({final_bytes!r})\n"
        )

    @staticmethod
    def _classes(receipt):
        return [item.get("class") for item in (receipt.get("change_classification") or [])]

    @staticmethod
    def _evidence(receipt, klass):
        return next(
            item["evidence"] for item in (receipt.get("change_classification") or [])
            if item.get("class") == klass
        )

    def test_cli_direct_write_without_receipts_is_not_authorized(self) -> None:
        dispatcher, receipt = self.dispatch_cli()
        self.assertIn("unattributed", self._classes(receipt))
        self.assertNotIn("authorized_direct_write", self._classes(receipt))
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertNotEqual(receipt.get("commit"), "published")
        self.assertFalse(self.events("direct_write_authorized"))
        self.assertFalse(self.ledger.is_dependency_satisfied(single.TASK))
        evidence = self._evidence(receipt, "unattributed")
        self.assertIs(evidence.get("attributed"), False)
        self.assertIs(evidence.get("writer_verified"), False)
        self.assertNotEqual(evidence.get("author"), "execution_body")
        self.assertIsNotNone(dispatcher)

    def test_cli_stage_bytes_mismatch_is_still_unattributed(self) -> None:
        _dispatcher, receipt = self.dispatch_cli(
            staged_bytes=b"GOOD staged\n", final_bytes=GOOD
        )
        self.assertEqual(receipt.get("acceptance_sha256"), OTHER)
        self.assertIn("unattributed", self._classes(receipt))
        self.assertNotIn("authorized_direct_write", self._classes(receipt))
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        evidence = self._evidence(receipt, "unattributed")
        self.assertIs(evidence.get("attributed"), False)
        self.assertIs(evidence.get("writer_verified"), False)
        self.assertIs(evidence.get("body_digest_match"), False)
        self.assertEqual(self.final.read_bytes(), GOOD)

    def test_same_bytes_from_stage_written_externally_to_final_not_attributed(self) -> None:
        """Required negative #2: body produces GOOD only in stage/aux; an external
        process writes identical GOOD bytes to final during the window.

        body_digests contains SHA(GOOD), live == stage == acceptance digest,
        and the mtime is in-window -- yet there is no writer receipt.
        """
        script_text = (
            "import os, pathlib, time\n"
            "staged = pathlib.Path(os.environ['FOREMAN_ATTEMPT_DIR']) / '_stage' / "
            f"{str(self.final).lstrip('/')!r}\n"
            "staged.parent.mkdir(parents=True, exist_ok=True)\n"
            f"staged.write_bytes({GOOD!r})\n"
            f"aux = pathlib.Path(os.environ['FOREMAN_ATTEMPT_DIR']) / 'aux_copy.md'\n"
            f"aux.write_bytes({GOOD!r})\n"  # body also produces GOOD in an aux file
            "time.sleep(0.5)\n"  # stay alive while external process writes final
        )
        self._write_agent(script_text)

        stop = threading.Event()
        wrote = []

        def external_writer():
            # Find the attempt's staged mirror once it appears, then write
            # identical bytes to final from OUTSIDE the body process tree.
            deadline = time.time() + 5
            while time.time() < deadline and not stop.is_set():
                hits = list(Path(self.home).glob("attempts/*/_stage/**/out.md"))
                hits = [p for p in hits if p.is_file() and p.read_bytes() == GOOD] if hits else []
                if hits:
                    Path(self.final).write_bytes(GOOD)
                    wrote.append(True)
                    return
                time.sleep(0.01)

        thread = threading.Thread(target=external_writer)
        thread.start()
        try:
            config = load_config({"FOREMAN_HOME": str(self.home), "FOREMAN_LEASE": "900"})
            dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
            receipt = dispatcher.dispatch(self.card(), agent="writer", workdir=str(self.home))
        finally:
            stop.set()
            thread.join(timeout=5)

        self.assertTrue(wrote, "external process wrote final inside the window")
        self.assertIn("unattributed", self._classes(receipt))
        self.assertNotIn("authorized_direct_write", self._classes(receipt))
        self.assertFalse(receipt.get("acceptance_ok"), "refused commit forces acceptance_ok False")
        self.assertNotEqual(receipt.get("commit"), "published")
        self.assertFalse(self.events("direct_write_authorized"))
        self.assertFalse(dispatcher._authority_path(single.TASK).exists())
        self.assertFalse(self.ledger.is_dependency_satisfied(single.TASK))
        evidence = self._evidence(receipt, "unattributed")
        self.assertTrue(evidence.get("body_digest_match"))  # same bytes as stage/aux!
        self.assertIs(evidence.get("writer_verified"), False)
        self.assertNotEqual(evidence.get("author"), "execution_body")


class CliDirectoryDispatchTests(tree_case._Case):
    """End-to-end declared directory target tests (M1 directory fallback)."""

    def _run_cli(self, body_code: str):
        script = self.home / "cli_dir_body.py"
        script.write_text(
            "import os, pathlib, sys\n"
            f"src = pathlib.Path({str(self.source)!r})\n"
            f"report = pathlib.Path({str(self.report)!r})\n"
            f"staged_report = pathlib.Path(os.environ['FOREMAN_ATTEMPT_DIR']) / '_stage' / "
            f"{str(self.report).lstrip('/')!r}\n"
            f"staged_source = pathlib.Path(os.environ['FOREMAN_ATTEMPT_DIR']) / '_stage' / "
            f"{str(self.source).lstrip('/')!r}\n"
            + body_code,
            encoding="utf-8",
        )
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": f'"{sys.executable}" "{script}" {{task}}'}}}),
            encoding="utf-8",
        )
        config = load_config({
            "FOREMAN_HOME": str(self.home),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
        receipt = dispatcher.dispatch(self.card(), agent="writer", workdir=str(self.home))
        return dispatcher, receipt

    def test_external_dir_write_without_dir_production_not_accepted(self) -> None:
        """Required negative #1: no body production in declared dir, external
        process writes declared dir in-window while another acceptance is green.

        Without receipts the directory delta is unattributed, never accepted,
        and never named execution_body.
        """
        marker = self.home / "body_started"
        body_code = (
            "staged_report.parent.mkdir(parents=True, exist_ok=True)\n"
            "staged_report.write_text('GOOD\\n')\n"  # body only produces staged report
            f"pathlib.Path({str(marker)!r}).touch()\n"
            "import time; time.sleep(0.5)\n"
        )
        wrote = []
        stop = threading.Event()

        def external_dir_writer():
            deadline = time.time() + 5
            while time.time() < deadline and not stop.is_set():
                if marker.exists():
                    (self.source / "old.py").write_text("EVIL = True\n", encoding="utf-8")
                    (self.source / "external.py").write_text("ADDED = True\n", encoding="utf-8")
                    wrote.append(True)
                    return
                time.sleep(0.01)

        thread = threading.Thread(target=external_dir_writer)
        thread.start()
        try:
            dispatcher, receipt = self._run_cli(body_code)
        finally:
            stop.set()
            thread.join(timeout=5)

        self.assertTrue(wrote)
        classes = [c.get("class") for c in receipt.get("change_classification") or []]
        self.assertIn("unattributed", classes)
        self.assertNotIn("authorized_direct_write", classes)
        self.assertFalse(receipt.get("acceptance_ok"))
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertNotEqual(receipt.get("commit"), "published")
        self.assertFalse(self.events("direct_write_authorized"))
        self.assertFalse(dispatcher._authority_path(tree_case.TASK).exists())
        for item in receipt.get("change_classification") or []:
            self.assertNotEqual(item["evidence"].get("author"), "execution_body")
        self.assertFalse(self.ledger.is_dependency_satisfied(tree_case.TASK))

    def test_cli_write_direct_tree_directory_is_authorized_by_receipts(self) -> None:
        src_root = str(Path(__file__).resolve().parents[1] / "src")
        body_code = (
            f"import sys; sys.path.insert(0, {src_root!r})\n"
            "from foreman_plane.isolation import write_direct_bytes, write_direct_tree\n"
            f"write_direct_bytes(report, b'GOOD\\n')\n"
            f"write_direct_tree(src, {{'old.py': b'NEW = True\\n'}})\n"
        )
        dispatcher, receipt = self._run_cli(body_code)
        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        self.assertTrue(receipt.get("acceptance_ok"), receipt.get("acceptance_reason"))
        direct_items = [
            c for c in receipt.get("change_classification") or []
            if c.get("class") == "authorized_direct_write"
        ]
        finals = {c["final"] for c in direct_items}
        self.assertIn(str(self.report), finals)
        self.assertIn(str(self.source), finals)
        for c in direct_items:
            self.assertIs(c["evidence"]["writer_verified"], True)
            self.assertEqual(c["evidence"]["attribution_basis"], "writer_receipt")

        # M4 persistence semantics on directory + file receipts.
        done = self.events("done")[-1]
        pub = done["published_version"]
        self.assertEqual(done["attribution"], pub["attribution"])
        for final in (str(self.report), str(self.source)):
            rec = pub["attribution"][final]
            self.assertEqual(rec["attribution_basis"], "writer_receipt")
            self.assertTrue(rec["bytes_adopted"])
            self.assertTrue(rec["author_proven"])
            self.assertTrue(rec["compensatable"])
            self.assertTrue(Isolation.writer_receipt_only(rec))

        auth_sidecar = json.loads(dispatcher._authority_path(tree_case.TASK).read_text())
        self.assertEqual(auth_sidecar["version"]["attribution"], pub["attribution"])
        self.assertEqual(auth_sidecar["attribution"], pub["attribution"])
        expected_commit = dispatcher._commit_id(
            tree_case.TASK, done["attempt_id"], done["epoch"], pub
        )
        self.assertEqual(done["commit_id"], expected_commit)
        stripped = {k: v for k, v in pub.items() if k != "attribution"}
        self.assertNotEqual(
            dispatcher._commit_id(tree_case.TASK, done["attempt_id"], done["epoch"], stripped),
            done["commit_id"],
            "attribution evidence type is bound into commit_id",
        )


class CliEmitterAndAuditTests(single._Case):
    """Positive CLI receipt emitter and M4 audit persistence semantics."""

    def test_cli_write_direct_bytes_file_receipt_and_audit_binding(self) -> None:
        src_root = str(Path(__file__).resolve().parents[1] / "src")
        script = self.home / "cli_emitter.py"
        script.write_text(
            f"import sys; sys.path.insert(0, {src_root!r})\n"
            "from foreman_plane.isolation import write_direct_bytes\n"
            f"write_direct_bytes({str(self.final)!r}, b'GOOD\\n')\n",
            encoding="utf-8",
        )
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {
                "command": f'"{sys.executable}" "{script}" {{task}}'}}}),
            encoding="utf-8",
        )
        config = load_config({"FOREMAN_HOME": str(self.home), "FOREMAN_LEASE": "900"})
        dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
        receipt = dispatcher.dispatch(self.card(), agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        self.assertEqual(receipt.get("commit"), "published")
        evidence = next(
            c["evidence"] for c in receipt["change_classification"]
            if c["class"] == "authorized_direct_write"
        )
        self.assertIs(evidence["writer_verified"], True)
        self.assertEqual(evidence["attribution_basis"], "writer_receipt")

        # direct_write_authorized event carries evidence type and true note.
        auth = self.events("direct_write_authorized")
        self.assertTrue(auth)
        row = auth[-1]
        self.assertEqual(row.get("attribution_basis"), "writer_receipt")
        self.assertIn(str(self.final), row.get("attribution", {}))
        notes = " ".join(row.get("notes") or [])
        self.assertIn("writer_receipt", notes)
        self.assertNotIn("cli_body_no_receipt_channel", notes)
        self.assertIs(row["attribution"][str(self.final)]["author_proven"], True)
        self.assertIs(row["attribution"][str(self.final)]["bytes_adopted"], True)
        self.assertIs(row["attribution"][str(self.final)]["compensatable"], True)

        # done, authority sidecar, published_version and commit_id binding.
        done = self.events("done")[-1]
        pub = done["published_version"]
        self.assertEqual(done["attribution"][str(self.final)], pub["attribution"][str(self.final)])
        self.assertEqual(pub["attribution"][str(self.final)]["attribution_basis"], "writer_receipt")
        sidecar = json.loads(dispatcher._authority_path(single.TASK).read_text())
        self.assertEqual(sidecar["version"]["attribution"], pub["attribution"])
        self.assertEqual(sidecar["attribution"][str(self.final)]["author_proven"], True)
        self.assertEqual(
            dispatcher._commit_id(single.TASK, done["attempt_id"], done["epoch"], pub),
            done["commit_id"],
        )
        stripped = {k: v for k, v in pub.items() if k != "attribution"}
        self.assertNotEqual(
            dispatcher._commit_id(single.TASK, done["attempt_id"], done["epoch"], stripped),
            done["commit_id"],
        )

        # Consumer policy predicate and three-capability separation.
        rec = pub["attribution"][str(self.final)]
        self.assertTrue(Isolation.writer_receipt_only(rec))
        iso = Isolation(self.home / "standalone")
        unproven_basis = {"target_kind": "file", "live_sha256": SHA, "stat": {}}
        sep = iso.attribution_record(self.final, unproven_basis, bytes_adopted=True)
        self.assertIs(sep["bytes_adopted"], True)     # adopted by policy ...
        self.assertIs(sep["author_proven"], False)    # ... but author unproven ...
        self.assertIs(sep["compensatable"], False)    # ... hence not compensatable
        self.assertFalse(Isolation.writer_receipt_only(sep))


if __name__ == "__main__":
    unittest.main()
