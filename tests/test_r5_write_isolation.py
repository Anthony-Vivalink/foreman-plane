"""R5-FIX · P0-1 — write isolation, commit endpoint and shared task lock.

The four acceptance classes of the R5 review:

1. **跨 900 s 续租失败** — the renewal of the lease fails while the
   worker runs: the worker is stopped, the receipt does not close the
   task and **nothing** is published to the final target.
2. **接管后旧单晚写** — after a takeover the old attempt writes late:
   the final target carries **zero** bytes of the old generation.
3. **不同报告同资源互斥** — two different reports that write the same
   production file are mutually exclusive: the second one is refused.
4. **失租后不再重试** — after the loss of the lease no second execution
   body is started.

Only temporary directories are used — the production ledger, the idmap
and the production resources are never touched.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import (  # noqa: E402
    Isolation,
    build_write_set,
    parse_acceptance_path,
)
from foreman_plane.ledger import Ledger, iso, utcnow  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-51"
TASK_B = "T-20261221-52"

#: A body that follows the card: it writes the file the acceptance names.
WRITER = """import os
import pathlib
import sys
import time

card = sys.argv[1] if len(sys.argv) > 1 else ""
target = ""
for line in card.splitlines():
    stripped = line.strip()
    for marker in ("【验收】", "[acceptance]", "验收:"):
        if stripped.startswith(marker):
            target = stripped[len(marker):].strip().split("::")[0].strip()
            break
    if target:
        break
if not target:
    sys.stderr.write("no acceptance path in the card\\n")
    sys.exit(3)
path = pathlib.Path(target)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text("artefact of the body\\n" * 3, encoding="utf-8")
time.sleep(float(os.environ.get("SLEEP_S", "0")))
"""

#: A body that ignores the isolation and writes the final target directly.
ROGUE = """import os
import pathlib
import time

final = os.environ["FINAL_TARGET"]
path = pathlib.Path(final)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text("rogue bytes of an old generation\\n", encoding="utf-8")
time.sleep(float(os.environ.get("SLEEP_S", "0")))
"""

#: A body that counts its own runs and fails with a retryable exit code.
COUNTER = """import os
import pathlib
import sys

