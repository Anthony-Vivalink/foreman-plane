"""R9-FIX — delivery integrity (§3.1/§3.2/§3.3).

Only temporary directories are used.  The production ledger, production
resources and the real ``FOREMAN_HOME`` are never touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.guards import (  # noqa: E402
    _create_lock_file,
    _unlink_if_same,
)
from foreman_plane.isolation import Isolation, build_write_set  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import (  # noqa: E402
    Dispatcher,
    RunResult,
    _LEASE_LOSS_FALLBACK,
)

TASK = "T-20261221-91"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Body:
    """A body that writes the files the card names (the staged copies)."""

    def __init__(self, content: str = "artefact of the body\n", exit_code: int = 0):
        self.content = content
        self.exit_code = exit_code
        self.on_run = None

    def run(self, task, **kwargs) -> RunResult:
        for line in (task or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("【验收】"):
                target = Path(stripped[len("【验收】"):].strip().split("::")[0].strip())
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.suffix:
                    target.write_text(self.content, encoding="utf-8")
            elif stripped.startswith("【可写路径】"):
                for item in stripped[len("【可写路径】"):].split():
                    path = Path(item)
                    if path.suffix:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(self.content, encoding="utf-8")
        if self.on_run is not None:
            self.on_run(self)
        return RunResult(exit_code=self.exit_code, stdout="", stderr="")


class _Case(unittest.TestCase):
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
        (self.home / "agents.json").write_text(
            json.dumps(
                {"agents": {"writer": {"command": f'"{sys.executable}" -c "pass" {{task}}'}}}
            ),
            encoding="utf-8",
        )

    def dispatcher(self, body=None) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def card(self, acceptance: str, writable: list[str] | None = None) -> str:
        lines = [f"【id】{TASK}", f"【验收】{acceptance}"]
        if writable:
            lines.append("【可写路径】" + " ".join(writable))
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def events(self, kind: str) -> list[dict]:
        return [r for r in self.ledger.events(TASK) if r.get("event") == kind]


# ----------------------------------------------------------------------
# §3.1 — scope / canonicalisation / immutable expected manifest
# ----------------------------------------------------------------------
class ScopeTests(_Case):
    def test_canonical_paths_are_deduplicated_and_keep_declared(self) -> None:
        final = self.production / "out.md"
        pkg = self.production / "pkg"
        pkg.mkdir()
        alias = self.production / "alias"
        alias.symlink_to(pkg, target_is_directory=True)
        card = parse_task_card(
            self.card(
                f"{final}::min_bytes=1",
                writable=[str(final), str(final.parent / "." / "out.md"), str(pkg), str(alias), str(pkg / "sub" / "..")],
            )
        )
        write_set = build_write_set(card, self.home)
        finals = [t.final for t in write_set.targets]
        self.assertEqual(len(finals), 2, finals)
        self.assertEqual(set(finals), {str(pkg), str(final)})
        self.assertTrue(all(t.declared for t in write_set.targets))

    def test_directory_seed_never_copies_a_nested_explicit_target(self) -> None:
        pkg = self.production / "pkg"
        pkg.mkdir()
        final = pkg / "report.md"
        final.write_text("STALE FROM AN OLD RUN\n", encoding="utf-8")
        (pkg / "keep.txt").write_text("keep\n", encoding="utf-8")
        card = parse_task_card(
            self.card(f"{final}::min_bytes=1", writable=[str(pkg)])
        )
        bad = build_write_set(card, self.home)
        isolation = Isolation(self.home / "attempts" / "a")
        write_set = isolation.bind(bad)
        isolation.seed(write_set, skip={str(final)})
        dir_target = next(t for t in write_set.targets if t.scope)
        staged = Path(dir_target.staged)
        self.assertTrue((staged / "keep.txt").is_file())
        self.assertFalse((staged / "report.md").exists(), "stale acceptance was seeded through its parent")

    def test_publish_manifest_is_the_frozen_expected_bytes(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        card = parse_task_card(self.card(f"{final}::min_bytes=1"))
        isolation = Isolation(self.home / "attempts" / "b")
        write_set = isolation.bind(build_write_set(card, self.home))
        staged = Path(write_set.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        frozen = isolation.freeze(write_set)
        published = isolation.publish(write_set, frozen=frozen)
        self.assertTrue(published, isolation.publish_errors)
        self.assertEqual(final.read_text(encoding="utf-8"), "NEW\n")
        self.assertEqual(
            isolation.published_manifest[str(final)]["sha256"],
            _sha(b"NEW\n"),
        )


# ----------------------------------------------------------------------
# §3.2 — recovery journal, durable sidecar, lock-busy evidence
# ----------------------------------------------------------------------
class JournalTests(_Case):
    def _isolation(self) -> Isolation:
        return Isolation(self.home / "attempts" / "j")

    def _write(self, iso: Isolation, ops: list[dict], meta: dict | None = None) -> Path:
        """R11-FIX — a journal of this endpoint is the immutable v2 format.

        R10-FIX (§3.2-1) made the journal an immutable batch
        (``version``/``phase``/``manifest``); R11-FIX (§3.4) refuses to
        recover a journal of an unknown shape (C).  The helper therefore
        writes the format this endpoint writes.
        """
        path = iso.control_root / "publish-journal.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "phase": "prepared",
                    "meta": meta if meta is not None else {"task_id": TASK},
                    "ops": [{**op, "switched": True} for op in ops],
                    "temps": [],
                    "manifest": {},
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_foreign_task_journal_is_left_untouched_and_publish_fails_closed(self) -> None:
        iso = self._isolation()
        final = self.production / "foreign.md"
        final.write_text("FOREIGN NEW\n", encoding="utf-8")
        journal = self._write(
            iso,
            [
                {
                    "dst": str(final),
                    "switched": True,
                    "new_sha256": _sha(b"FOREIGN NEW\n"),
                    "existed": False,
                }
            ],
            meta={"task_id": "T-OTHER"},
        )
        before = journal.read_bytes()
        write_set = Isolation(self.home / "attempts" / "x").bind(
            build_write_set(parse_task_card(self.card(f"{final}::min_bytes=1")), self.home)
        )
        published = iso.publish(write_set, journal_path=journal, journal_meta={"task_id": TASK})
        self.assertEqual(published, [])
        self.assertTrue(any(e.get("error") == "journal_foreign_task" for e in iso.publish_errors))
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(final.read_text(encoding="utf-8"), "FOREIGN NEW\n")

    def test_recovery_does_not_remove_bytes_from_an_unknown_author(self) -> None:
        iso = self._isolation()
        final = self.production / "unknown.md"
        final.write_text("UNKNOWN AUTHOR\n", encoding="utf-8")
        journal = self._write(
            iso,
            [
                {
                    "dst": str(final),
                    "switched": True,
                    "new_sha256": _sha(b"OUR BYTES\n"),
                    "existed": False,
                }
            ],
        )
        recovered = iso._recover_journal(journal, write_set=None, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("skipped_unknown_author", actions)
        self.assertEqual(final.read_text(encoding="utf-8"), "UNKNOWN AUTHOR\n")
        self.assertTrue(journal.exists())
        self.assertTrue(any(e.get("error") == "journal_unknown_author" for e in iso.publish_errors))

    def test_recovery_removes_existed_false_only_when_version_matches(self) -> None:
        iso = self._isolation()
        final = self.production / "ours.md"
        final.write_text("OUR BYTES\n", encoding="utf-8")
        journal = self._write(
            iso,
            [
                {
                    "dst": str(final),
                    "switched": True,
                    "new_sha256": _sha(b"OUR BYTES\n"),
                    "existed": False,
                }
            ],
        )
        recovered = iso._recover_journal(journal, write_set=None, meta={"task_id": TASK})
        self.assertIn("removed", [item.get("action") for item in recovered])
        self.assertFalse(final.exists())
        self.assertFalse(journal.exists())

    def test_recovery_restores_previous_bytes_when_version_matches(self) -> None:
        iso = self._isolation()
        final = self.production / "restore.md"
        final.write_text("OUR NEW\n", encoding="utf-8")
        backup = iso.control_root / "backup.bin"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(b"OLD\n")
        journal = self._write(
            iso,
            [
                {
                    "dst": str(final),
                    "switched": True,
                    "new_sha256": _sha(b"OUR NEW\n"),
                    "backup": str(backup),
                    "existed": True,
                }
            ],
        )
        recovered = iso._recover_journal(journal, write_set=None, meta={"task_id": TASK})
        self.assertIn("restored", [item.get("action") for item in recovered])
        self.assertEqual(final.read_text(encoding="utf-8"), "OLD\n")
        self.assertFalse(journal.exists())


class CommitFailureTests(_Case):
    def test_busy_task_lock_is_recorded_as_commit_deferred(self) -> None:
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
            final.write_text("UNKNOWN\n", encoding="utf-8")

        body.on_run = busy
        receipt = dispatcher.dispatch(self.card(f"{final}::min_bytes=1"), agent="writer", workdir=str(self.home))
        self.assertEqual(receipt.get("commit_reason"), "task_lock_busy", receipt)
        self.assertEqual(final.read_text(encoding="utf-8"), "UNKNOWN\n")
        self.assertEqual(self.events("done"), [])
        deferred = self.events("commit_deferred")
        self.assertTrue(deferred, "lock-busy commit left no ledger evidence")
        self.assertEqual(deferred[-1].get("reason"), "task_lock_busy")

    def test_sidecar_failure_rolls_back_and_never_writes_done(self) -> None:
        body = _Body(content="accepted\n")
        dispatcher = self.dispatcher(body)
        final = self.production / "sidecar.md"
        final.write_text("OLD\n", encoding="utf-8")
        with mock.patch.object(
            Dispatcher,
            "_record_published_version",
            return_value=(False, "io_denied"),
        ):
            receipt = dispatcher.dispatch(
                self.card(f"{final}::min_bytes=1"), agent="writer", workdir=str(self.home)
            )
        self.assertEqual(receipt.get("commit"), "failed", receipt)
        self.assertEqual(receipt.get("commit_reason"), "sidecar_failed", receipt)
        self.assertNotIn("commit_id", receipt)
        self.assertEqual(final.read_text(encoding="utf-8"), "OLD\n")
        done = self.events("done")
        self.assertTrue(done)
        self.assertTrue(all(item.get("verdict") != "pass" for item in done), done)
        self.assertTrue(self.events("write_failed"))


# ----------------------------------------------------------------------
# §3.3 — non-zero exit, stale lock races, durable lease loss, no restore
# ----------------------------------------------------------------------
class ExitCodeTests(_Case):
    def test_nonzero_exit_does_not_pass_through_a_text_contains_check(self) -> None:
        body = _Body(content="exit code text\n", exit_code=7)
        dispatcher = self.dispatcher(body)
        final = self.production / "nonzero.md"
        receipt = dispatcher.dispatch(
            self.card(f"{final}::contains=exit code"), agent="writer", workdir=str(self.home)
        )
        self.assertFalse(receipt.get("ok"), receipt)
        self.assertNotEqual(receipt.get("commit"), "published", receipt)
        self.assertFalse(final.exists())
        done = self.events("done")
        self.assertTrue(done)
        self.assertTrue(all(item.get("verdict") == "fail" for item in done), done)
        self.assertTrue(all(item.get("commit") == "failed" for item in done), done)


class LockRaceTests(_Case):
    def test_unlink_if_same_leaves_a_successor_lock_in_place(self) -> None:
        path = self.home / "lease.lock"
        path.write_bytes(b"A")
        raw = path.read_bytes()
        path.write_bytes(b"B")
        _unlink_if_same(path, raw)
        self.assertEqual(path.read_bytes(), b"B")

    def test_unlink_if_same_restores_a_lock_that_replaced_the_stale_one_before_rename(self) -> None:
        path = self.home / "lease.lock"
        path.write_bytes(b"A")
        raw = path.read_bytes()
        original = os.rename

        def racing(src, dst):
            if Path(src) == path:
                path.write_bytes(b"C")
            return original(src, dst)

        with mock.patch("foreman_plane.guards.os.rename", side_effect=racing):
            _unlink_if_same(path, raw)
        self.assertEqual(path.read_bytes(), b"C")
        self.assertFalse(any(self.home.glob("*.stale-*")))

    def test_lock_file_appears_complete_or_not_at_all(self) -> None:
        path = self.home / "resource.lock"
        self.assertTrue(_create_lock_file(path, b"complete-payload"))
        self.assertEqual(path.read_bytes(), b"complete-payload")
        self.assertFalse(_create_lock_file(path, b"other-payload"))
        self.assertEqual(path.read_bytes(), b"complete-payload")

        other = self.home / "failed.lock"
        with mock.patch("foreman_plane.guards.os.link", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                _create_lock_file(other, b"payload")
        self.assertFalse(other.exists())
        self.assertFalse(any(self.home.glob("*.tmp")))


class LeaseDurabilityTests(_Case):
    def test_failed_atomic_marker_falls_back_to_a_durable_marker_visible_to_new_dispatch(self) -> None:
        dispatcher = self.dispatcher()
        with mock.patch("foreman_plane.runner.os.replace", side_effect=OSError("no rename")):
            self.assertTrue(dispatcher._mark_lease_lost(TASK, 3, "epoch_moved"))
        key = (str(self.config.home), TASK, 3)
        _LEASE_LOSS_FALLBACK.discard(key)
        marker = dispatcher._lease_loss_path(TASK, 3).with_name(
            dispatcher._lease_loss_path(TASK, 3).name + ".fallback"
        )
        self.assertTrue(marker.is_file())
        fresh = self.dispatcher()
        self.assertTrue(fresh._lease_is_lost(TASK, 3))

    def test_unwritable_marker_is_reported_and_still_lost_in_process(self) -> None:
        dispatcher = self.dispatcher()
        with mock.patch("foreman_plane.runner.open", side_effect=OSError("read-only")):
            self.assertFalse(dispatcher._mark_lease_lost(TASK, 4, "lease_lost"))
        self.assertTrue(dispatcher._lease_is_lost(TASK, 4))


if __name__ == "__main__":
    unittest.main()
