"""Lease renewal and epoch guard (R4-FIX, batch B2).

Covers what the review
(``arch_review_gpt_astra_r3_20261220.md`` §四 P0-2, §六 续租, §七 item 2)
found in the production plane:

* **the lease is renewed while the worker runs** — task 9652 ran 1108 s
  against a 900 s lease and there was no heartbeat in the ledger at all,
  so the lease expired under the running worker;
* **the renewal is serialised** — two planes must never renew the lease
  of the same task at the same time;
* **the renewal stops when the worker exits** — no background thread may
  keep a lease alive after the attempt is over;
* **a receipt of a stale epoch is never committed** — the writer that
  lost the plane records a ``superseded`` event, never a successful
  ``done``;
* **a heartbeat of a superseded epoch does not push the deadline** of the
  attempt that took over;
* the replay scenarios of the review: two staggered instances, a crash
  after the claim and a late rejected attempt.

Only temporary directories are used — the production idmap, ledger and
final-number directory are never touched.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.ledger import Ledger, iso, lease_expired, utcnow  # noqa: E402
from foreman_plane.runner import Dispatcher  # noqa: E402

TASK = "T-20261221-41"

#: A worker that needs a moment before it writes its artefact.
SLOW_AGENT = """import os
import pathlib
import time

time.sleep(float(os.environ.get("SLOW_SLEEP", "1.0")))
directory = pathlib.Path(os.environ.get("FOREMAN_ATTEMPT_DIR") or ".")
directory.mkdir(parents=True, exist_ok=True)
(directory / "out.md").write_text("done by attempt\\n")
"""


class LeaseEpochTestCase(unittest.TestCase):
    """Shared plumbing: a temporary plane home with a short lease."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.slow = self.home / "slow_agent.py"
        self.slow.write_text(SLOW_AGENT, encoding="utf-8")
        agents = {
            "agents": {
                "slow": {
                    "command": f'"{sys.executable}" "{self.slow}" {{task}} {{attempt_dir}}'
                },
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        self.config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                # a short lease: the renewal has to happen often
                "FOREMAN_LEASE": "4",
                "FOREMAN_HEARTBEAT_S": "0.5",
            }
        )
        self.ledger = Ledger(self.config.ledger_path)
        os.environ["SLOW_SLEEP"] = "2"
        self.addCleanup(os.environ.pop, "SLOW_SLEEP", None)

    # ------------------------------------------------------------------
    def dispatcher(self) -> Dispatcher:
        return Dispatcher(self.config)

    def card(self, task_id: str = TASK) -> str:
        return f"【id】{task_id}\n【验收】out.md::min_bytes=3\n干活。\n"

    def events(self, kind: str, task_id: str = TASK) -> list[dict]:
        return [record for record in self.ledger.events(task_id) if record["event"] == kind]


