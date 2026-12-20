"""R6-FIX · item 1 — the write barrier of the commit endpoint.

The acceptance classes of this file:

1. **the admission and the publish happen under one lock** — the commit
   endpoint checks the authority **and** writes while it holds the lock
   of the task, so a takeover cannot slip in between the two.
2. **a failed publish is not a pass** — if one of the files could not be
   written the receipt does not pass, and the error is kept.
3. **the second file fails the whole commit** — a partial publish is
   not a success.
4. **the final target is observed** — after the commit the bytes on the
   target are read back and compared with the bytes of the attempt.
5. **zero bytes of the old writer** — after the loss of the lease the
   old attempt publishes nothing and the rejected bytes are kept as
   evidence.
6. **an unknown author is not overwritten** — a file that changed in
   the meantime is kept.
7. **the locks belong to the dispatch** — a refused dispatch does not
   free the locks of another dispatch; a directory and a file inside it
   are the same production resource.

Only temporary directories are used — the production ledger, the idmap
and the production resources are never touched.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.guards import GuardError, GuardSettings, ResourceGuard  # noqa: E402
from foreman_plane.isolation import Isolation  # noqa: E402
from foreman_plane.ledger import Ledger, iso, utcnow  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-61"


class _Body:
    """A body that writes the files the card names (the staged copies).

    The card that the body sees already points at the isolation area,
    so the body writes there and nowhere else.
    """

    def __init__(self, content: str = "artefact of the body\n", exit_code: int = 0):
        self.content = content
        self.exit_code = exit_code
        self.calls = 0
        self.written: list[Path] = []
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
        for path in self._paths(task):
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self.content, encoding="utf-8")
            self.written.append(target)
        if self.on_run is not None:
            self.on_run(self)
        return RunResult(exit_code=self.exit_code, stdout="", stderr="")

    @staticmethod
    def _paths(task: str) -> list[str]:
        found: list[str] = []
        for line in (task or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("【验收】"):
                found.append(stripped[len("【验收】"):].strip().split("::")[0].strip())
            elif stripped.startswith("【可写路径】"):
                found.extend(stripped[len("【可写路径】"):].split())
        return [item for item in found if item]


class BarrierTestCase(unittest.TestCase):
    """A plane home in a temporary directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.production.mkdir(parents=True, exist_ok=True)
        self.config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        self.ledger = Ledger(self.config.ledger_path)
        agents = {
            "agents": {
                "writer": {"command": f'"{sys.executable}" -c "pass" {{task}}'},
            }
        }
        (self.home / "agents.json").write_text(json.dumps(agents), encoding="utf-8")

    # ------------------------------------------------------------------
    def dispatcher(self, body=None) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def card(
        self,
        acceptance: str | None = None,
        writable: list[str] | None = None,
        task_id: str = TASK,
    ) -> str:
        lines = [f"【id】{task_id}"]
        if acceptance is not None:
            lines.append(f"【验收】{acceptance}")
        if writable:
            lines.append("【可写路径】" + " ".join(writable))
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def lease_lock_path(self, task_id: str = TASK) -> Path:
        digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
        lock_dir = str(self.config.guards.lock_dir or "").strip()
        base = Path(lock_dir) if lock_dir else Path(str(self.config.home)) / "locks"
        return base / f"lease-{digest}.lock"


