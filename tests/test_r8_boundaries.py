"""R8-FIX — regression tests for the write-permission and commit boundary.

Covers the acceptance list of the R8 review item:

* lock-busy: refused without touching a final target or marking a lease lost;
* shared guard: two threads of one guard, and two guard instances, cannot
  enter overlapping resources;
* post-acceptance byte swap: the staged bytes changed after acceptance are
  rejected by the digest bound at freeze time;
* half batch: a crash journal is recovered by rolling every target back;
* terminal split: the done receipt is appended while the task lock is held;
* residual process tree: a failed run with survivors is never retried;
* persistent lease loss: a second Dispatcher instance sees the revocation;
* directory + contained acceptance file: the file is not mistaken for a
  directory.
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
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.guards import GuardError, GuardSettings, ResourceGuard  # noqa: E402
from foreman_plane.isolation import Isolation, WriteSet, build_write_set  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RetryPolicy, RunResult  # noqa: E402
import foreman_plane.runner as runner_mod  # noqa: E402

TASK = "T-20261221-81"


class _Body:
    def __init__(self, content="accepted\n", exit_code=0, residual_pids=None, write=True):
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
            exit_code=self.exit_code,
            stdout="",
            stderr="",
            residual_pids=list(self.residual_pids),
        )


class R8TestCase(unittest.TestCase):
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


class LockBusyTests(R8TestCase):
    def test_busy_task_lock_refuses_without_touching_final(self) -> None:
        body = _Body(content="accepted\n")
        dispatcher = self.dispatcher(body)
        final = self.production / "busy.md"
        final.write_text("OLD\n", encoding="utf-8")
        lock = dispatcher._lease_lock_path(TASK)

        def busy(_body) -> None:
            lock.parent.mkdir(parents=True, exist_ok=True)
            lock.write_text(
                json.dumps(
                    {
                        "task_id": TASK,
                        "pid": os.getpid(),
                        "token": "held-by-test",
                        "at": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            # an unknown author changed the final target directly while
            # the task lock was held elsewhere
            final.write_text("UNKNOWN\n", encoding="utf-8")

        body.on_run = busy
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))
        self.assertEqual(receipt.get("commit"), "rejected", receipt)
        self.assertEqual(receipt.get("commit_reason"), "task_lock_busy", receipt)
        self.assertEqual(final.read_text(encoding="utf-8"), "UNKNOWN\n")
        self.assertEqual(self.events("done"), [])
        self.assertEqual(self.events("write_rejected"), [])
        self.assertFalse(dispatcher._lease_is_lost(TASK, receipt.get("epoch")))
        self.assertFalse((self.home / "lease_loss").exists())


class SharedGuardTests(R8TestCase):
    def guard(self):
        return ResourceGuard(GuardSettings(lock_dir=str(self.home / "locks")))

    def test_same_guard_second_thread_cannot_enter_namespace(self) -> None:
        guard = self.guard()
        entered = threading.Event()
        result: list[object] = []

        def contender() -> None:
            try:
                with guard._namespace(timeout_s=0.2) as ok:
                    if not ok:
                        result.append("resource_namespace_busy")
                        return
                    guard.acquire("/srv/app/x", owner="B")
                    result.append("acquired")
            except GuardError as exc:
                result.append(str(exc))
            finally:
                guard.release()

        with guard._namespace(timeout_s=0.5):
            entered.set()
            thread = threading.Thread(target=contender)
            thread.start()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive(), "second thread entered the namespace")
        self.assertTrue(entered.is_set())
        self.assertEqual(len(result), 1)
        self.assertNotEqual(result[0], "acquired", result)

    def test_two_instances_overlap_parent_and_child(self) -> None:
        one = self.guard()
        two = self.guard()
        try:
            one.acquire("/srv/app", owner="A")
            with self.assertRaises(GuardError) as caught:
                two.acquire_many(["/srv/app/x"], owner="B")
            self.assertIn("resource_busy", str(caught.exception))
        finally:
            one.release()
            two.release()


class ByteFreezeTests(R8TestCase):
    def test_stage_swap_after_acceptance_is_rejected(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        final = self.production / "swap.md"
        original_verify = runner_mod.verify

        def verify_then_swap(*args, **kwargs):
            acceptance = original_verify(*args, **kwargs)
            if acceptance.path and acceptance.ok:
                # another thread / a still-alive body replaces accepted bytes
                Path(acceptance.path).write_text("BAD\n", encoding="utf-8")
            return acceptance

        with mock.patch.object(runner_mod, "verify", side_effect=verify_then_swap):
            receipt = dispatcher.dispatch(
                self.card(final), agent="writer", workdir=str(self.home)
            )
        self.assertFalse(final.exists(), "bytes that were never accepted were published")
        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertEqual(receipt.get("commit_reason"), "freeze_failed", receipt)
        self.assertEqual(self.events("done")[-1].get("verdict"), "fail")


class HalfBatchTests(R8TestCase):
    def test_crash_journal_of_the_legacy_format_is_quarantined(self) -> None:
        """R10-FIX (§3.2-2) — a journal without ``new_sha256``/``switched``
        cannot prove which bytes it switched, so it is quarantined and
        **nothing** in the production tree is touched."""

        attempt = self.home / "attempt-recover"
        isolation = Isolation(attempt)
        a = self.production / "a.txt"
        b = self.production / "b.txt"
        a.write_text("NEW-A\n", encoding="utf-8")
        b.write_text("OLD-B\n", encoding="utf-8")
        backup = isolation.control_root / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        back_a = backup / "a.txt"
        back_b = backup / "b.txt"
        back_a.write_text("OLD-A\n", encoding="utf-8")
        back_b.write_text("OLD-B\n", encoding="utf-8")
        journal = self.home / "commits" / "task.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text(
            json.dumps(
                {
                    "meta": {"task_id": TASK},
                    "phase": "switching",
                    "ops": [
                        {
                            "dst": str(a),
                            "existed": True,
                            "is_dir": False,
                            "backup": str(back_a),
                        },
                        {
                            "dst": str(b),
                            "existed": True,
                            "is_dir": False,
                            "backup": str(back_b),
                        },
                    ],
                    "temps": [],
                }
            ),
            encoding="utf-8",
        )

        isolation.publish(
            WriteSet(), journal_path=journal, journal_meta={"task_id": TASK}
        )

        self.assertEqual(a.read_text(encoding="utf-8"), "NEW-A\n")
        self.assertEqual(b.read_text(encoding="utf-8"), "OLD-B\n")
        actions = [item.get("action") for item in isolation.recovered_journals]
        self.assertIn("quarantined_legacy", actions, isolation.recovered_journals)
        self.assertTrue(isolation.publish_errors, "the publish must fail closed")
        archived = list((isolation.control_root / "journal-quarantine").glob("*"))
        self.assertTrue(archived, "the quarantined journal is kept as evidence")


class TerminalSplitTests(R8TestCase):
    def test_done_receipt_is_appended_while_task_lock_is_held(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "terminal.md"
        original_append = dispatcher.ledger.append
        seen: dict[str, bool] = {}

        def spy(event, *args, **kwargs):
            if event == "done":
                seen["lock_held"] = dispatcher._lease_lock_path(TASK).exists()
            return original_append(event, *args, **kwargs)

        dispatcher.ledger.append = spy
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))
        self.assertEqual(receipt.get("commit"), "published", receipt)
        self.assertTrue(final.exists())
        self.assertTrue(seen.get("lock_held"), "done was appended outside the task lock")


class ResidualRetryTests(R8TestCase):
    def test_residual_process_tree_is_never_retried(self) -> None:
        body = _Body(exit_code=124, residual_pids=[424242])
        dispatcher = self.dispatcher(body)
        dispatcher.retry_policy = lambda _agent: RetryPolicy(3, 0.0, (124,))  # type: ignore[method-assign]
        final = self.production / "residual.md"
        receipt = dispatcher.dispatch(self.card(final), agent="writer", workdir=str(self.home))
        self.assertEqual(body.calls, 1, "a run with residual processes was retried")
        self.assertEqual(receipt.get("residual_pids"), [424242])
        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertEqual(receipt.get("commit_reason"), "process_tree_residual", receipt)
        self.assertTrue(self.events("retry_refused"))
        self.assertEqual(self.events("retry"), [])
        self.assertEqual(self.events("done")[-1].get("residual_pids"), [424242])


class PersistentLeaseLossTests(R8TestCase):
    def test_second_instance_sees_revoked_generation(self) -> None:
        body = _Body()
        first = self.dispatcher(body)
        epoch = 7
        first._mark_lease_lost(TASK, epoch, "tick_failed")
        second = self.dispatcher(_Body())
        self.assertTrue(second._lease_is_lost(TASK, epoch))
        self.assertFalse(second._lease_is_lost(TASK, epoch + 1))


class DirectoryAcceptanceTests(R8TestCase):
    def test_file_inside_declared_directory_is_not_a_scope(self) -> None:
        (self.production / "out").mkdir()
        final = self.production / "out" / "report"
        card = SimpleNamespace(
            acceptance=f"{final}::min_bytes=1",
            writable_paths=[str(self.production / "out")],
            needs_api=[],
        )
        isolation = Isolation(self.home / "attempt-dir")
        write_set = isolation.bind(build_write_set(card, str(self.home)))
        by_final = {target.final: target for target in write_set.targets}
        self.assertTrue(by_final[str(self.production / "out")].scope)
        self.assertFalse(by_final[str(final)].scope)
        target = by_final[str(final)]
        Path(target.staged).parent.mkdir(parents=True, exist_ok=True)
        Path(target.staged).write_text("report\n", encoding="utf-8")
        errors = isolation.precheck(write_set)
        self.assertNotIn("expected_directory", [item.get("error") for item in errors])


if __name__ == "__main__":
    unittest.main()
