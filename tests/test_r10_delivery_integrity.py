"""R10-FIX — delivery integrity (A–G).

Only temporary directories are used; the production ledger, the production
resources and the real ``FOREMAN_HOME`` are never touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.isolation import Isolation, build_write_set  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9720"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Body:
    """A body that writes the file the card names."""

    def __init__(self, content: str = "GOOD\n", exit_code: int = 0):
        self.content = content
        self.exit_code = exit_code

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

    def isolation(self, name: str = "a") -> Isolation:
        return Isolation(self.home / "attempts" / name)

    def write_set(self, card_text: str, iso: Isolation | None = None):
        iso = iso or self.isolation()
        card = parse_task_card(card_text)
        return iso, iso.bind(build_write_set(card, self.home))


# ======================================================================
# A — an unmodified / nested main deliverable must not be rejected
# ======================================================================
class UnmodifiedDeliverableTests(_Case):
    def _pkg_case(self):
        pkg = self.production / "pkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "keep.txt").write_text("KEEP\n", encoding="utf-8")
        final = pkg / "report.md"
        card = parse_task_card(
            self.card(f"{final}::contains=GOOD", writable=[str(pkg)])
        )
        iso = self.isolation()
        ws = iso.bind(build_write_set(card, self.home))
        iso.seed(ws, skip={str(final)})
        scope = next(t for t in ws.targets if t.scope)
        staged = Path(scope.staged)
        staged.mkdir(parents=True, exist_ok=True)
        (staged / "report.md").write_text("GOOD\n", encoding="utf-8")
        return iso, ws, final, pkg

    def test_verify_frozen_does_not_reject_a_nested_main_deliverable(self) -> None:
        iso, ws, final, _pkg = self._pkg_case()
        frozen = iso.freeze(ws)
        self.assertEqual(iso.freeze_errors, [], iso.freeze_errors)
        errors = iso.verify_frozen(ws, frozen)
        self.assertEqual(
            [e for e in errors if e.get("error") == "accepted_bytes_changed"],
            [],
            errors,
        )

    def test_freeze_verify_and_publish_share_one_exclusion_set(self) -> None:
        iso, ws, final, pkg = self._pkg_case()
        frozen = iso.freeze(ws)
        dir_entry = next(
            entry for key, entry in frozen.items() if entry.get("kind") == "dir"
        )
        self.assertNotIn(
            "report.md", dir_entry["files"], "the nested target must be excluded"
        )
        published = iso.publish(ws, frozen=frozen)
        self.assertTrue(published, iso.publish_errors)
        finals = sorted(item["final"] for item in published)
        self.assertEqual(
            finals,
            sorted([str(pkg), str(pkg / "report.md")]),
            "every target is published exactly once",
        )
        self.assertEqual(
            len(finals), len(set(finals)), "no target may be published twice"
        )
        self.assertEqual((pkg / "keep.txt").read_text(encoding="utf-8"), "KEEP\n")


# ======================================================================
# B — one immutable batch journal, no half-batch visible
# ======================================================================
class ImmutableJournalTests(_Case):
    def _journal(self, ops, temps=None, phase="prepared", meta=None) -> Path:
        path = self.home / "commits" / "task.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "meta": meta if meta is not None else {"task_id": TASK},
                    "phase": phase,
                    "ops": ops,
                    "temps": list(temps or []),
                    "manifest": {},
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_publish_writes_one_immutable_journal(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        iso, ws = self.write_set(
            self.card(f"{final}::min_bytes=1"), self.isolation()
        )
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        frozen = iso.freeze(ws)
        jpath = self.home / "commits" / "task.json"
        published = iso.publish(
            ws,
            frozen=frozen,
            journal_path=jpath,
            journal_meta={"task_id": TASK},
            keep_journal=True,
        )
        self.assertTrue(published, iso.publish_errors)
        payload = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["phase"], "prepared")
        self.assertTrue(payload["ops"], "the journal must carry the batch")
        for op in payload["ops"]:
            self.assertIs(
                op["switched"],
                False,
                "the batch is switched as a whole — no per-op switch flags",
            )
            self.assertIn("new_sha256", op)
            self.assertIn("old_sha256", op)
        self.assertIn("manifest", payload)

    def test_half_switched_batch_is_rolled_back_as_a_whole(self) -> None:
        a = self.production / "a.txt"
        b = self.production / "b.txt"
        a.write_text("NEW-A\n", encoding="utf-8")
        b.write_text("OLD-B\n", encoding="utf-8")
        iso = self.isolation()
        backup = iso.control_root / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        back_a = backup / "a.txt"
        back_b = backup / "b.txt"
        back_a.write_text("OLD-A\n", encoding="utf-8")
        back_b.write_text("OLD-B\n", encoding="utf-8")
        ops = [
            {
                "dst": str(a),
                "existed": True,
                "is_dir": False,
                "backup": str(back_a),
                "old_sha256": _sha(b"OLD-A\n"),
                "new_sha256": _sha(b"NEW-A\n"),
                "switched": False,
            },
            {
                "dst": str(b),
                "existed": True,
                "is_dir": False,
                "backup": str(back_b),
                "old_sha256": _sha(b"OLD-B\n"),
                "new_sha256": _sha(b"NEW-B\n"),
                "switched": False,
            },
        ]
        jpath = self._journal(ops)
        iso2, ws = self.write_set(
            self.card(f"{a}::min_bytes=1", writable=[str(a), str(b)]), iso
        )
        recovered = iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("restored", actions, recovered)
        self.assertEqual(a.read_text(encoding="utf-8"), "OLD-A\n")
        self.assertEqual(b.read_text(encoding="utf-8"), "OLD-B\n")
        self.assertFalse(jpath.exists(), "a resolved batch is consumed")


# ======================================================================
# C — legacy / unknown / out-of-scope journals are quarantined
# ======================================================================
class QuarantineTests(_Case):
    def _legacy_journal(self, a: Path) -> Path:
        path = self.home / "commits" / "legacy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "meta": {"task_id": TASK},
                    "phase": "switching",
                    "ops": [
                        {
                            "dst": str(a),
                            "existed": True,
                            "is_dir": False,
                            "backup": str(a),
                        }
                    ],
                    "temps": [],
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_legacy_journal_is_quarantined_and_touches_nothing(self) -> None:
        a = self.production / "a.txt"
        a.write_text("NEW-A\n", encoding="utf-8")
        iso = self.isolation()
        jpath = self._legacy_journal(a)
        iso2, ws = self.write_set(self.card(f"{a}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("quarantined_legacy", actions, recovered)
        self.assertEqual(a.read_text(encoding="utf-8"), "NEW-A\n")
        archived = list((iso2.control_root / "journal-quarantine").glob("*"))
        self.assertTrue(archived, "the quarantine must keep the journal as evidence")
        self.assertTrue(
            any("quarant" in str(e.get("error", "")) for e in iso2.publish_errors),
            iso2.publish_errors,
        )

    def test_journal_without_ownership_is_quarantined(self) -> None:
        a = self.production / "a.txt"
        a.write_text("NEW-A\n", encoding="utf-8")
        iso = self.isolation()
        path = self.home / "commits" / "no-owner.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "meta": {},
                    "phase": "prepared",
                    "ops": [
                        {
                            "dst": str(a),
                            "existed": True,
                            "is_dir": False,
                            "backup": None,
                            "old_sha256": _sha(b"OLD\n"),
                            "new_sha256": _sha(b"NEW-A\n"),
                            "switched": False,
                        }
                    ],
                    "temps": [],
                    "manifest": {},
                }
            ),
            encoding="utf-8",
        )
        iso2, ws = self.write_set(self.card(f"{a}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(path, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("quarantined_unknown_ownership", actions, recovered)
        self.assertEqual(a.read_text(encoding="utf-8"), "NEW-A\n")

    def test_out_of_scope_journal_is_quarantined(self) -> None:
        inside = self.production / "inside.txt"
        inside.write_text("INSIDE\n", encoding="utf-8")
        outside = self.production / "outside.txt"
        outside.write_text("OUTSIDE\n", encoding="utf-8")
        iso = self.isolation()
        path = self.home / "commits" / "outside.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "meta": {"task_id": TASK},
                    "phase": "prepared",
                    "ops": [
                        {
                            "dst": str(outside),
                            "existed": True,
                            "is_dir": False,
                            "backup": None,
                            "old_sha256": _sha(b"OLD\n"),
                            "new_sha256": _sha(b"OUTSIDE\n"),
                            "switched": False,
                        }
                    ],
                    "temps": [],
                    "manifest": {},
                }
            ),
            encoding="utf-8",
        )
        iso2, ws = self.write_set(self.card(f"{inside}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(path, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("quarantined_outside_scope", actions, recovered)
        self.assertEqual(outside.read_text(encoding="utf-8"), "OUTSIDE\n")


# ======================================================================
# D — conditional compensation, no false authority
# ======================================================================
class ConditionalCompensationTests(_Case):
    def test_rollback_never_clobbers_a_newer_version(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        iso, ws = self.write_set(self.card(f"{final}::min_bytes=1"))
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        frozen = iso.freeze(ws)
        self.assertTrue(iso.publish(ws, frozen=frozen), iso.publish_errors)
        # somebody else wins with a newer version
        final.write_text("OTHER\n", encoding="utf-8")
        actions = iso.rollback_publication()
        self.assertTrue(
            any(a.get("action") == "skipped_unknown_author" for a in actions),
            actions,
        )
        self.assertEqual(final.read_text(encoding="utf-8"), "OTHER\n")

    def test_revoke_published_version_only_removes_its_own_sidecar(self) -> None:
        dispatcher = self.dispatcher()
        path = dispatcher._authority_path(TASK)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"commit_id": "other"}), encoding="utf-8")
        dispatcher._revoke_published_version(TASK, "mine")
        self.assertTrue(path.exists(), "a foreign sidecar must survive")
        path.write_text(json.dumps({"commit_id": "mine"}), encoding="utf-8")
        dispatcher._revoke_published_version(TASK, "mine")
        self.assertFalse(path.exists(), "our own sidecar must be revoked")


# ======================================================================
# E — a lost terminal receipt is closed by a replayable record
# ======================================================================
class TerminalClosureTests(_Case):
    def test_finalize_failure_leaves_a_replayable_closure(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        dispatcher = self.dispatcher(_Body("GOOD\n"))
        real_append = dispatcher.ledger.append

        def flaky_append(event, task_id, *args, **kwargs):
            if event == "done":
                raise OSError("ledger is temporarily unavailable")
            return real_append(event, task_id, *args, **kwargs)

        with mock.patch.object(dispatcher.ledger, "append", side_effect=flaky_append):
            receipt = dispatcher.dispatch(
                self.card(f"{final}::contains=GOOD"),
                agent="writer",
                workdir=str(self.home),
            )
        self.assertEqual(receipt.get("commit"), "published", receipt)
        self.assertTrue(receipt.get("terminal_deferred"), receipt)
        pending = dispatcher._pending_closure_path(TASK)
        self.assertTrue(pending.exists(), "a replayable closure record is required")
        record = json.loads(pending.read_text(encoding="utf-8"))
        self.assertEqual(record["task_id"], TASK)
        self.assertTrue(record["commit_id"])
        self.assertEqual(self.events("done"), [], "no done may be appended")
        # the replay closes the task
        dispatcher._replay_pending_closures(TASK, actor="tester")
        done = self.events("done")
        self.assertEqual(len(done), 1, done)
        self.assertEqual(done[0].get("commit"), "published")
        self.assertEqual(done[0].get("commit_id"), record["commit_id"])
        self.assertFalse(pending.exists(), "the replay consumes the record")

    def test_committed_journal_alone_is_not_a_verdict(self) -> None:
        final = self.production / "out.md"
        final.write_text("NEW\n", encoding="utf-8")
        dispatcher = self.dispatcher()
        iso = self.isolation("j")
        manifest = {
            str(final): {"kind": "file", "exists": True, "sha256": _sha(b"NEW\n")}
        }
        path = self.home / "commits" / "committed.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "meta": {"task_id": TASK, "attempt_id": "a1", "epoch": 1},
                    "phase": "committed",
                    "ops": [
                        {
                            "dst": str(final),
                            "existed": True,
                            "is_dir": False,
                            "backup": None,
                            "old_sha256": None,
                            "new_sha256": _sha(b"NEW\n"),
                            "switched": False,
                        }
                    ],
                    "temps": [],
                    "manifest": manifest,
                }
            ),
            encoding="utf-8",
        )
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(path, write_set=ws, meta={"task_id": TASK})
        entry = next(
            (r for r in recovered if r.get("action") == "committed_recovered"), None
        )
        self.assertIsNotNone(entry, recovered)
        self.assertFalse(dispatcher._close_recovered_journal(entry, actor="tester"))
        self.assertTrue(path.exists())
        self.assertEqual(self.events("done"), [])
        self.assertEqual(self.events("accepted_version"), [])
        self.assertFalse(dispatcher._authority_path(TASK).exists())


# ======================================================================
# F — one lock protocol, revocation persistence blocks the commit
# ======================================================================
class LockProtocolTests(_Case):
    def test_task_lock_file_is_complete_or_absent(self) -> None:
        dispatcher = self.dispatcher()
        with dispatcher._lease_lock(TASK):
            path = dispatcher._lease_lock_path(TASK)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["task_id"], TASK)
            self.assertTrue(payload["token"])
        self.assertFalse(path.exists(), "the lock must be released")

    def test_task_lock_release_never_removes_a_successor(self) -> None:
        dispatcher = self.dispatcher()
        with dispatcher._lease_lock(TASK):
            path = dispatcher._lease_lock_path(TASK)
            successor = json.dumps(
                {"task_id": TASK, "pid": os.getpid(), "token": "successor"}
            ).encode("utf-8")
            path.write_bytes(successor)
        self.assertTrue(
            path.exists(), "the lock of a successor must not be removed by us"
        )

    def test_failed_revocation_persistence_blocks_the_commit(self) -> None:
        dispatcher = self.dispatcher()
        with mock.patch.object(
            dispatcher, "_mark_lease_lost", return_value=False
        ), mock.patch.object(
            dispatcher, "_lease_authority", return_value=(False, "lease_expired", {})
        ):
            granted, reason = dispatcher._commit_admission_locked(
                TASK, "a1", 1, None
            )
        self.assertFalse(granted)
        self.assertEqual(reason, "revocation_persist_failed")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
