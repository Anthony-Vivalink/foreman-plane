"""R7-FIX — acceptance tests for the five M-items.

Each test maps to one of the defects named in the R6 review:

* M1 — a lost lease is irreversible, cancel/finalisation share the task
  lock, and a terminal receipt cannot be appended outside it;
* M2 — expiry, malformed leases and an expired heartbeat are refused;
* M3 — a losing generation never rolls back a published winner, and the
  body always runs in the isolation area;
* M4 — acceptance, missing stages and residual process trees block the
  publish; the receipt is bound to the published version by a commit id;
* M5 — a batch lock does not self-block, stale locks are reclaimed and an
  exception during a batch releases the locks already taken.

Only temporary directories are used.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace
from datetime import timedelta

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.guards import GuardError, GuardSettings, ResourceGuard  # noqa: E402
from foreman_plane.isolation import Isolation, build_write_set  # noqa: E402
from foreman_plane.ledger import Ledger, iso, utcnow  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-71"


class _Body:
    def __init__(self, content="artefact\n", exit_code=0, residual_pids=None, write=True):
        self.content = content
        self.exit_code = exit_code
        self.residual_pids = residual_pids or []
        self.write = write
        self.calls = 0
        self.on_run = None

    def run(self, task, workdir=None, agent=None, task_id=None, completed_steps=None,
            attempt_id=None, attempt_dir=None, token_map=None, tick=None,
            tick_interval_s=30.0, lease_state=None) -> RunResult:
        self.calls += 1
        if self.write:
            for line in (task or "").splitlines():
                stripped = line.strip()
                if stripped.startswith("【验收】"):
                    target = stripped[len("【验收】"):].strip().split("::")[0].strip()
                    if target:
                        path = Path(target)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(self.content, encoding="utf-8")
                    break
        if self.on_run is not None:
            self.on_run(self)
        return RunResult(
            exit_code=self.exit_code, stdout="", stderr="",
            residual_pids=list(self.residual_pids),
        )


class R7TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.production.mkdir(parents=True, exist_ok=True)
        self.agents = {
            "agents": {
                "writer": {"command": f'"{sys.executable}" -c "pass" {{task}}'},
            }
        }
        (self.home / "agents.json").write_text(json.dumps(self.agents), encoding="utf-8")
        self.config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        self.ledger = Ledger(self.config.ledger_path)

    def dispatcher(self, body=None) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def card(self, final: Path, task_id: str = TASK) -> str:
        return f"【id】{task_id}\n【验收】{final}::min_bytes=1\n干活。\n"

    def events(self, kind: str, task_id: str = TASK) -> list[dict]:
        return [r for r in self.ledger.events(task_id) if r.get("event") == kind]


class M1FinalisationTests(R7TestCase):
    def test_sticky_lease_loss_blocks_the_commit(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "sticky.md"

        def lose(_body) -> None:
            state = self.ledger.state_of(TASK) or {}
            dispatcher._mark_lease_lost(TASK, state.get("epoch"), "tick_failed")

        body.on_run = lose
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "rejected", receipt)
        self.assertEqual(receipt.get("commit_reason"), "lease_lost", receipt)
        self.assertFalse(final.exists(), "a lost lease published its bytes")
        self.assertEqual(self.events("done"), [])
        self.assertTrue(self.events("superseded"))

    def test_a_cancel_inside_the_run_blocks_the_publish(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "cancelled.md"
        body.on_run = lambda _b: dispatcher.cancel(TASK, "user")
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "rejected", receipt)
        self.assertEqual(receipt.get("commit_reason"), "task_cancelled", receipt)
        self.assertFalse(final.exists())
        self.assertEqual(self.events("done"), [])
        self.assertTrue(self.events("superseded"))

    def test_a_cancel_after_the_commit_cannot_discard_the_receipt(self) -> None:
        """R8 — commit and receipt share the task lock.

        A cancel that arrives after the commit released its lock can no
        longer split the publish from its receipt: the done event was
        written while the lock was still held.
        """
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "late-cancel.md"
        original = dispatcher._commit_isolation

        def commit_then_cancel(*args, **kwargs):
            fields = original(*args, **kwargs)
            dispatcher.cancel(TASK, "after commit")
            return fields

        dispatcher._commit_isolation = commit_then_cancel
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "published", receipt)
        self.assertTrue(final.exists())
        self.assertTrue(self.events("done"))
        self.assertFalse(self.events("superseded"))
        self.assertTrue(receipt.get("ok"), receipt)


class M2LeaseTests(R7TestCase):
    def test_an_expired_same_epoch_lease_cannot_commit(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "expired.md"

        def expire(_body) -> None:
            state = self.ledger.state_of(TASK) or {}
            self.ledger.append(
                "running",
                TASK,
                attempt_id=state.get("attempt_id"),
                epoch=state.get("epoch"),
                lease_s=900,
                lease_expires_at=iso(utcnow()),
            )

        body.on_run = expire
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "rejected", receipt)
        self.assertEqual(receipt.get("commit_reason"), "lease_expired", receipt)
        self.assertFalse(final.exists())
        done = self.events("done")
        self.assertTrue(done)
        self.assertEqual(done[-1].get("verdict"), "fail")

    def test_a_corrupt_lease_is_reclaimed_as_unknown(self) -> None:
        self.ledger.append(
            "attempt", TASK, attempt_id=TASK + "-a01", epoch=1,
            lease_s=900, lease_expires_at=iso(utcnow()),
        )
        self.ledger.append(
            "running", TASK, attempt_id=TASK + "-a01", epoch=1,
            lease_s=900, lease_expires_at="not-a-time",
        )
        result = self.dispatcher().reclaim(TASK)
        self.assertEqual(result["marked"], [], result)
        self.assertTrue(
            any(item.get("reason") == "lease_unknown" for item in result["skipped"]),
            result,
        )
        self.assertEqual(self.events("stale"), [])

    def test_a_corrupt_epoch_lease_is_refused(self) -> None:
        dispatcher = self.dispatcher()
        state = {
            "status": "running",
            "attempt_id": TASK + "-a01",
            "epoch": "bad",
            "lease_s": 900,
            "lease_expires_at": iso(utcnow() + timedelta(minutes=10)),
        }
        # Lease authority must use the state from the same receipt view.
        snapshot = dispatcher.ledger.decision_snapshot()
        with mock.patch.object(dispatcher.ledger, "decision_snapshot", return_value=snapshot), \
                mock.patch.object(snapshot, "state_of", return_value=state):
            granted, reason, _ = dispatcher._lease_authority(
                TASK, TASK + "-a01", 1, utcnow(), action="heartbeat"
            )
        self.assertFalse(granted)
        self.assertEqual(reason, "epoch_invalid")


class M3IsolationTests(R7TestCase):
    def test_the_winner_published_before_detection_is_never_rolled_back(self) -> None:
        final = self.production / "winner.md"
        final.write_text("OLD\n", encoding="utf-8")
        card_text = self.card(final)
        card = parse_task_card(card_text)
        old_dir = self.home / "attempts" / "old-a01"
        old_dir.mkdir(parents=True, exist_ok=True)
        old_iso = Isolation(old_dir)
        old_ws = old_iso.bind(build_write_set(card, self.home))
        snapshot = old_iso.snapshot(old_ws)

        # the winner publishes NEW after the old snapshot, before the old
        # generation commits; the old commit must not restore OLD.
        body = _Body(content="NEW\n")
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(card_text, agent="writer", workdir=str(self.home))
        self.assertTrue(receipt.get("ok"), receipt)
        self.assertEqual(final.read_text(encoding="utf-8"), "NEW\n")

        fields = dispatcher._commit_isolation(
            card, "old-a01", 99, old_ws, old_iso, snapshot, utcnow(),
            seeded=None,
            execution=RunResult(exit_code=0, stdout="", stderr=""),
            acceptance=SimpleNamespace(ok=True, reason="ok"),
            precheck=(True, "ok"),
        )
        self.assertEqual(fields.get("commit"), "rejected", fields)
        self.assertEqual(final.read_text(encoding="utf-8"), "NEW\n")

    def test_successful_commit_records_sidecar_and_commit_id(self) -> None:
        final = self.production / "bound.md"
        dispatcher = self.dispatcher(_Body(content="BOUND\n"))
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))
        self.assertTrue(receipt.get("ok"), receipt)
        commit_id = receipt.get("commit_id")
        self.assertTrue(commit_id, receipt)
        done = self.events("done")[-1]
        self.assertEqual(done.get("commit_id"), commit_id)
        sidecar = next((self.home / "published").glob("*.json"))
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(payload.get("commit_id"), commit_id)
        self.assertEqual(payload.get("task_id"), TASK)
        self.assertEqual(
            done["published_version"]["files"][str(final)]["sha256"],
            hashlib.sha256(final.read_bytes()).hexdigest(),
        )


class M4PrecheckTests(R7TestCase):
    def test_residual_process_tree_blocks_the_publish(self) -> None:
        body = _Body(residual_pids=[424242])
        final = self.production / "residual.md"
        receipt = self.dispatcher(body).dispatch(
            self.card(final), agent="writer", workdir=str(self.home)
        )
        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertEqual(receipt.get("commit_reason"), "process_tree_residual", receipt)
        self.assertFalse(final.exists())
        self.assertFalse(receipt.get("ok"))

    def test_a_missing_stage_is_not_published(self) -> None:
        body = _Body(write=False)
        final = self.production / "missing.md"
        receipt = self.dispatcher(body).dispatch(
            self.card(final), agent="writer", workdir=str(self.home)
        )
        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertFalse(final.exists())
        done = self.events("done")[-1]
        self.assertEqual(done.get("verdict"), "fail")
        self.assertIs(done.get("acceptance_ok"), False)


class M5GuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.settings = GuardSettings(lock_dir=str(self.home / "locks"))

    def test_same_owner_does_not_self_block_a_parent_and_child(self) -> None:
        guard = ResourceGuard(self.settings)
        paths = guard.acquire_many(["/srv/app/out.md", "/srv/app"], owner="same")
        self.assertEqual(len(paths), 2)
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app", owner="other")
        guard.release_paths(paths, owner="same")
        other = guard.acquire("/srv/app", owner="other")
        self.assertIsNotNone(other)
        guard.release_paths([other], owner="other")

    def test_a_stale_dead_lock_is_reclaimed(self) -> None:
        guard = ResourceGuard(self.settings)
        path = guard._lock_path("/srv/app/x")
        path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(["true"])
        proc.wait()
        path.write_text(
            json.dumps({"resource": "/srv/app/x", "pid": proc.pid, "owner": "dead"}),
            encoding="utf-8",
        )
        old = time.time() - 7200
        os.utime(path, (old, old))
        acquired = guard.acquire("/srv/app/x", owner="me")
        self.assertIsNotNone(acquired)
        guard.release_paths([acquired], owner="me")

    def test_an_exception_in_a_batch_releases_the_locks_taken(self) -> None:
        guard = ResourceGuard(self.settings)
        original = guard.acquire
        calls = {"n": 0}

        def flaky(resource, *, owner=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk full")
            return original(resource, owner=owner)

        guard.acquire = flaky
        with self.assertRaises(OSError):
            guard.acquire_many(["/srv/app/a", "/srv/app/b"], owner="me")
        remaining = list((self.home / "locks").glob("resource-*.lock"))
        self.assertEqual(remaining, [], "a partial batch kept a resource lock")

    def test_a_half_written_namespace_lock_fails_closed(self) -> None:
        guard = ResourceGuard(self.settings)
        lock_dir = self.home / "locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        (lock_dir / ".resource-namespace.lock").write_text("{", encoding="utf-8")
        with guard._namespace(timeout_s=0.05) as ok:
            self.assertFalse(ok)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
