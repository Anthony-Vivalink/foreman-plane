"""R6-FIX · item 1 — the authority of the lease (one conditional update).

The acceptance classes of this file:

1. **the loss of the lease is irreversible** — a second check can never
   give the lease back to an attempt that lost it.
2. **an unknown state is a refusal** — no state at all means: the
   attempt may not write and may not renew.
3. **the lock of the task times out and recovers** — a busy lock stops
   the renewal, a free lock lets it work again.
4. **a controlled clock across the 900 s** — a lease that is older than
   the lease time is refused, a fresh one is allowed.
5. **a broken heartbeat fails closed** — an exception in the heartbeat
   stops the worker and the receipt is red.
6. **a child that ignores SIGTERM dies** — the cleanup waits for the
   whole process group.
7. **the backoff checks the lease again** — no second execution body is
   started after a takeover.

Only temporary directories are used — the production ledger, the idmap
and the production resources are never touched.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.ledger import Ledger, iso, utcnow  # noqa: E402
from foreman_plane.runner import (  # noqa: E402
    LEASE_LOST_EXIT_CODE,
    Dispatcher,
    RunResult,
    Runner,
)

TASK = "T-20261221-62"


class _Body:
    """A body that counts its own runs and can take the task over."""

    def __init__(self, exit_code: int = 0):
        self.exit_code = exit_code
        self.calls = 0
        self.on_run = None

    def run(
        self,
        task,
        workdir=None,
        agent=None,
        task_id=None,
        completed_steps=None,
        attempt_id=None,
        attempt_dir=None,
        token_map=None,
        tick=None,
        tick_interval_s=30.0,
        lease_state=None,
    ) -> RunResult:
        self.calls += 1
        for line in (task or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("【验收】"):
                target = stripped[len("【验收】"):].strip().split("::")[0].strip()
                if target:
                    path = Path(target)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("artefact of the body\n", encoding="utf-8")
                break
        if self.on_run is not None:
            self.on_run(self)
        return RunResult(exit_code=self.exit_code, stdout="", stderr="")


class LeaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.production.mkdir(parents=True, exist_ok=True)
        self.config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                # the production lease: 900 s
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        self.ledger = Ledger(self.config.ledger_path)
        agents = {
            "agents": {
                "writer": {
                    "command": f'"{sys.executable}" -c "pass" {{task}}',
                    "retry": {
                        "max_attempts": 3,
                        "base_delay_s": 0.5,
                        "retry_on_exit_codes": [1],
                    },
                },
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")

    # ------------------------------------------------------------------
    def dispatcher(self, body=None) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def card(self, acceptance: str | None = None, task_id: str = TASK) -> str:
        lines = [f"【id】{task_id}"]
        if acceptance is not None:
            lines.append(f"【验收】{acceptance}")
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def takeover(self, task_id: str = TASK, epoch: int = 2) -> None:
        self.ledger.append(
            "attempt",
            task_id,
            attempt_id=f"{task_id}-a02",
            epoch=epoch,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{task_id}-a02"),
            lease_expires_at=iso(utcnow()),
            lease_s=900,
        )

    def events(self, kind: str, task_id: str = TASK) -> list[dict]:
        return [
            record for record in self.ledger.events(task_id) if record["event"] == kind
        ]


# ----------------------------------------------------------------------
# 1 + 2 — the loss of the lease is irreversible
# ----------------------------------------------------------------------
class LeaseAuthorityTests(LeaseTestCase):
    def test_an_unknown_state_is_a_refusal(self) -> None:
        dispatcher = self.dispatcher()
        # no state at all: the attempt may not write
        granted, reason = dispatcher._commit_admission(
            "T-20261221-unknown", "T-20261221-unknown-a01", 1, utcnow()
        )
        self.assertFalse(granted)
        self.assertEqual(reason, "unknown_state")

    def test_the_loss_of_the_lease_cannot_be_overturned(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "irreversible.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        def takeover(_body) -> None:
            self.takeover()

        body.on_run = takeover
        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))
        self.assertTrue(receipt.get("superseded"), receipt)

        # the state looks like the old attempt again …
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a01",
            epoch=1,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{TASK}-a01"),
            lease_expires_at=iso(utcnow()),
            lease_s=900,
        )
        # … but the loss of the lease is irreversible
        self.assertFalse(
            dispatcher._renew_lease(TASK, f"{TASK}-a01", 1),
            "a second check gave the lease back to an attempt that lost it",
        )
        self.assertFalse(
            dispatcher._renew_lease(TASK, f"{TASK}-a01", 1),
            "the loss of the lease was overturned",
        )

    def test_the_backoff_checks_the_lease_again(self) -> None:
        body = _Body(exit_code=1)
        dispatcher = self.dispatcher(body)
        final = self.production / "backoff.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        def takeover(_body) -> None:
            # a newer generation takes the task over while the body runs
            self.takeover()

        body.on_run = takeover
        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        self.assertEqual(body.calls, 1, "a second execution body was started")
        self.assertTrue(receipt.get("superseded"), receipt)
        self.assertFalse(final.exists())

    def test_the_renewal_stops_while_the_lock_is_busy_and_works_again(self) -> None:
        dispatcher = self.dispatcher()
        lock_path = dispatcher._lease_lock_path(TASK)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("{}", encoding="utf-8")
        try:
            # somebody else holds the lock of the task
            self.assertFalse(dispatcher._renew_lease(TASK, f"{TASK}-a01", 1))
            self.assertEqual(self.events("heartbeat"), [])
        finally:
            lock_path.unlink(missing_ok=True)
        # the lock is free again — the renewal works
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a01",
            epoch=1,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{TASK}-a01"),
            lease_expires_at=iso(utcnow()),
            lease_s=900,
        )
        self.ledger.append(
            "running",
            TASK,
            agent="writer",
            attempt_id=f"{TASK}-a01",
            epoch=1,
            lease_expires_at=iso(utcnow() + timedelta(seconds=900)),
            lease_s=900,
        )
        self.assertTrue(dispatcher._renew_lease(TASK, f"{TASK}-a01", 1))
        self.assertEqual(len(self.events("heartbeat")), 1)

    def test_a_controlled_clock_across_the_900_s(self) -> None:
        dispatcher = self.dispatcher()
        # a running attempt with the production lease of 900 s
        self.ledger.append(
            "attempt",
            TASK,
            attempt_id=f"{TASK}-a01",
            epoch=1,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{TASK}-a01"),
            lease_expires_at=iso(utcnow() + timedelta(seconds=900)),
            lease_s=900,
        )
        self.ledger.append(
            "running",
            TASK,
            agent="writer",
            attempt_id=f"{TASK}-a01",
            epoch=1,
            lease_expires_at=iso(utcnow() + timedelta(seconds=900)),
            lease_s=900,
        )

        # the lease is still alive …
        granted, reason = dispatcher._commit_admission(
            TASK, f"{TASK}-a01", 1, utcnow() + timedelta(seconds=899)
        )
        self.assertTrue(granted, reason)
        # … and 901 s later it is not
        granted, reason = dispatcher._commit_admission(
            TASK, f"{TASK}-a01", 1, utcnow() + timedelta(seconds=901)
        )
        self.assertFalse(granted)
        self.assertEqual(reason, "lease_expired")


# ----------------------------------------------------------------------
# 5 — a broken heartbeat fails closed
# ----------------------------------------------------------------------
class HeartbeatTests(LeaseTestCase):
    def test_a_broken_heartbeat_stops_the_worker(self) -> None:
        agents = {
            "agents": {
                "sleeper": {
                    "command": f'"{sys.executable}" -c "import time; time.sleep(60)" {{task}}'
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
        runner = Runner(config, agent="sleeper")

        def tick() -> None:
            raise RuntimeError("the ledger is not writable")

        started = time.monotonic()
        result = runner.run(
            "do something",
            agent="sleeper",
            tick=tick,
            tick_interval_s=0.2,
            workdir=str(self.home),
        )
        duration = time.monotonic() - started
        self.assertEqual(result.exit_code, LEASE_LOST_EXIT_CODE, result)
        self.assertIn("heartbeat", result.stderr)
        self.assertLess(duration, 30, "the worker was not stopped")

    def test_a_tick_that_raises_does_not_leave_a_worker_behind(self) -> None:
        agents = {
            "agents": {
                "sleeper": {
                    "command": f'"{sys.executable}" -c "import time; time.sleep(60)" {{task}}'
                }
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        marker = self.home / "worker.pid"
        script = self.home / "worker.py"
        script.write_text(
            "import os, pathlib, sys, time\n"
            f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        agents["agents"]["sleeper"]["command"] = f'"{sys.executable}" "{script}" {{task}}'
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")
        config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        runner = Runner(config, agent="sleeper")

        def tick() -> None:
            raise RuntimeError("boom")

        runner.run(
            "do something",
            agent="sleeper",
            tick=tick,
            tick_interval_s=0.2,
            workdir=str(self.home),
        )
        self.assertTrue(marker.is_file(), "the worker never started")
        pid = int(marker.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 10
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                alive = False
                break
            time.sleep(0.1)
        self.assertFalse(alive, "the worker survived the broken heartbeat")


# ----------------------------------------------------------------------
# 6 — a child that ignores SIGTERM dies
# ----------------------------------------------------------------------
class ProcessGroupTests(unittest.TestCase):
    def test_a_child_that_ignores_sigterm_is_killed(self) -> None:
        script = (
            "import os, signal, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c',"
            " 'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
            "time.sleep(300)'])\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(300)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().decode("utf-8").strip()
        child_pid = int(line)
        self.assertTrue(Runner._process_group_members(os.getpgid(proc.pid)))
        survivors = Runner._stop_process_tree(proc, grace_s=1.0)
        self.assertEqual(survivors, [], "a child of the group survived")
        deadline = time.monotonic() + 10
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except OSError:
                alive = False
                break
            time.sleep(0.1)
        self.assertFalse(alive, "the child that ignores SIGTERM is still alive")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