# ----------------------------------------------------------------------
# B2.1 — the lease is renewed while the worker runs
# ----------------------------------------------------------------------
class LeaseRenewalTests(LeaseEpochTestCase):
    def test_a_long_task_renews_the_lease(self) -> None:
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        self.assertTrue(receipt["ok"], receipt)
        heartbeats = self.events("heartbeat")
        self.assertTrue(heartbeats, "the lease was never renewed while the worker ran")
        self.assertEqual(heartbeats[0]["reason"], "renew")
        self.assertEqual(int(heartbeats[0]["epoch"]), int(receipt["epoch"]))
        # the deadline was moved forward, not left at the dispatch value
        dispatch_event = self.events("dispatch")[0]
        state = self.ledger.state_of(TASK)
        self.assertGreater(state["lease_expires_at"], dispatch_event["lease_expires_at"])
        # the lease did not expire under the running worker
        self.assertFalse(lease_expired(state))

    def test_the_task_does_not_become_stale_while_it_runs(self) -> None:
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        self.assertTrue(receipt["ok"], receipt)
        state = self.ledger.state_of(TASK)
        self.assertEqual(state["status"], "done")
        self.assertNotEqual(state["status"], "stale")
        self.assertEqual(int(state.get("late_receipts") or 0), 0)

    def test_the_renewal_stops_when_the_worker_exits(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        before = len(self.events("heartbeat"))
        time.sleep(1.5)  # three heartbeat intervals
        self.assertEqual(len(self.events("heartbeat")), before)

    def test_the_renewal_is_serialised_with_the_task_lock(self) -> None:
        dispatcher = self.dispatcher()
        self.ledger.append(
            "attempt", TASK, attempt_id=f"{TASK}-a01", epoch=1, lease_s=4
        )
        self.ledger.append(
            "running", TASK, agent="slow", attempt_id=f"{TASK}-a01", epoch=1, lease_s=4
        )
        lock_path = dispatcher._lease_lock_path(TASK)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("{}", encoding="utf-8")
        try:
            # somebody else holds the lock — this plane does not renew
            dispatcher._renew_lease(TASK, f"{TASK}-a01", 1)
        finally:
            lock_path.unlink(missing_ok=True)
        self.assertEqual(self.events("heartbeat"), [])
        # the lock is free again — the renewal works
        dispatcher._renew_lease(TASK, f"{TASK}-a01", 1)
        self.assertEqual(len(self.events("heartbeat")), 1)

    def test_the_renewal_of_a_superseded_epoch_is_refused(self) -> None:
        dispatcher = self.dispatcher()
        self.ledger.append(
            "attempt", TASK, attempt_id=f"{TASK}-a01", epoch=1, lease_s=4
        )
        self.ledger.append(
            "running", TASK, agent="slow", attempt_id=f"{TASK}-a01", epoch=1, lease_s=4
        )
        # a newer attempt took over
        self.ledger.append(
            "attempt", TASK, attempt_id=f"{TASK}-a02", epoch=2, lease_s=4
        )
        dispatcher._renew_lease(TASK, f"{TASK}-a01", 1)
        self.assertEqual(self.events("heartbeat"), [])


# ----------------------------------------------------------------------
# B2.2 — the epoch is checked before the terminal event is written
# ----------------------------------------------------------------------
class EpochCommitTests(LeaseEpochTestCase):
    def _dispatch_in_thread(self, dispatcher: Dispatcher) -> tuple[threading.Thread, dict]:
        outcome: dict = {}

        def run() -> None:
            outcome["receipt"] = dispatcher.dispatch(
                self.card(), agent="slow", workdir=str(self.home)
            )

        thread = threading.Thread(target=run)
        thread.start()
        return thread, outcome

    def test_a_commit_from_a_stale_epoch_is_refused(self) -> None:
        dispatcher = self.dispatcher()
        thread, outcome = self._dispatch_in_thread(dispatcher)
        time.sleep(0.6)
        # a second instance re-dispatches the task while the first worker runs
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a02",
            epoch=2,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{TASK}-a02"),
            lease_expires_at=iso(utcnow().replace(microsecond=0)),
            lease_s=4,
        )
        thread.join(30)
        self.assertIn("receipt", outcome)
        kinds = [record["event"] for record in self.ledger.events(TASK)]
        self.assertNotIn("done", kinds, "a stale epoch was committed as a success")
        self.assertIn("superseded", kinds)
        superseded = self.events("superseded")[0]
        self.assertEqual(superseded["superseded_reason"], "superseded_by_new_attempt")
        state = self.ledger.state_of(TASK)
        self.assertNotEqual(state["status"], "done")
        self.assertGreaterEqual(int(state.get("late_receipts") or 0), 1)

    def test_a_lost_lease_blocks_the_old_writer(self) -> None:
        dispatcher = self.dispatcher()
        thread, outcome = self._dispatch_in_thread(dispatcher)
        time.sleep(0.6)
        # the lease expired and the task was reclaimed, a new attempt took over
        self.ledger.append("stale", TASK, reason="lease_expired")
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a02",
            epoch=2,
            reason="recovered",
            attempt_dir=str(self.home / "attempts" / f"{TASK}-a02"),
            lease_expires_at=iso(utcnow().replace(microsecond=0)),
            lease_s=4,
        )
        thread.join(30)
        kinds = [record["event"] for record in self.ledger.events(TASK)]
        self.assertNotIn("done", kinds, "the writer of a lost lease committed a success")
        superseded = self.events("superseded")[0]
        self.assertEqual(superseded["superseded_reason"], "lease_expired_reclaimed")

    def test_the_heartbeat_of_a_stale_epoch_does_not_move_the_deadline(self) -> None:
        dispatcher = self.dispatcher()
        thread, outcome = self._dispatch_in_thread(dispatcher)
        time.sleep(0.6)
        takeover_lease = iso(utcnow() + timedelta(seconds=600))
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a02",
            epoch=2,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{TASK}-a02"),
            lease_expires_at=takeover_lease,
            lease_s=4,
        )
        heartbeats_before = len(self.events("heartbeat"))
        thread.join(30)
        state = self.ledger.state_of(TASK)
        # the old writer stops renewing completely: after the takeover no
        # heartbeat of the stale epoch reaches the ledger any more
        self.assertEqual(int(state.get("ignored_heartbeats") or 0), 0)
        self.assertEqual(len(self.events("heartbeat")), heartbeats_before)
        # the deadline of the attempt that took over was not pushed
        self.assertEqual(state["lease_expires_at"], takeover_lease)