counter = pathlib.Path(os.environ["COUNTER_FILE"])
counter.parent.mkdir(parents=True, exist_ok=True)
text = counter.read_text(encoding="utf-8") if counter.exists() else ""
counter.write_text(text + "run\\n", encoding="utf-8")
sys.exit(int(os.environ.get("EXIT_CODE", "1")))
"""


class IsolationTestCase(unittest.TestCase):
    """Shared plumbing: a temporary plane home with a short lease."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.production.mkdir(parents=True, exist_ok=True)
        self.writer = self.home / "writer.py"
        self.writer.write_text(WRITER, encoding="utf-8")
        self.rogue = self.home / "rogue.py"
        self.rogue.write_text(ROGUE, encoding="utf-8")
        self.counter = self.home / "counter.py"
        self.counter.write_text(COUNTER, encoding="utf-8")
        agents = {
            "agents": {
                "writer": {
                    "command": f'"{sys.executable}" "{self.writer}" {{task}}',
                },
                "rogue": {
                    "command": f'"{sys.executable}" "{self.rogue}" {{task}}',
                },
                "counter": {
                    "command": f'"{sys.executable}" "{self.counter}" {{task}}',
                    "retry": {
                        "max_attempts": 3,
                        "base_delay_s": 0.1,
                        "retry_on_exit_codes": [1],
                    },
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

    # ------------------------------------------------------------------
    def dispatcher(self, runner=None) -> Dispatcher:
        return Dispatcher(self.config, runner=runner)

    def card(
        self,
        task_id: str = TASK,
        acceptance: str | None = None,
        writable: list[str] | None = None,
    ) -> str:
        lines = [f"【id】{task_id}"]
        if acceptance is not None:
            lines.append(f"【验收】{acceptance}")
        if writable:
            lines.append("【可写路径】" + " ".join(writable))
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def events(self, kind: str, task_id: str = TASK) -> list[dict]:
        return [
            record for record in self.ledger.events(task_id) if record["event"] == kind
        ]

    def takeover(self, task_id: str = TASK, epoch: int = 2) -> None:
        """A newer attempt takes the task over while the old one runs."""
        self.ledger.append(
            "attempt",
            task_id,
            attempt_id=f"{task_id}-a02",
            epoch=epoch,
            reason="dispatch",
            attempt_dir=str(self.home / "attempts" / f"{task_id}-a02"),
            lease_expires_at=iso(utcnow()),
            lease_s=4,
        )


# ----------------------------------------------------------------------
# 1 — the renewal of the lease fails while the worker runs
# ----------------------------------------------------------------------
class LeaseLossTests(IsolationTestCase):
    def test_a_lost_lease_publishes_nothing_and_closes_no_task(self) -> None:
        dispatcher = self.dispatcher()
        final = self.production / "report.md"
        card = self.card(acceptance=f"{final}::min_bytes=3")

        outcome: dict = {}

        def run() -> None:
            outcome["receipt"] = dispatcher.dispatch(
                card, agent="writer", workdir=str(self.home)
            )

        os.environ["SLEEP_S"] = "5"
        self.addCleanup(os.environ.pop, "SLEEP_S", None)
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(1.0)
        # the plane loses the task: a newer attempt takes over
        self.takeover()
        thread.join(40)

        receipt = outcome.get("receipt")
        self.assertIsNotNone(receipt, "the dispatch did not finish")
        kinds = [record["event"] for record in self.ledger.events(TASK)]
        self.assertNotIn("done", kinds, "a lost lease closed the task")
        self.assertIn("superseded", kinds)
        # the artefact of the body exists in the isolation area …
        staged = list((self.home / "attempts").glob("*/_stage/**/report.md"))
        self.assertTrue(staged, "the body did not write its artefact at all")
        # … but the final target was **not** written
        self.assertFalse(
            final.exists(),
            "the artefact of an attempt that lost the lease was published",
        )
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertTrue(self.events("write_rejected"))

    def test_the_worker_is_stopped_when_the_lease_is_lost(self) -> None:
        dispatcher = self.dispatcher()
        final = self.production / "stopped.md"
        card = self.card(acceptance=f"{final}::min_bytes=3")
        os.environ["SLEEP_S"] = "30"
        self.addCleanup(os.environ.pop, "SLEEP_S", None)
        outcome: dict = {}

        def run() -> None:
            outcome["receipt"] = dispatcher.dispatch(
                card, agent="writer", workdir=str(self.home)
            )

        started = time.monotonic()
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(1.0)
        self.takeover()
        thread.join(40)
        duration = time.monotonic() - started
        self.assertLess(duration, 25, "the worker was not stopped after the lease loss")
        receipt = outcome.get("receipt")
        self.assertIsNotNone(receipt)
        self.assertEqual(int(receipt.get("exit_code") or 0), 143)
        self.assertFalse(final.exists())


# ----------------------------------------------------------------------
# 2 — after a takeover the old attempt writes late
# ----------------------------------------------------------------------
class LateWriteTests(IsolationTestCase):
    def test_a_direct_write_of_the_old_generation_is_not_published(self) -> None:
        dispatcher = self.dispatcher()
        final = self.production / "late.md"
        card = self.card(acceptance=f"{final}::min_bytes=3")
        os.environ["FINAL_TARGET"] = str(final)
        os.environ["SLEEP_S"] = "5"
        self.addCleanup(os.environ.pop, "FINAL_TARGET", None)
        self.addCleanup(os.environ.pop, "SLEEP_S", None)

        outcome: dict = {}

        def run() -> None:
            outcome["receipt"] = dispatcher.dispatch(
                card, agent="rogue", workdir=str(self.home)
            )

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(1.0)
        self.takeover()
        thread.join(40)
        receipt = outcome.get("receipt")
        self.assertIsNotNone(receipt)
        # R9-FIX (§3.3) — an unauthorised generation may not restore or
        # roll back a final target: ownership of the bytes on disk cannot
        # be proven, so the unknown writer's bytes are left untouched.
        self.assertTrue(final.exists())
        self.assertIn("rogue bytes", final.read_text(encoding="utf-8"))
        rejected = self.events("write_rejected")
        self.assertTrue(rejected, "the late write was not recorded")
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("rolled_back"), [])

    def test_an_unknown_author_is_left_untouched(self) -> None:
        final = self.production / "previous.md"
        final.write_text("the content of the previous generation\n", encoding="utf-8")
        dispatcher = self.dispatcher()
        card = self.card(acceptance=f"{final}::min_bytes=3")
        os.environ["FINAL_TARGET"] = str(final)
        os.environ["SLEEP_S"] = "5"
        self.addCleanup(os.environ.pop, "FINAL_TARGET", None)
        self.addCleanup(os.environ.pop, "SLEEP_S", None)

        outcome: dict = {}

        def run() -> None:
            outcome["receipt"] = dispatcher.dispatch(
                card, agent="rogue", workdir=str(self.home)
            )

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(1.0)
        self.takeover()
        thread.join(40)
        self.assertTrue(final.exists())
        # R9-FIX (§3.3) — the bytes on disk were written by an unknown
        # author; a rejected generation must not restore over them.
        self.assertEqual(
            final.read_text(encoding="utf-8"),
            "rogue bytes of an old generation\n",
        )


# ----------------------------------------------------------------------
# 3 — two different reports that write the same resource
# ----------------------------------------------------------------------
class ResourceExclusionTests(IsolationTestCase):
    def test_two_reports_of_the_same_resource_are_mutually_exclusive(self) -> None:
        dispatcher = self.dispatcher()
        shared = self.production / "shared.md"
        first = self.card(
            task_id=TASK,
            acceptance=f"{self.production / 'first.md'}::min_bytes=3",
            writable=[str(shared)],
        )
        second = self.card(
            task_id=TASK_B,
            acceptance=f"{self.production / 'second.md'}::min_bytes=3",
            writable=[str(shared)],
        )
        os.environ["SLEEP_S"] = "3"
        self.addCleanup(os.environ.pop, "SLEEP_S", None)

        outcome: dict = {}

        def run() -> None:
            outcome["first"] = dispatcher.dispatch(
                first, agent="writer", workdir=str(self.home)
            )

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.8)
        refused = dispatcher.dispatch(second, agent="writer", workdir=str(self.home))
        thread.join(40)

        self.assertFalse(refused["ok"], "the second report was not refused")
        self.assertTrue(refused.get("blocked"))
        self.assertIn("resource_busy", str(refused.get("reason")))
        # the first report published its own artefact
        self.assertTrue((self.production / "first.md").is_file())
        self.assertFalse((self.production / "second.md").exists())

    def test_the_write_set_covers_the_declared_paths(self) -> None:
        from foreman_plane.contract import parse_task_card

        shared = self.production / "shared.md"
        card = parse_task_card(
            self.card(
                acceptance=f"{self.production / 'report.md'}::min_bytes=3",
                writable=[str(shared)],
            )
        )
        self.assertEqual(card.writable_paths, [str(shared)])
        write_set = build_write_set(card, str(self.home))
        finals = {target.final for target in write_set.targets}
        self.assertIn(str(shared), finals)
        self.assertIn(str(self.production / "report.md"), finals)
        # the shared file is a lock key of its own
        self.assertTrue(write_set.keys())


# ----------------------------------------------------------------------
# 4 — after the loss of the lease no second execution body is started
# ----------------------------------------------------------------------
class _CountingRunner:
    """A runner that fails with a retryable exit code and loses the lease."""

    def __init__(self, exit_code: int = 1) -> None:
        self.calls = 0
        self.exit_code = exit_code

    def run(
        self,
        task_text,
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
        if lease_state is not None:
            # the plane lost the task while the body ran
            lease_state["lost"] = True
        return RunResult(exit_code=self.exit_code, stdout="", stderr="lease lost")


class NoRetryAfterLeaseLossTests(IsolationTestCase):
    def test_no_second_execution_body_after_the_loss_of_the_lease(self) -> None:
        runner = _CountingRunner(exit_code=1)
        dispatcher = self.dispatcher(runner=runner)
        final = self.production / "retry.md"
        card = self.card(acceptance=f"{final}::min_bytes=3")
        dispatcher.dispatch(card, agent="counter", workdir=str(self.home))
        self.assertEqual(
            runner.calls,
            1,
            "a second execution body was started after the lease was lost",
        )


# ----------------------------------------------------------------------
# the isolation area itself
# ----------------------------------------------------------------------
class IsolationAreaTests(IsolationTestCase):
    def test_the_card_points_at_the_staged_copy(self) -> None:
        from foreman_plane.contract import parse_task_card

        final = self.production / "staged.md"
        card = parse_task_card(self.card(acceptance=f"{final}::min_bytes=3"))
        write_set = build_write_set(card, str(self.home))
        attempt = self.home / "attempts" / "a01"
        isolation = Isolation(attempt)
        bound = isolation.bind(write_set)
        text = isolation.rewrite(self.card(acceptance=f"{final}::min_bytes=3"), bound)
        # the card of the body points at the staged copy, not at the target
        acceptance_line = [
            line for line in text.splitlines() if "验收" in line
        ][0]
        rewritten = acceptance_line.split("::")[0].strip().lstrip("【验收】").strip()
        self.assertNotEqual(rewritten, str(final))
        self.assertTrue(rewritten.startswith(str(attempt)))
        # the rewrite happens **once**: no path of paths
        self.assertEqual(rewritten.count(str(attempt)), 1)
        self.assertIn(str(attempt), text)
        staged = Path(bound.targets[0].staged)
        self.assertTrue(str(staged).startswith(str(attempt)))
        self.assertEqual(parse_acceptance_path(f"{final}::min_bytes=3"), str(final))

    def test_a_seeded_file_is_not_published_when_it_was_only_read(self) -> None:
        from foreman_plane.contract import parse_task_card

        final = self.production / "read.md"
        final.write_text("the current content\n", encoding="utf-8")
        card = parse_task_card(self.card(acceptance=f"{final}::min_bytes=3"))
        write_set = build_write_set(card, str(self.home))
        attempt = self.home / "attempts" / "a02"
        isolation = Isolation(attempt)
        bound = isolation.bind(write_set)
        seeded = isolation.seed(bound, skip={str(final)})
        published = isolation.publish(bound, seeded=seeded)
        self.assertEqual(published, [])
        self.assertEqual(final.read_text(encoding="utf-8"), "the current content\n")

    def test_a_written_file_is_published(self) -> None:
        from foreman_plane.contract import parse_task_card

        final = self.production / "written.md"
        card = parse_task_card(self.card(acceptance=f"{final}::min_bytes=3"))
        write_set = build_write_set(card, str(self.home))
        attempt = self.home / "attempts" / "a03"
        isolation = Isolation(attempt)
        bound = isolation.bind(write_set)
        seeded = isolation.seed(bound, skip={str(final)})
        staged = Path(bound.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("the artefact of the body\n", encoding="utf-8")
        published = isolation.publish(bound, seeded=seeded)
        self.assertEqual(len(published), 1)
        self.assertTrue(final.is_file())
        self.assertEqual(
            final.read_text(encoding="utf-8"), "the artefact of the body\n"
        )


if __name__ == "__main__":  # pragma: no cover - manual run
    unittest.main()
