"""R25-FIX — 已声明目录的直写归属：逐项核证，混合/窗外/未声明仍拒。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import Isolation, Target, WriteSet  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9798"


class _DirectTreeBody:
    def __init__(self, report: Path, source: Path, venv: Path):
        self.report = report
        self.source = source
        self.venv = venv

    def run(self, task, **kwargs) -> RunResult:
        self.report.parent.mkdir(parents=True, exist_ok=True)
        self.report.write_text("GOOD\n", encoding="utf-8")
        (self.source / "old.py").write_text("NEW = True\n", encoding="utf-8")
        (self.source / "new.py").write_text("ADDED = True\n", encoding="utf-8")
        (self.venv / "synced.py").write_text("SYNCED = True\n", encoding="utf-8")
        return RunResult(exit_code=0, stdout="", stderr="")


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.source = self.production / "repo"
        self.venv = self.production / "venv" / "foreman_plane"
        self.source.mkdir(parents=True)
        self.venv.mkdir(parents=True)
        (self.source / "old.py").write_text("OLD = True\n", encoding="utf-8")
        (self.source / "keep.py").write_text("KEEP = True\n", encoding="utf-8")
        (self.venv / "old.py").write_text("OLD = True\n", encoding="utf-8")
        self.report = self.production / "outbox" / "report.md"
        self.report.parent.mkdir(parents=True)
        self.report.write_text("OLD\n", encoding="utf-8")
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
        # Unchanged baseline children need ordinary first-use provenance;
        # this isolates the test from the direct-write attribution under test.
        (self.home / "settings.json").write_text(
            json.dumps(
                {
                    "first_use_allow": [
                        str(self.source / "keep.py"),
                        str(self.venv / "old.py"),
                    ]
                }
            ),
            encoding="utf-8",
        )

    def card(self, *, report_inside: bool = False) -> str:
        report = self.source / "nested-report.md" if report_inside else self.report
        return "\n".join(
            [
                "【scope】system",
                "【permission】danger-full-access",
                f"【id】{TASK}",
                f"【验收】{report}::contains=GOOD",
                f"【可写路径】{self.source}",
                f"【可写路径】{self.venv}",
                *([] if report_inside else [f"【可写路径】{report}"]),
                "干活。",
            ]
        ) + "\n"

    def dispatch(self, body, **kwargs) -> tuple[Dispatcher, dict]:
        dispatcher = Dispatcher(self.config, runner=body)
        receipt = dispatcher.dispatch(
            self.card(**kwargs), agent="writer", workdir=str(self.home)
        )
        return dispatcher, receipt

    def events(self, kind: str) -> list[dict]:
        return [r for r in self.ledger.events(TASK) if r.get("event") == kind]

    def directory_probe(self, *, declared: bool = True):
        attempt = self.home / "attempt"
        staged = attempt / "_stage" / "repo"
        target = Target(
            literal=str(self.source),
            relative=False,
            final=str(self.source),
            key=str(self.source),
            staged=str(staged),
            declared=declared,
            scope=True,
        )
        write_set = WriteSet(targets=(target,))
        isolation = Isolation(attempt)
        snapshot = isolation.snapshot(write_set)
        card = SimpleNamespace(
            scope="system",
            permission="danger-full-access",
            permission_declared=True,
        )
        return write_set, isolation, snapshot, card


class AuthorisedDirectoryTests(_Case):
    def test_declared_directories_are_attributed_and_adopted(self) -> None:
        dispatcher, receipt = self.dispatch(
            _DirectTreeBody(self.report, self.source, self.venv)
        )
        self.assertTrue(receipt.get("acceptance_ok"), receipt.get("acceptance_reason"))
        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        self.assertEqual(receipt.get("commit_reason"), "ok")
        self.assertEqual(receipt.get("published"), [], "不回写 stage 覆盖现物")
        self.assertEqual((self.source / "old.py").read_text(), "NEW = True\n")
        self.assertEqual((self.source / "new.py").read_text(), "ADDED = True\n")
        self.assertEqual((self.venv / "synced.py").read_text(), "SYNCED = True\n")
        self.assertTrue(dispatcher._authority_path(TASK).exists())

        classified = {
            item.get("final"): item
            for item in receipt.get("change_classification") or []
        }
        self.assertEqual(
            {str(self.source), str(self.venv), str(self.report)}, set(classified)
        )
        for final in (str(self.source), str(self.venv)):
            item = classified[final]
            self.assertEqual(item.get("class"), "authorized_direct_write")
            evidence = item.get("evidence") or {}
            self.assertEqual(evidence.get("mtime_source"), "child_stats")
            self.assertTrue(evidence.get("mtime_is_only_a_clue"))
            self.assertTrue(evidence.get("attributed"))
            basis = evidence.get("direct_write_basis") or {}
            self.assertEqual(basis.get("target_kind"), "dir")
            self.assertTrue(basis.get("declared"))
            self.assertEqual(set(basis.get("live_files") or {}), set(basis.get("file_stats") or {}))
        self.assertEqual(
            classified[str(self.report)].get("class"), "authorized_direct_write"
        )
        auth = self.events("direct_write_authorized")
        self.assertTrue(auth)
        self.assertEqual(
            set(auth[0].get("targets") or []),
            {str(self.source), str(self.venv), str(self.report)},
        )


class RejectedDirectoryTests(_Case):
    def test_undeclared_directory_is_not_a_candidate(self) -> None:
        write_set, isolation, snapshot, card = self.directory_probe(declared=False)
        (self.source / "new.py").write_text("NEW\n", encoding="utf-8")
        window = (time.time() - 1.0, time.time() + 1.0)
        candidates = Dispatcher._direct_final_candidates(
            card, write_set, isolation, snapshot, window
        )
        self.assertEqual(candidates, {})
        classified = isolation.classify_changes(
            isolation.detect_changes(write_set, snapshot),
            window=window,
            snapshot=snapshot,
            direct_writes=candidates,
        )
        self.assertEqual(classified[0].get("class"), "unattributed")

    def test_directory_requires_declared_high_risk_permission(self) -> None:
        write_set, isolation, snapshot, card = self.directory_probe()
        card.permission = "read-only"
        (self.source / "new.py").write_text("NEW\n", encoding="utf-8")
        window = (time.time() - 1.0, time.time() + 1.0)
        candidates = Dispatcher._direct_final_candidates(
            card, write_set, isolation, snapshot, window
        )
        self.assertEqual(candidates, {})
        classified = isolation.classify_changes(
            isolation.detect_changes(write_set, snapshot),
            window=window,
            snapshot=snapshot,
            direct_writes=candidates,
        )
        self.assertEqual(classified[0].get("class"), "unattributed")

    def test_outside_window_directory_write_stays_external_conflict(self) -> None:
        write_set, isolation, snapshot, card = self.directory_probe()
        changed = self.source / "new.py"
        changed.write_text("NEW\n", encoding="utf-8")
        stale = int((time.time() - 100000) * 1_000_000_000)
        os.utime(changed, ns=(stale, stale))
        window = (time.time() - 1.0, time.time() + 1.0)
        candidates = Dispatcher._direct_final_candidates(
            card, write_set, isolation, snapshot, window
        )
        self.assertEqual(candidates, {})
        classified = isolation.classify_changes(
            isolation.detect_changes(write_set, snapshot),
            window=window,
            snapshot=snapshot,
            direct_writes=candidates,
        )
        self.assertEqual(classified[0].get("class"), "external_conflict")
        self.assertEqual(classified[0].get("reason"), "outside_execution_window")

    def test_one_stale_item_blocks_the_whole_directory(self) -> None:
        write_set, isolation, snapshot, card = self.directory_probe()
        stale_file = self.source / "old.py"
        fresh_file = self.source / "new.py"
        stale_file.write_text("STALE\n", encoding="utf-8")
        fresh_file.write_text("FRESH\n", encoding="utf-8")
        stale = int((time.time() - 100000) * 1_000_000_000)
        os.utime(stale_file, ns=(stale, stale))
        window = (time.time() - 1.0, time.time() + 1.0)
        candidates = Dispatcher._direct_final_candidates(
            card, write_set, isolation, snapshot, window
        )
        self.assertEqual(candidates, {}, "新文件的 mtime 不能替旧文件作证")
        classified = isolation.classify_changes(
            isolation.detect_changes(write_set, snapshot),
            window=window,
            snapshot=snapshot,
            direct_writes=candidates,
        )
        self.assertNotEqual(classified[0].get("class"), "authorized_direct_write")
        self.assertEqual(classified[0]["evidence"].get("mtime_source"), "child_stats")

    def test_undeclared_nested_acceptance_blocks_mixed_batch(self) -> None:
        nested_report = self.source / "nested-report.md"

        class _MixedBody:
            def run(inner, task, **kwargs) -> RunResult:
                nested_report.write_text("GOOD\n", encoding="utf-8")
                (self.source / "new.py").write_text("NEW\n", encoding="utf-8")
                return RunResult(exit_code=0, stdout="", stderr="")

        _dispatcher, receipt = self.dispatch(_MixedBody(), report_inside=True)
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(self.events("direct_write_authorized"), [])
        self.assertEqual(nested_report.read_text(encoding="utf-8"), "GOOD\n")
        classified = {
            item.get("final"): item for item in receipt.get("change_classification") or []
        }
        self.assertEqual(
            classified[str(nested_report)].get("class"), "unattributed"
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