# ----------------------------------------------------------------------
# 1 — the admission and the publish happen under one lock
# ----------------------------------------------------------------------
class BarrierTests(BarrierTestCase):
    def test_the_publish_happens_while_the_task_lock_is_held(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "barrier.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        seen: dict = {}
        original = Isolation.publish

        def publish(isolation, write_set, seeded=None, **kwargs):
            # the lock of the task must be held **right now**
            seen["lock"] = self.lease_lock_path().exists()
            return original(isolation, write_set, seeded=seeded, **kwargs)

        Isolation.publish = publish
        self.addCleanup(setattr, Isolation, "publish", original)

        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        self.assertTrue(seen.get("lock"), "the publish ran outside the task lock")
        self.assertEqual(receipt.get("commit"), "published", receipt)
        self.assertTrue(receipt.get("ok"), receipt)
        self.assertEqual(final.read_text(encoding="utf-8"), body.content)

    def test_the_admission_is_bound_to_the_receipt_of_the_attempt(self) -> None:
        """A takeover between the check and the write must stop the write."""
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "bound.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        # the body takes the task over while it runs
        def takeover(_body) -> None:
            self.ledger.append(
                "attempt",
                TASK,
                attempt_id=f"{TASK}-a02",
                epoch=2,
                reason="dispatch",
                attempt_dir=str(self.home / "attempts" / f"{TASK}-a02"),
                lease_expires_at=iso(utcnow()),
                lease_s=900,
            )

        body.on_run = takeover
        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "rejected", receipt)
        self.assertFalse(final.exists(), "the old attempt published after the takeover")

    def test_a_lost_lease_publishes_nothing_and_keeps_the_evidence(self) -> None:
        body = _Body(content="bytes of the old generation\n")
        dispatcher = self.dispatcher(body)
        final = self.production / "evidence.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        def takeover(_body) -> None:
            # the old generation writes the final target behind the isolation
            final.write_text("bytes of the old generation\n", encoding="utf-8")
            self.ledger.append(
                "attempt",
                TASK,
                attempt_id=f"{TASK}-a02",
                epoch=2,
                reason="dispatch",
                attempt_dir=str(self.home / "attempts" / f"{TASK}-a02"),
                lease_expires_at=iso(utcnow()),
                lease_s=900,
            )

        body.on_run = takeover
        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "rejected", receipt)
        # R9-FIX (§3.3) — an unauthorised generation never restores a
        # final target: the unknown writer's bytes are left untouched.
        self.assertTrue(final.exists())
        self.assertEqual(
            final.read_text(encoding="utf-8"),
            "bytes of the old generation\n",
            "the rejected generation restored over an unknown author",
        )
        self.assertEqual(receipt.get("rolled_back"), [])
        rejected = receipt.get("rejected") or []
        self.assertTrue(rejected, "the rejected bytes were not kept as evidence")
        evidence = Path(rejected[0]["evidence"])
        self.assertTrue(evidence.is_file(), evidence)
        self.assertIn("old generation", evidence.read_text(encoding="utf-8"))

    def test_the_content_of_an_unknown_author_is_not_overwritten(self) -> None:
        """A file that changed in the meantime belongs to the new winner."""
        from foreman_plane.isolation import build_write_set

        final = self.production / "shared.md"
        final.write_text("the content of the winner\n", encoding="utf-8")
        card = self.card(acceptance=f"{final}::min_bytes=5")
        parsed = self._parse(card)
        write_set = build_write_set(parsed, str(self.home))
        isolation = Isolation(self.home / "attempts" / "x" / "_stage")
        write_set = isolation.bind(write_set)
        snapshot = isolation.snapshot(write_set)
        # the old generation writes the target …
        final.write_text("the content of the old generation\n", encoding="utf-8")
        changes = isolation.detect_changes(write_set, snapshot)
        # … and the new winner writes it again before the rollback
        final.write_text("the content of the winner\n", encoding="utf-8")
        restored = isolation.restore(write_set, snapshot, changes)

        self.assertIn(
            "skipped_unknown_author",
            [item.get("action") for item in restored],
            restored,
        )
        self.assertEqual(
            final.read_text(encoding="utf-8"),
            "the content of the winner\n",
            "the rollback destroyed the content of the new winner",
        )

    def _parse(self, card: str):
        from foreman_plane.contract import parse_task_card

        return parse_task_card(card)


