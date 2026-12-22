"""R28-FIX — CLI subprocess bodies have no writer-receipt emitter.

r25 (ee597d5) made ``direct_candidates`` depend on ``witnessed_basis`` ->
``witnessed`` -> ``_body_writes[final]``.  The only source of those receipts
is ``FOREMAN_WRITE_RECEIPT_FD`` (runner.py ``capture_writes``), and the CLI
harness has no emitter: for ``subprocess_body=True`` the receipt set stays
``{}``, so every declared direct write fell through to ``unattributed``
(T-20261222-9653 refused all three finals).

R28 distinguishes the body shapes: embedded Python bodies keep the strict
r25 witness; a CLI body with an empty receipt set may be attributed on the
r24-08/r24-09 four-factor positive evidence, audited with
``writer_verified=false`` and ``attribution_basis=cli_body_no_receipt_channel``.
External bytes (stage mismatch, out-of-window stat, no snapshot delta) stay
``unattributed`` / ``external_conflict``.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import test_r24_authorized_direct_write as single  # noqa: E402
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import Isolation  # noqa: E402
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
                     "size": len(GOOD), "mode": 0o644}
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
            "attribution_basis": "cli_body_no_receipt_channel",
            "acceptance_sha256": SHA,
            "acceptance_ok": True,
        }
        self.change = {
            "final": self.final, "kind": "written", "sha256": SHA,
            "stat": self.stat, "size": len(GOOD),
        }
        self.snapshot = {self.final: {"exists": False, "sha256": None,
                                      "readable": True}}

    def cli_shape(self) -> None:
        """Exactly the dispatch shape of an external CLI body."""
        self.iso._body_writes = {}
        self.iso._subprocess_body = True

    def classify(self, body_digests=(SHA,)):
        return self.iso.classify_changes(
            [self.change],
            window=(self.start, self.end),
            snapshot=self.snapshot,
            body_digests=body_digests,
            direct_writes={self.final: self.basis},
        )[0]

    def test_cli_shape_is_attributed_without_a_receipt(self) -> None:
        self.cli_shape()
        self.assertTrue(self.iso._cli_body_no_receipt_channel())
        self.assertTrue(self.iso.witnessed_basis(self.final, self.basis))
        self.assertEqual(self.iso.attribution_basis_for(self.final, self.basis),
                         "cli_body_no_receipt_channel")
        record = self.classify()
        self.assertEqual(record["class"], "authorized_direct_write")
        evidence = record["evidence"]
        self.assertTrue(evidence["attributed"])
        self.assertEqual(evidence["author"], "execution_body")
        self.assertIs(evidence["writer_verified"], False)
        self.assertEqual(evidence["attribution_basis"], "cli_body_no_receipt_channel")
        self.assertIs(evidence["body_digest_match"], True)

    def test_stage_bytes_mismatch_stays_unattributed(self) -> None:
        self.cli_shape()
        record = self.classify(body_digests=(OTHER,))
        self.assertEqual(record["class"], "unattributed")
        evidence = record["evidence"]
        self.assertIs(evidence["attributed"], False)
        self.assertIs(evidence["writer_verified"], False)
        self.assertIs(evidence["body_digest_match"], False)
        self.assertNotEqual(evidence["attribution_basis"],
                            "cli_body_no_receipt_channel")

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
        self.assertFalse(self.iso._cli_body_no_receipt_channel())
        self.assertFalse(self.iso.witnessed_basis(self.final, self.basis))
        record = self.classify()
        self.assertEqual(record["class"], "unattributed")
        self.assertIs(record["evidence"]["writer_verified"], False)

    def test_directory_uses_r24_per_item_evidence_without_receipts(self) -> None:
        self.cli_shape()
        directory = str(Path(self._tmp.name) / "tree")
        files = {"isolation.py": SHA}
        stats = {"isolation.py": self.stat}
        basis = dict(self.basis, target_kind="dir", live_files=files,
                     file_stats=stats, snapshot_files={"isolation.py": "old"},
                     staged_bytes_match=None, mtime_ns=self.stat["mtime_ns"])
        basis.pop("stat", None)
        basis.pop("live_sha256", None)
        basis.pop("acceptance_sha256", None)
        change = {"final": directory, "kind": "dir_written", "files": files,
                  "stats": stats}
        self.assertTrue(self.iso.witnessed_basis(directory, basis))
        record = self.iso.classify_changes(
            [change], window=(self.start, self.end), snapshot={directory: {}},
            body_digests=(), direct_writes={directory: basis},
        )[0]
        self.assertEqual(record["class"], "authorized_direct_write")
        evidence = record["evidence"]
        self.assertIs(evidence["writer_verified"], False)
        self.assertEqual(evidence["attribution_basis"], "cli_body_no_receipt_channel")
        self.assertIs(evidence["body_digest_match"], False)


class CliDispatchTests(single._Case):
    """End-to-end CLI shape: subprocess_body=True, _body_writes={}."""

    def dispatch_cli(self, staged_bytes: bytes = GOOD, final_bytes: bytes = GOOD):
        script = self.home / "cli_body.py"
        script.write_text(
            "import os, pathlib\n"
            f"final = pathlib.Path({str(self.final)!r})\n"
            f"staged = pathlib.Path(os.environ['FOREMAN_ATTEMPT_DIR']) / '_stage' / "
            f"{str(self.final).lstrip('/')!r}\n"
            f"staged.parent.mkdir(parents=True, exist_ok=True)\n"
            f"staged.write_bytes({staged_bytes!r})\n"
            f"final.parent.mkdir(parents=True, exist_ok=True)\n"
            f"final.write_bytes({final_bytes!r})\n",
            encoding="utf-8",
        )
        agents = {
            "agents": {
                "writer": {
                    "command": f'"{sys.executable}" "{script}" {{task}}',
                }
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
        receipt = dispatcher.dispatch(
            self.card(), agent="writer", workdir=str(self.home)
        )
        return dispatcher, receipt

    @staticmethod
    def _classes(receipt):
        return [item.get("class") for item in (receipt.get("change_classification") or [])]

    @staticmethod
    def _evidence(receipt, klass):
        return next(
            item["evidence"] for item in (receipt.get("change_classification") or [])
            if item.get("class") == klass
        )

    def test_cli_direct_write_is_authorized_without_receipts(self) -> None:
        _dispatcher, receipt = self.dispatch_cli()
        self.assertTrue(receipt.get("acceptance_ok"), receipt.get("acceptance_reason"))
        self.assertIn("authorized_direct_write", self._classes(receipt))
        self.assertNotIn("unattributed", self._classes(receipt))
        self.assertEqual(receipt.get("verdict"), "pass")
        self.assertEqual(receipt.get("commit"), "published")
        evidence = self._evidence(receipt, "authorized_direct_write")
        self.assertIs(evidence.get("writer_verified"), False)
        self.assertEqual(evidence.get("attribution_basis"),
                         "cli_body_no_receipt_channel")
        self.assertIs(evidence.get("body_digest_match"), True)
        self.assertEqual(evidence.get("author"), "execution_body")
        basis = evidence["direct_write_basis"]
        self.assertIs(basis.get("acceptance_ok"), True)
        self.assertIs(basis.get("staged_bytes_match"), True)
        self.assertEqual(basis.get("attribution_basis"),
                         "cli_body_no_receipt_channel")
        self.assertEqual(self.final.read_bytes(), GOOD)
        self.assertTrue(self.events("direct_write_authorized"))

    def test_cli_stage_bytes_mismatch_is_still_unattributed(self) -> None:
        _dispatcher, receipt = self.dispatch_cli(
            staged_bytes=b"GOOD staged\n", final_bytes=GOOD
        )
        # The artefact itself is green (the staged copy contains GOOD), but
        # the refused commit forces the terminal acceptance_ok to False.
        self.assertEqual(receipt.get("acceptance_sha256"), OTHER)
        self.assertIn("unattributed", self._classes(receipt))
        self.assertNotIn("authorized_direct_write", self._classes(receipt))
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        evidence = self._evidence(receipt, "unattributed")
        self.assertIs(evidence.get("attributed"), False)
        self.assertIs(evidence.get("writer_verified"), False)
        self.assertIs(evidence.get("body_digest_match"), False)
        self.assertNotEqual(evidence.get("attribution_basis"),
                            "cli_body_no_receipt_channel")
        self.assertEqual(self.final.read_bytes(), GOOD)


if __name__ == "__main__":
    unittest.main()
