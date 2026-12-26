"""Executor snapshot isolation — R2-FIX · P0-2.

The incident this covers: on 2026-12-20 19:00 the task T-917 rewrote
``<HOME>/foreman-tasks/agents/run_cli_agent.sh`` while T-916 was still
executing it.  ``bash`` reads a script incrementally, so T-916 read half
of the old file and half of the new one and died with a syntax error
(line 879).  Both tasks failed.

The fix: every attempt runs its **own copy** of the executor wrapper.
A live rewrite after the attempt started can no longer reach it.

The tests prove:

* the copy is byte-identical to the file at snapshot time and stays
  valid after the live file is broken;
* the attempt really executes the copy (not the live file);
* the dispatch event records the fingerprints (wrapper, router, harness
  rules) so an audit can tell which version ran;
* a snapshot that cannot be made never breaks the dispatch.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.exec_snapshot import (  # noqa: E402
    script_tokens,
    sha256_file,
    snapshot_executor,
)
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher  # noqa: E402

TASK = "T-20261220-9650"

#: A wrapper that records **which file** really executed it.
WRAPPER = """#!/bin/bash
printf '%s\\n' "$0" > "$FOREMAN_ATTEMPT_DIR/which_script.txt"
printf 'done by the snapshot\\n' > "$FOREMAN_ATTEMPT_DIR/out.md"
"""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SnapshotUnitTests(unittest.TestCase):
    """The snapshot itself — no plane, no ledger."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_the_interpreter_is_not_a_wrapper(self) -> None:
        wrapper = self.home / "wrapper.sh"
        wrapper.write_text(WRAPPER, encoding="utf-8")
        template = f"/bin/bash {wrapper} dshagent {{task}}"
        self.assertEqual(script_tokens(template), [str(wrapper)])

    def test_a_snapshot_survives_a_rewrite_of_the_live_file(self) -> None:
        wrapper = self.home / "wrapper.sh"
        wrapper.write_text(WRAPPER, encoding="utf-8")
        attempt = self.home / "attempts" / "T-a01"
        attempt.mkdir(parents=True)

        snap = snapshot_executor(
            f"/bin/bash {wrapper} dshagent {{task}}", attempt
        )
        self.assertTrue(snap.applied, snap.reason)
        self.assertEqual(snap.wrapper_path, str(wrapper))
        self.assertEqual(snap.wrapper_sha256, _sha256_text(WRAPPER))

        snapshot_file = Path(snap.wrapper_snapshot or "")
        self.assertTrue(snapshot_file.is_file())
        self.assertEqual(snapshot_file.read_text(encoding="utf-8"), WRAPPER)

        # --- the incident: somebody rewrites the live file --------------
        broken = "#!/bin/bash\nif [ 1 ; then\n"
        wrapper.write_text(broken, encoding="utf-8")

        # the live file is broken now ...
        live = subprocess.run(
            ["bash", "-n", str(wrapper)], capture_output=True, text=True
        )
        self.assertNotEqual(live.returncode, 0, "the live file should be broken")
        # ... the snapshot is not
        copy = subprocess.run(
            ["bash", "-n", str(snapshot_file)], capture_output=True, text=True
        )
        self.assertEqual(copy.returncode, 0, copy.stderr)
        self.assertEqual(snapshot_file.read_text(encoding="utf-8"), WRAPPER)
        self.assertEqual(sha256_file(snapshot_file), _sha256_text(WRAPPER))

    def test_without_a_script_the_snapshot_is_skipped(self) -> None:
        attempt = self.home / "attempts" / "T-a01"
        attempt.mkdir(parents=True)
        snap = snapshot_executor("/usr/bin/python3 -c 'pass' {task}", attempt)
        self.assertFalse(snap.applied)
        self.assertEqual(snap.reason, "no_script_in_command_template")
        self.assertIsNone(snap.wrapper_sha256)


class SnapshotDispatchTests(unittest.TestCase):
    """The plane: the attempt runs the snapshot and the event records it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        self.wrapper = self.home / "run_wrapper.sh"
        self.wrapper.write_text(WRAPPER, encoding="utf-8")
        os.chmod(self.wrapper, 0o755)

        self.router = self.home / "skill_router.py"
        self.router.write_text("# router\n", encoding="utf-8")
        self.rules = self.home / "harness_rules.py"
        self.rules.write_text("# rules\n", encoding="utf-8")

        agents = {
            "agents": {
                "cli": {
                    "command": f"/bin/bash {self.wrapper} dshagent {{task}}",
                    "exec_fingerprint_files": {
                        str(self.router): "router",
                        str(self.rules): "harness_rules",
                    },
                }
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        self.config = load_config({"FOREMAN_HOME": str(self.home)})
        self.ledger = Ledger(self.config.ledger_path)

    def card(self) -> str:
        return f"【id】{TASK}\n【验收】out.md::min_bytes=3\n干活。\n"

    def dispatch_event(self) -> dict:
        events = [
            record
            for record in self.ledger.events(TASK)
            if record["event"] == "dispatch"
        ]
        self.assertEqual(len(events), 1)
        return events[0]

    def test_the_attempt_executes_the_snapshot(self) -> None:
        receipt = Dispatcher(self.config).dispatch(
            self.card(), agent="cli", workdir=str(self.home)
        )
        self.assertTrue(receipt["ok"], receipt)

        attempt_dir = Path(receipt["attempt_dir"])
        witness = (attempt_dir / "which_script.txt").read_text(encoding="utf-8").strip()
        snapshot_file = attempt_dir / "exec" / self.wrapper.name
        self.assertTrue(snapshot_file.is_file(), "the snapshot must exist")
        self.assertEqual(witness, str(snapshot_file))
        self.assertNotEqual(witness, str(self.wrapper))

    def test_the_dispatch_event_records_the_fingerprints(self) -> None:
        receipt = Dispatcher(self.config).dispatch(
            self.card(), agent="cli", workdir=str(self.home)
        )
        event = self.dispatch_event()
        self.assertEqual(event["wrapper_sha256"], _sha256_text(WRAPPER))
        self.assertEqual(event["router_sha256"], sha256_file(self.router))
        self.assertEqual(event["harness_rules_sha256"], sha256_file(self.rules))
        self.assertTrue(event["exec_snapshot"]["applied"])
        self.assertEqual(event["exec_snapshot"]["reason"], "ok")
        self.assertTrue(event["wrapper_snapshot_path"].endswith("exec/run_wrapper.sh"))
        # the receipt carries the same evidence
        self.assertEqual(receipt["wrapper_sha256"], event["wrapper_sha256"])

    def test_a_missing_wrapper_never_breaks_the_dispatch(self) -> None:
        agents = {
            "agents": {
                "cli": {"command": f"/bin/bash {self.home}/nope.sh {{task}}"}
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        config = load_config({"FOREMAN_HOME": str(self.home)})
        receipt = Dispatcher(config).dispatch(
            self.card(), agent="cli", workdir=str(self.home)
        )
        self.assertTrue(receipt["dispatched"], receipt)
        self.assertFalse(receipt["exec_snapshot"]["applied"])
        self.assertEqual(receipt["exec_snapshot"]["reason"], "no_script_in_command_template")
        self.assertIsNone(receipt["wrapper_sha256"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