# ----------------------------------------------------------------------
# B2.3 — the replay scenarios of the review
# ----------------------------------------------------------------------
class ReplayScenarioTests(LeaseEpochTestCase):
    def test_two_staggered_instances_do_not_take_the_number(self) -> None:
        # Use a file-gated worker and a longer lease instead of a fixed
        # sleep(0.5) race against a 4 s lease: on a loaded CI runner a short
        # stall must neither expire the first lease nor let its worker exit
        # before the second (competing) dispatch has arrived.
        started = self.home / "gate_started"
        release = self.home / "gate_release"
        gate_agent = self.home / "gate_agent.py"
        gate_agent.write_text(
            "import os, pathlib, time\n"
            f"started = pathlib.Path({str(started)!r})\n"
            f"release = pathlib.Path({str(release)!r})\n"
            "started.touch()\n"
            "deadline = time.monotonic() + 30.0\n"
            "while not release.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "directory = pathlib.Path(os.environ.get('FOREMAN_ATTEMPT_DIR') or '.')\n"
            "directory.mkdir(parents=True, exist_ok=True)\n"
            "(directory / 'out.md').write_text('done by attempt\\n')\n",
            encoding="utf-8",
        )
        (self.home / "agents.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "slow": {
                            "command": f'"{sys.executable}" "{gate_agent}" {{task}} {{attempt_dir}}'
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "30",
                "FOREMAN_HEARTBEAT_S": "0.5",
            }
        )
        dispatcher = Dispatcher(config)
        outcome: dict = {}

        def run() -> None:
            outcome["first"] = dispatcher.dispatch(
                self.card(), agent="slow", workdir=str(self.home)
            )

        thread = threading.Thread(target=run)
        thread.start()
        try:
            deadline = time.monotonic() + 15.0
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started.exists(), "first worker did not start in time")
            # the second instance arrives while the first one still holds the lease
            second = dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        finally:
            release.touch()
            thread.join(30)
        first = outcome["first"]
        self.assertTrue(first["ok"], first)
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "duplicate_task")
        # neither the attempt id nor the epoch moved
        self.assertEqual(len(self.events("attempt")), 1)
        state = self.ledger.state_of(TASK)
        self.assertEqual(state["attempt_id"], first["attempt_id"])
        self.assertEqual(int(state["epoch"]), int(first["epoch"]))
        # the refusal is recorded, the holder keeps the task
        rejected = self.events("rejected")
        self.assertTrue(rejected)
        self.assertEqual(rejected[-1]["reason"], "duplicate_task")

    def test_a_crash_after_the_claim_does_not_block_the_retry(self) -> None:
        dispatcher = self.dispatcher()
        attempt_dir = self.home / "attempts" / f"{TASK}-a01"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        # the plane claimed the attempt and crashed: the lease expired and
        # no terminal event was written
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a01",
            epoch=1,
            attempt_dir=str(attempt_dir),
            lease_expires_at=iso(utcnow()),
            lease_s=4,
        )
        self.ledger.append(
            "running",
            TASK,
            agent="slow",
            attempt_id=f"{TASK}-a01",
            epoch=1,
            lease_expires_at=iso(utcnow()),
            lease_s=4,
        )
        self.ledger.append("stale", TASK, reason="lease_expired")
        receipt = dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        self.assertTrue(receipt["ok"], receipt)
        self.assertNotEqual(receipt["attempt_id"], f"{TASK}-a01")
        self.assertEqual(int(receipt["epoch"]), 2)
        self.assertNotEqual(receipt["attempt_dir"], str(attempt_dir))
        self.assertTrue(Path(receipt["attempt_dir"]).is_dir())

    def test_a_late_receipt_of_an_old_attempt_is_counted_only(self) -> None:
        dispatcher = self.dispatcher()
        first = dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        self.assertTrue(first["ok"], first)
        self.ledger.append("stale", TASK, reason="lease_expired")
        second = dispatcher.dispatch(self.card(), agent="slow", workdir=str(self.home))
        self.assertTrue(second["ok"], second)
        self.assertEqual(int(second["epoch"]), 2)
        # a receipt of the first attempt arrives late
        self.ledger.append(
            "done",
            TASK,
            verdict="pass",
            acceptance_ok=True,
            exit_code=0,
            attempt_id=first["attempt_id"],
            epoch=int(first["epoch"]),
        )
        state = self.ledger.state_of(TASK)
        self.assertGreaterEqual(int(state.get("late_receipts") or 0), 1)
        # the state of the task is the one of the current attempt
        self.assertEqual(state["status"], "done")
        self.assertEqual(int(state["epoch"]), 2)


if __name__ == "__main__":  # pragma: no cover - manual run
    unittest.main()
