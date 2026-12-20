"""The dispatch guards — R3-FIX · P0-1 / P0-2.

The guards are the place where a bad dispatch is stopped **before**
anything is executed:

* :class:`~foreman_plane.guards.TaskIdGuard` — the reserved numbers are
  exclusive and the final number is registered exactly once;
* :class:`~foreman_plane.guards.ReleaseGuard` — the executor runs
  against a pinned, verified release;
* :class:`~foreman_plane.guards.ResourceGuard` — two instances never
  write the same production file at the same time;
* :class:`~foreman_plane.guards.AttemptClaim` — one attempt per task id.

A guard never falls back to the live files: it **refuses** (and the
plane writes a ``blocked`` event instead of a dispatch event).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.guards import (  # noqa: E402
    AttemptClaim,
    GuardError,
    GuardSettings,
    ReleaseGuard,
    ResourceGuard,
    TaskIdGuard,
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
    for child in sorted(path.rglob("*"), reverse=True):
        try:
            os.chmod(child, 0o755)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


class GuardTests(unittest.TestCase):
    """Every guard refuses instead of degrading."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="guards-"))
        self.idmap = self.tmp / "idmap.json"
        self.idmap.write_text(json.dumps(IDMAP), encoding="utf-8")
        self.wrapper = self.tmp / "run_cli_agent.sh"
        self.wrapper.write_text("#!/bin/bash\necho ok\n", encoding="utf-8")
        os.chmod(self.wrapper, 0o755)
        self.package = self.tmp / "pkg"
        self.package.mkdir()
        (self.package / "mod.py").write_text("X = 1\n", encoding="utf-8")
        self.settings = GuardSettings.from_settings(
            {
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
            },
            home=str(self.tmp),
        )

    def tearDown(self) -> None:
        _force_rmtree(self.tmp)

    # -- task numbers ---------------------------------------------------
    def test_a_foreign_agent_cannot_use_a_reserved_number(self) -> None:
        guard = TaskIdGuard(self.settings)
        with self.assertRaises(GuardError) as caught:
            guard.admit("T-20261220-9641", "dshagent")
        self.assertIn("task_id_not_owned:kbscan", str(caught.exception))

    def test_the_owner_is_admitted_and_the_number_is_registered(self) -> None:
        guard = TaskIdGuard(self.settings)
        outcome = guard.admit("T-20261220-9641", "kbscan")
        self.assertTrue(outcome.registered)
        self.assertEqual(outcome.final_number, "T-20261220-9641")
        self.assertEqual(outcome.owner, "kbscan")

    def test_a_broken_table_stops_the_dispatch(self) -> None:
        self.idmap.write_text("{not json", encoding="utf-8")
        guard = TaskIdGuard(self.settings)
        with self.assertRaises(GuardError) as caught:
            guard.admit("T-20261220-9641", "kbscan")
        self.assertIn("idmap_unusable", str(caught.exception))

    # -- the release ----------------------------------------------------
    def test_the_release_is_prepared_and_pinned(self) -> None:
        guard = ReleaseGuard(self.settings)
        outcome = guard.prepare()
        self.assertTrue(outcome.release.release_id)
        self.assertIn(str(self.wrapper), outcome.token_map)
        self.assertIsNone(outcome.drift)

    def test_a_missing_source_refuses_the_dispatch(self) -> None:
        settings = GuardSettings.from_settings(
            {
                "exec_release": {
                    "root": str(self.tmp / "releases"),
                    "sources": {"ghost": str(self.tmp / "ghost.sh")},
                }
            },
            home=str(self.tmp),
        )
        guard = ReleaseGuard(settings)
        with self.assertRaises(GuardError) as caught:
            guard.prepare()
        self.assertIn("release", str(caught.exception))

    # -- the production resource ----------------------------------------
    def test_two_instances_cannot_write_the_same_resource(self) -> None:
        first = ResourceGuard(self.settings)
        second = ResourceGuard(self.settings)
        resource = "/root/foreman-tasks/home/artifacts/report.md"
        first.acquire(resource)
        try:
            with self.assertRaises(GuardError) as caught:
                second.acquire(resource)
            self.assertIn("resource_busy", str(caught.exception))
        finally:
            first.release()

    def test_the_lock_is_released_again(self) -> None:
        guard = ResourceGuard(self.settings)
        resource = "/root/foreman-tasks/home/artifacts/report.md"
        guard.acquire(resource)
        guard.release()
        other = ResourceGuard(self.settings)
        self.assertIsNotNone(other.acquire(resource))
        other.release()

    # -- the attempt -----------------------------------------------------
    def test_one_attempt_per_task_id(self) -> None:
        attempt_dir = self.tmp / "attempts" / "T-20261220-9641"
        first = AttemptClaim(attempt_dir)
        first.acquire("T-20261220-9641", "kbscan")
        second = AttemptClaim(attempt_dir)
        with self.assertRaises(GuardError) as caught:
            second.acquire("T-20261220-9641", "kbscan")
        self.assertIn("attempt_already_claimed", str(caught.exception))
        first.release()
        # after the release the next instance may take the attempt
        second.acquire("T-20261220-9641", "kbscan")
        second.release()


if __name__ == "__main__":
    unittest.main()
