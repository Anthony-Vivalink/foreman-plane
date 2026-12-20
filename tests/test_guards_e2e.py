"""End-to-end guard tests — R3-FIX · P0-1 / P0-2.

The unit tests in ``test_guards.py`` prove that every guard refuses.
This module proves the same thing **through the real dispatch path**:
the runner, the ledger, the attempt claim and the execution body.

Three properties are covered:

* the same task id is written by **one** writer, even when two
  instances dispatch it at the same time;
* two different task ids that write the **same production file** do not
  run at the same time;
* a foreign agent can no longer take a reserved number.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.guards import ReleaseGuard  # noqa: E402
from foreman_plane.runner import Dispatcher  # noqa: E402

#: A fake execution body: it writes the file the card asks for and counts
#: the writes in a counter file (one line per write).
FAKE_AGENT = '''import pathlib
import re
import sys

card = sys.argv[1] if len(sys.argv) > 1 else ""
match = re.search(r"\\[acceptance\\]\\s+(\\S+)", card)
if match:
    target = pathlib.Path(match.group(1).split("::")[0])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\\u7ed3\\u8bba\\n" + "x" * 300, encoding="utf-8")
    counter = pathlib.Path(str(target) + ".counter")
    with counter.open("a", encoding="utf-8") as handle:
        handle.write("write\\n")
'''

#: The same body, but slow enough that a second dispatch overlaps it.
SLOW_AGENT = FAKE_AGENT.replace(
    'card = sys.argv[1] if len(sys.argv) > 1 else ""',
    'import time\ntime.sleep(3)\ncard = sys.argv[1] if len(sys.argv) > 1 else ""',
)

IDMAP = {
    "tasks": {
        "kbscan": {
            "seq": 9600,
            "schedule": "*/30 * * * *",
            "agent": "kbscan",
            "slot": True,
        },
    }
}


def _force_rmtree(path: Path) -> None:
    """Remove a tree whose files may be read-only (the release copies)."""
    for child in sorted(path.rglob("*"), reverse=True):
        try:
            os.chmod(child, 0o755)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


class GuardEndToEndTests(unittest.TestCase):
    """The guards in front of a real dispatch."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="guards-e2e-"))
        self.addCleanup(_force_rmtree, self.tmp)

        self.artefact = self.tmp / "out" / "report.md"
        self.counter = Path(str(self.artefact) + ".counter")

        self.fake = self.tmp / "fake_agent.py"
        self.fake.write_text(FAKE_AGENT, encoding="utf-8")
        self.slow = self.tmp / "slow_agent.py"
        self.slow.write_text(SLOW_AGENT, encoding="utf-8")
        self.wrapper = self.tmp / "run_cli_agent.sh"
        self.wrapper.write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
        os.chmod(self.wrapper, 0o755)
        self.package = self.tmp / "pkg"
        self.package.mkdir()
        (self.package / "mod.py").write_text("X = 1\n", encoding="utf-8")

        self.idmap = self.tmp / "idmap.json"
        self.idmap.write_text(json.dumps(IDMAP), encoding="utf-8")

        settings = {
            "agents": {
                "kbscan": {
                    "command": f'"{sys.executable}" "{self.fake}" {{task}}',
                    "timeout_s": 60,
                },
                "slowscan": {
                    "command": f'"{sys.executable}" "{self.slow}" {{task}}',
                    "timeout_s": 60,
                },
                "dshagent": {
                    "command": f'"{sys.executable}" "{self.fake}" {{task}}',
                    "timeout_s": 60,
                },
            },
            "exec_release": {
                "root": str(self.tmp / "releases"),
                "sources": {"wrapper": str(self.wrapper)},
                "package": str(self.package),
                "rewrite_paths": True,
            },
            "task_ids": {
                "idmap": str(self.idmap),
                "validated": str(self.tmp / "idmap.validated.json"),
                "final_dir": str(self.tmp / "final"),
            },
            "locks": {"dir": str(self.tmp / "locks")},
        }
        (self.tmp / "agents.json").write_text(json.dumps(settings), encoding="utf-8")
        self.config = load_config({"FOREMAN_HOME": str(self.tmp)})
        # The release is built once: the race below is about the guards,
        # not about two concurrent builds of the same tree.
        ReleaseGuard(self.config.guards).prepare()

    def _card(self, task_id: str, artefact: Path) -> str:
        return (
            f"[id] {task_id}\n"
            f"[acceptance] {artefact}::min_bytes=10\n"
            "写一份报告。\n"
        )

    def _runner(self) -> Dispatcher:
        return Dispatcher(self.config)

    def _writes(self) -> int:
        """How often the execution body wrote its artefact.

        R5-FIX: the body writes into the **isolation area** of the
        attempt, so the counter file sits next to the staged artefact
        and not next to the production file.
        """
        counters = sorted((self.tmp / "attempts").glob("**/*.counter"))
        if not counters:
            return 0
        return counters[0].read_text(encoding="utf-8").count("write")

    # ------------------------------------------------------------------
    def test_the_same_task_id_has_exactly_one_writer(self) -> None:
        """Two instances dispatch the same card at the same time."""
        card = self._card("T-20261220-9641", self.artefact)
        results: list[dict] = []
        barrier = threading.Barrier(2)

        def _dispatch() -> None:
            runner = self._runner()
            barrier.wait()
            results.append(runner.dispatch(card, agent="kbscan", force=True))

        threads = [threading.Thread(target=_dispatch) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)

        self.assertEqual(len(results), 2)
        dispatched = [r for r in results if r.get("ok")]
        blocked = [r for r in results if r.get("blocked")]
        self.assertEqual(len(dispatched), 1, [r.get("reason") for r in results])
        self.assertEqual(len(blocked), 1, [r.get("reason") for r in results])
        # R7-FIX: dispatch registration is serialised by the task lock, so
        # the loser may be refused by the claim (same attempt) or by the
        # resource guard (same acceptance resource) — both mean one writer.
        self.assertTrue(
            "attempt_already_claimed" in str(blocked[0].get("reason"))
            or "resource_busy" in str(blocked[0].get("reason")),
            blocked[0].get("reason"),
        )
        self.assertEqual(self._writes(), 1)

    # ------------------------------------------------------------------
    def test_two_task_ids_do_not_write_the_same_file_at_once(self) -> None:
        """Two different ids, one production file: the second waits."""
        first_card = self._card("T-20261220-9700", self.artefact)
        second_card = self._card("T-20261220-9701", self.artefact)
        first: dict = {}

        def _first() -> None:
            first.update(self._runner().dispatch(first_card, agent="slowscan"))

        thread = threading.Thread(target=_first)
        thread.start()
        # give the first dispatch the time to take the resource
        threading.Event().wait(1.0)
        second = self._runner().dispatch(second_card, agent="slowscan")
        thread.join(60)

        self.assertTrue(first.get("ok"), first.get("reason"))
        self.assertTrue(second.get("blocked"), second)
        self.assertIn("resource_busy", str(second.get("reason")))
        self.assertEqual(self._writes(), 1)

    # ------------------------------------------------------------------
    def test_a_foreign_agent_cannot_take_a_reserved_number(self) -> None:
        """The reserved slot belongs to its agent and to nobody else."""
        card = self._card("T-20261220-9641", self.artefact)
        result = self._runner().dispatch(card, agent="dshagent")
        self.assertTrue(result.get("blocked"), result)
        self.assertIn("task_id_not_owned:kbscan", str(result.get("reason")))
        self.assertFalse(self.artefact.exists())

    # ------------------------------------------------------------------
    def test_a_blocked_dispatch_writes_no_dispatch_event(self) -> None:
        """The refusal is visible in the ledger as ``blocked``."""
        card = self._card("T-20261220-9641", self.artefact)
        self._runner().dispatch(card, agent="dshagent")
        events = [
            json.loads(line)
            for line in (self.tmp / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        kinds = [event.get("event") for event in events]
        self.assertIn("blocked", kinds)
        self.assertNotIn("dispatch", kinds)
        self.assertNotIn("running", kinds)


if __name__ == "__main__":
    unittest.main()