# ----------------------------------------------------------------------
# 2 + 3 — a failed publish is not a pass
# ----------------------------------------------------------------------
class PublishFailureTests(BarrierTestCase):
    def test_a_failed_publish_is_not_a_pass(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        # the parent of the target is a **file** — the publish cannot work
        blocked = self.production / "blocked"
        blocked.write_text("i am a file, not a directory\n", encoding="utf-8")
        final = blocked / "report.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertFalse(receipt.get("ok"), "a failed write passed the receipt")
        self.assertEqual(receipt.get("verdict"), "fail", receipt)
        self.assertTrue(receipt.get("publish_errors"), receipt)
        self.assertTrue(
            any(
                record["event"] == "write_failed"
                for record in self.ledger.events(TASK)
            ),
            "the failed write was not recorded in the ledger",
        )

    def test_the_second_file_fails_the_whole_commit(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        good = self.production / "good.md"
        blocked = self.production / "blocked"
        blocked.write_text("i am a file, not a directory\n", encoding="utf-8")
        bad = blocked / "bad.md"
        card = self.card(acceptance=f"{good}::min_bytes=5", writable=[str(bad)])

        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertFalse(receipt.get("ok"), receipt)
        errors = receipt.get("publish_errors") or []
        self.assertTrue(errors, "the failure of the second file was not reported")
        # R7-FIX (M4): the batch is atomic — when the second target fails,
        # the first target is rolled back and nothing of the half batch is
        # visible in production.
        self.assertFalse(
            good.exists(),
            "a half batch was left visible after the second write failed",
        )

    def test_the_final_target_is_observed_after_the_commit(self) -> None:
        body = _Body()
        dispatcher = self.dispatcher(body)
        final = self.production / "observed.md"
        card = self.card(acceptance=f"{final}::min_bytes=5")

        captured: dict = {}
        original = Isolation.publish

        def publish(isolation, write_set, seeded=None, **kwargs):
            captured["write_set"] = write_set
            return original(isolation, write_set, seeded=seeded, **kwargs)

        Isolation.publish = publish
        self.addCleanup(setattr, Isolation, "publish", original)

        receipt = dispatcher.dispatch(card, agent="writer", workdir=str(self.home))

        observed = receipt.get("observed") or []
        self.assertTrue(observed, "the final target was not observed")
        entry = observed[0]
        self.assertFalse(entry.get("mismatch"), entry)
        self.assertEqual(entry.get("sha256"), entry.get("expected_sha256"), entry)

        # somebody else writes the target afterwards → the observation sees it
        final.write_text("somebody else\n", encoding="utf-8")
        again = dispatcher._observe_targets(captured["write_set"])
        self.assertTrue(
            any(item.get("mismatch") for item in again),
            "the observation did not see the change of the target",
        )

    def _parse(self, card: str):
        from foreman_plane.contract import parse_task_card

        return parse_task_card(card)


# ----------------------------------------------------------------------
# 7 — the locks belong to the dispatch
# ----------------------------------------------------------------------
class ResourceLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.settings = GuardSettings(lock_dir=str(self.home / "locks"))

    def test_a_refused_dispatch_does_not_free_the_locks_of_another_one(self) -> None:
        guard = ResourceGuard(self.settings)
        first = guard.acquire("/srv/app/report.json", owner="dispatch-1")
        self.assertIsNotNone(first)
        # the directory that holds the file is the same production resource
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app", owner="dispatch-2")
        # the refused dispatch must not have freed the lock of the first one
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app/report.json", owner="dispatch-3")

    def test_release_paths_gives_back_only_its_own_locks(self) -> None:
        guard = ResourceGuard(self.settings)
        first = guard.acquire("/srv/app/a.json", owner="dispatch-1")
        second = guard.acquire("/srv/app/b.json", owner="dispatch-2")
        released = guard.release_paths([first, second], owner="dispatch-1")
        self.assertEqual([str(item) for item in released], [str(first)])
        # the lock of the second dispatch is still there
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app/b.json", owner="dispatch-3")

    def test_a_directory_and_a_file_inside_it_are_the_same_resource(self) -> None:
        guard = ResourceGuard(self.settings)
        guard.acquire("/srv/app", owner="dispatch-1")
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app/report.json", owner="dispatch-2")
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app", owner="dispatch-3")

    def test_a_file_and_a_directory_above_it_are_the_same_resource(self) -> None:
        guard = ResourceGuard(self.settings)
        guard.acquire("/srv/app/report.json", owner="dispatch-1")
        with self.assertRaises(GuardError):
            guard.acquire("/srv/app", owner="dispatch-2")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
