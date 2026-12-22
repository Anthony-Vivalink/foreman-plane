"""R11-FIX — delivery integrity: 误写 / 误撤 / 错误放行.

R11-FIX 只做 R10-EVAL §5「下一步」第 1 条：先堵误写、误撤和错误放行。

覆盖的评审条目：

* A/G — 同一份「排除后的清单」贯穿观察/预期/冻结/复验/计划；
* B   — 整批通过不可变版本 + 单指针切换；恢复结果不被通用 restore 撤销；
* C   — 旧格式日志一律 quarantine（不动 final）；恢复前核 old_sha256；
        归档失败不得删原件；
* D   — 按资源版本 + commit_id 条件补偿（同字节新对象不是旧值）；
* E   — 先补闭合再删日志；证据不足不得补 pass；
* F   — 未知归属/读账不明/持久化不明时不改 final；
* §3  — isolation_violation 有可执行门禁：执行体只能写 stage，
        控制区与 final 由提交端独占。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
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

TASK = "T-20261221-9722"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Body:
    """A body that writes the file the card names (the *staged* copy)."""

    def __init__(self, content: str = "GOOD\n", exit_code: int = 0):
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
            self.on_run()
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

    def journal(self, payload: dict, name: str = "task.json") -> Path:
        path = self.home / "commits" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def v2_ops(self, dst: Path, new: bytes, old: bytes, backup: Path) -> list[dict]:
        return [
            {
                "dst": str(dst),
                "existed": True,
                "is_dir": False,
                "backup": str(backup),
                "old_sha256": _sha(old),
                "new_sha256": _sha(new),
                "switched": True,
            }
        ]


# ======================================================================
# A/G — one exclusion set for observation, expectation, freeze and plan
# ======================================================================
class ExclusionSetTests(_Case):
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

    def test_the_parent_manifest_never_owns_the_nested_target(self) -> None:
        iso, ws, final, pkg = self._pkg_case()
        frozen = iso.freeze(ws)
        dir_entry = next(
            entry for key, entry in frozen.items() if entry.get("kind") == "dir"
        )
        self.assertNotIn(
            "report.md", dir_entry["files"], "the nested target is excluded"
        )
        published = iso.publish(ws, frozen=frozen)
        self.assertTrue(published, iso.publish_errors)
        manifest = iso.published_manifest
        parent = manifest[str(pkg)]
        self.assertEqual(parent.get("kind"), "dir")
        self.assertNotIn(
            "report.md",
            parent.get("files") or {},
            "the published parent manifest must use the same exclusion set",
        )
        self.assertIn(str(final), manifest, "the nested target has its own entry")

    def test_observe_matches_the_published_manifest_for_a_nested_target(self) -> None:
        iso, ws, final, pkg = self._pkg_case()
        frozen = iso.freeze(ws)
        published = iso.publish(ws, frozen=frozen)
        self.assertTrue(published, iso.publish_errors)
        dispatcher = self.dispatcher()
        observed = dispatcher._observe_targets(ws, iso.published_manifest)
        mismatch = [item for item in observed if item.get("mismatch")]
        self.assertEqual(mismatch, [], "the observation must use the same set")
        self.assertEqual(
            sorted(item["final"] for item in observed),
            sorted([str(pkg), str(final)]),
        )

    def test_a_nested_main_deliverable_reaches_done(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        pkg = self.production / "pkg"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "keep.txt").write_text("KEEP\n", encoding="utf-8")
        # R18-FIX (R17-EVAL §6-1 第 1 条「目录逐项同门禁」) — 目录里的
        # **每个子项**现在都和单文件走同一道来源门禁：这一批没有自己
        # 产出、又没有已接受版本的子项，不能被签进这一代的清单。所以
        # 现成的 ``keep.txt`` 需要运营方**显式授权**它的首次使用
        # （home settings 的 ``first_use_allow``）—— 这正是这条规则要
        # 求的：以前整目录子项免检，预置的字节（``STOLEN``）能被签进
        # 清单并满足下游依赖（R17-EVAL §3.1 的完整误放行链）。
        #
        # 这里只补**夹具**（运营方的授权），断言一个字没改：这条用例
        # 验的是「嵌套的主交付物能走到 done」。
        (self.home / "settings.json").write_text(
            json.dumps({"first_use_allow": [str(pkg / "keep.txt")]}),
            encoding="utf-8",
        )
        final = pkg / "report.md"
        receipt = dispatcher.dispatch(
            self.card(f"{final}::contains=GOOD", writable=[str(pkg)]),
            agent="writer",
            workdir=str(self.home),
        )
        self.assertEqual(receipt.get("commit"), "published", receipt)
        self.assertEqual(final.read_text(encoding="utf-8"), "GOOD\n")
        self.assertEqual((pkg / "keep.txt").read_text(encoding="utf-8"), "KEEP\n")
        done = self.events("done")
        self.assertTrue(done, "the nested deliverable must reach a receipt")
        self.assertTrue(all(item.get("acceptance_ok") for item in done), done)
        self.assertEqual(
            [item for item in self.events("write_failed")],
            [],
            "a nested deliverable must not be reported as a failure",
        )


# ======================================================================
# C — a journal of an unknown shape is evidence, not a batch
# ======================================================================
class LegacyJournalTests(_Case):
    def _legacy_journal(self, dst: Path) -> Path:
        return self.journal(
            {
                "meta": {"task_id": TASK},
                "phase": "switching",
                "ops": [
                    {
                        "dst": str(dst),
                        "existed": True,
                        "is_dir": False,
                        "backup": str(dst),
                        "switched": True,
                        "new_sha256": _sha(b"NEW\n"),
                    }
                ],
                "temps": [],
            },
            name="legacy.json",
        )

    def test_a_legacy_journal_cannot_change_the_final(self) -> None:
        final = self.production / "a.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        jpath = self._legacy_journal(final)
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("quarantined_legacy", actions, recovered)
        self.assertEqual(
            final.read_text(encoding="utf-8"), "NEW\n", "the final must not be touched"
        )
        self.assertTrue(
            list((iso2.control_root / "journal-quarantine").glob("*")),
            "the legacy journal is kept as evidence",
        )

    def test_a_legacy_journal_makes_the_publish_fail_closed(self) -> None:
        final = self.production / "a.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        jpath = self._legacy_journal(final)
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("STAGED\n", encoding="utf-8")
        published = iso2.publish(
            ws,
            journal_path=jpath,
            journal_meta={"task_id": TASK},
        )
        self.assertEqual(published, [])
        self.assertEqual(final.read_text(encoding="utf-8"), "NEW\n")
        self.assertTrue(
            any("quarant" in str(e.get("error", "")) for e in iso2.publish_errors),
            iso2.publish_errors,
        )

    def test_a_backup_that_does_not_match_old_sha256_is_not_restored(self) -> None:
        final = self.production / "a.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        backup = iso.control_root / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        copy = backup / "a.md"
        copy.write_text("CORRUPT\n", encoding="utf-8")
        ops = self.v2_ops(final, b"NEW\n", b"OLD\n", copy)
        jpath = self.journal(
            {
                "version": 2,
                "phase": "prepared",
                "meta": {"task_id": TASK},
                "ops": ops,
                "temps": [],
                "manifest": {},
            }
        )
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertNotIn("restored", actions, recovered)
        self.assertIn("skipped_unknown_author", actions, recovered)
        self.assertEqual(
            final.read_text(encoding="utf-8"), "NEW\n", "the final must not change"
        )
        self.assertTrue(jpath.exists(), "an unresolved journal stays as evidence")

    def test_a_failed_archive_keeps_the_original_journal(self) -> None:
        final = self.production / "a.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        jpath = self._legacy_journal(final)
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        with mock.patch.object(
            Isolation, "_archive_journal", return_value=False
        ):
            iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        self.assertTrue(
            jpath.exists(), "a failed archive must not destroy the original"
        )
        self.assertTrue(
            any(
                e.get("error") == "journal_archive_failed"
                for e in iso2.publish_errors
            ),
            iso2.publish_errors,
        )


# ======================================================================
# B/D — the batch is switched as a whole and never clobbered
# ======================================================================
class BatchAndCompensationTests(_Case):
    def test_a_published_batch_is_not_undone_by_a_later_restore(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        iso = self.isolation()
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        snapshot = iso2.snapshot(ws)
        frozen = iso2.freeze(ws)
        published = iso2.publish(ws, frozen=frozen)
        self.assertTrue(published, iso2.publish_errors)
        self.assertEqual(final.read_text(encoding="utf-8"), "NEW\n")
        changes = iso2.detect_changes(ws, snapshot)
        restored = iso2.restore(ws, snapshot, iso2.claim_changes(changes))
        actions = [item.get("action") for item in restored]
        self.assertIn("skipped_published_batch", actions, restored)
        self.assertEqual(
            final.read_text(encoding="utf-8"), "NEW\n", "the batch must survive"
        )

    def test_the_same_bytes_with_a_new_inode_are_not_rolled_back(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        iso = self.isolation()
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        snapshot = iso2.snapshot(ws)
        # the body wrote the final — the detection captures its credential
        final.write_text("NEW\n", encoding="utf-8")
        changes = iso2.detect_changes(ws, snapshot)
        self.assertTrue(changes, "the direct write must be detected")
        # somebody else replaced the file with the *same* bytes
        other = final.with_name("other.md")
        other.write_text("NEW\n", encoding="utf-8")
        os.replace(other, final)
        restored = iso2.restore(ws, snapshot, iso2.claim_changes(changes))
        actions = [item.get("action") for item in restored]
        self.assertIn("skipped_unknown_author", actions, restored)
        self.assertEqual(
            final.read_text(encoding="utf-8"), "NEW\n", "the new owner keeps its bytes"
        )

    def test_a_change_without_an_ownership_claim_is_never_restored(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        iso = self.isolation()
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        snapshot = iso2.snapshot(ws)
        final.write_text("NEW\n", encoding="utf-8")
        changes = iso2.detect_changes(ws, snapshot)
        restored = iso2.restore(ws, snapshot, changes)
        actions = [item.get("action") for item in restored]
        self.assertEqual(
            actions, ["skipped_unknown_author"], "the observation is not an authority"
        )
        self.assertEqual(final.read_text(encoding="utf-8"), "NEW\n")

    def test_the_rollback_of_a_batch_skips_a_target_changed_in_the_meantime(self) -> None:
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        iso = self.isolation()
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        staged = Path(ws.targets[0].staged)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text("NEW\n", encoding="utf-8")
        published = iso2.publish(ws)
        self.assertTrue(published, iso2.publish_errors)
        # a winner replaced the final after the switch
        final.write_text("WINNER\n", encoding="utf-8")
        rolled_back = iso2.rollback_publication()
        actions = [item.get("action") for item in rolled_back]
        self.assertIn("skipped_unknown_author", actions, rolled_back)
        self.assertEqual(
            final.read_text(encoding="utf-8"), "WINNER\n", "the winner keeps its bytes"
        )


# ======================================================================
# E — the terminal closure needs a complete evidence
# ======================================================================
class TerminalClosureTests(_Case):
    def _pending(self, dispatcher: Dispatcher, **overrides) -> Path:
        path = dispatcher._pending_closure_path(TASK)
        payload = {
            "task_id": TASK,
            "attempt_id": f"{TASK}-a01",
            "epoch": 1,
            "commit_id": "commit-1",
            "version": {"files": {}, "dirs": {}},
            "manifest": {},
            "evidence": {"raw_verdict": "pass", "acceptance_ok": True},
            "ts": "2026-12-21T00:00:00Z",
        }
        payload.update(overrides)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_a_pending_closure_without_evidence_is_kept_and_never_passes(self) -> None:
        dispatcher = self.dispatcher()
        path = self._pending(dispatcher, evidence={})
        dispatcher._replay_pending_closures(TASK)
        self.assertTrue(path.exists(), "the record is the only evidence")
        self.assertEqual(self.events("done"), [], "no receipt without an evidence")
        deferred = self.events("closure_deferred")
        self.assertTrue(deferred, "the deferral is recorded")
        self.assertEqual(deferred[-1].get("reason"), "pending_closure_without_evidence")

    def test_a_pending_closure_with_changed_bytes_is_kept(self) -> None:
        dispatcher = self.dispatcher()
        final = self.production / "out.md"
        final.write_text("CHANGED\n", encoding="utf-8")
        manifest = {
            str(final): {"kind": "file", "exists": True, "sha256": _sha(b"OLD\n")}
        }
        path = self._pending(dispatcher, manifest=manifest)
        dispatcher._replay_pending_closures(TASK)
        self.assertTrue(path.exists(), "the record is kept")
        self.assertEqual(self.events("done"), [])
        deferred = self.events("closure_deferred")
        self.assertTrue(deferred)
        self.assertEqual(deferred[-1].get("reason"), "published_version_changed")

    def test_an_unreadable_pending_closure_is_kept(self) -> None:
        dispatcher = self.dispatcher()
        path = dispatcher._pending_closure_path(TASK)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        dispatcher._replay_pending_closures(TASK)
        self.assertTrue(path.exists(), "an unreadable record is still evidence")
        self.assertEqual(self.events("done"), [])
        deferred = self.events("closure_deferred")
        self.assertTrue(deferred)
        self.assertEqual(deferred[-1].get("reason"), "pending_closure_unreadable")

    def test_a_committed_journal_survives_until_the_receipt_is_closed(self) -> None:
        final = self.production / "out.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        backup = iso.control_root / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        copy = backup / "out.md"
        copy.write_text("OLD\n", encoding="utf-8")
        ops = self.v2_ops(final, b"NEW\n", b"OLD\n", copy)
        manifest = {
            str(final): {"kind": "file", "exists": True, "sha256": _sha(b"NEW\n")}
        }
        jpath = self.journal(
            {
                "version": 2,
                "phase": "committed",
                "meta": {"task_id": TASK, "attempt_id": f"{TASK}-a01", "epoch": 1},
                "ops": ops,
                "temps": [],
                "manifest": manifest,
            }
        )
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("committed_recovered", actions, recovered)
        self.assertTrue(
            jpath.exists(), "the journal is the evidence until the receipt exists"
        )
        entry = next(
            item for item in recovered if item.get("action") == "committed_recovered"
        )
        self.assertEqual(entry.get("journal"), str(jpath))
        self.assertIn("manifest", entry)

    def test_the_journal_is_only_deleted_after_the_receipt_exists(self) -> None:
        dispatcher = self.dispatcher()
        final = self.production / "out.md"
        final.write_text("NEW\n", encoding="utf-8")
        manifest = {
            str(final): {"kind": "file", "exists": True, "sha256": _sha(b"NEW\n")}
        }
        # A journal supplies the original verdict, never an inferred pass.
        evidence = {"raw_verdict": "pass", "acceptance_ok": True}
        meta = {"task_id": TASK, "attempt_id": "a1", "epoch": 1, "evidence": evidence}
        manifest[str(final)]["closure"] = {
            "evidence_sha256": Isolation.closure_digest(evidence), "rewrite_marks": {},
            "plan_sha256": Isolation.closure_digest({}),
        }
        self.ledger.append("dispatch", TASK, attempt_id="a1", epoch=1,
                           lease_expires_at="2099-01-01T00:00:00Z")
        owner = self.dispatcher()
        version = owner._manifest_version(manifest)
        commit = owner._commit_id(TASK, "a1", 1, version)
        self.assertTrue(owner._record_published_version(TASK, "a1", 1, version, commit)[0])
        jpath = self.journal(
            {
                "version": 2,
                "phase": "committed",
                "meta": meta,
                "ops": [],
                "temps": [],
                "manifest": manifest,
            }
        )
        dispatcher._close_recovered_journal(
            {
                "final": str(jpath),
                "action": "committed_recovered",
                "journal": str(jpath),
                "meta": meta,
                "ops": [],
                "manifest": manifest,
            }
        )
        self.assertFalse(
            jpath.exists(), "the journal goes away once the receipt exists"
        )
        done = self.events("done")
        self.assertTrue(done, "the receipt is written")
        self.assertTrue(all(item.get("acceptance_ok") for item in done), done)


# ======================================================================
# F — the recovery needs an admission of its own
# ======================================================================
class AuthorityTests(_Case):
    def _prepared_journal(self, iso: Isolation, final: Path) -> Path:
        backup = iso.control_root / "backup"
        backup.mkdir(parents=True, exist_ok=True)
        copy = backup / "out.md"
        copy.write_text("OLD\n", encoding="utf-8")
        ops = self.v2_ops(final, b"NEW\n", b"OLD\n", copy)
        return self.journal(
            {
                "version": 2,
                "phase": "prepared",
                "meta": {"task_id": TASK},
                "ops": ops,
                "temps": [],
                "manifest": {},
            }
        )

    def test_the_recovery_of_a_batch_needs_an_admission(self) -> None:
        final = self.production / "out.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        jpath = self._prepared_journal(iso, final)
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        published = iso2.publish(
            ws,
            journal_path=jpath,
            journal_meta={"task_id": TASK},
            authorize=lambda: (False, "lease_expired"),
        )
        self.assertEqual(published, [], "an unauthorised attempt publishes nothing")
        self.assertEqual(
            final.read_text(encoding="utf-8"), "NEW\n", "the final must not change"
        )
        self.assertTrue(jpath.exists(), "the journal is the evidence")
        self.assertTrue(
            any(
                str(e.get("error", "")).startswith("authorization_lost")
                for e in iso2.publish_errors
            ),
            iso2.publish_errors,
        )

    def test_an_admitted_recovery_rolls_the_batch_back(self) -> None:
        final = self.production / "out.md"
        final.write_text("NEW\n", encoding="utf-8")
        iso = self.isolation()
        jpath = self._prepared_journal(iso, final)
        iso2, ws = self.write_set(self.card(f"{final}::min_bytes=1"), iso)
        recovered = iso2._recover_journal(jpath, write_set=ws, meta={"task_id": TASK})
        actions = [item.get("action") for item in recovered]
        self.assertIn("restored", actions, recovered)
        self.assertEqual(final.read_text(encoding="utf-8"), "OLD\n")


# ======================================================================
# §3 — the isolation gate: the body writes the stage, the commit owns the final
# ======================================================================
class IsolationGateTests(_Case):
    def test_a_direct_write_to_the_final_is_reported_as_a_violation(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")

        def direct_write() -> None:
            final.write_text("STOLEN\n", encoding="utf-8")

        body.on_run = direct_write
        receipt = dispatcher.dispatch(
            self.card(f"{final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        self.assertTrue(
            receipt.get("direct_writes"),
            "the body wrote a final target directly",
        )
        # R14-FIX-B (§5-1) — 指认执行体需要**正证**：final 上的字节必须
        # 就是这一代执行体产出的字节。STOLEN 不是（stage 里是 GOOD），
        # 所以这一次差异**无法归因**：既不覆盖 final，也不指控执行体。
        self.assertEqual(
            receipt.get("commit_reason"),
            "unattributed_change",
            "without positive evidence the change is not blamed on the body",
        )
        self.assertEqual(
            self.events("isolation_violation"),
            [],
            "a change without positive evidence is never a violation",
        )
        self.assertTrue(self.events("write_rejected"), "the batch is refused")
        self.assertEqual(
            final.read_text(encoding="utf-8"),
            "STOLEN\n",
            "R14-FIX-B (§5-1) — 没有正证就不覆盖：谁的字节不知道，就不动",
        )

    def test_the_control_area_is_owned_by_the_commit_endpoint(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        final = self.production / "out.md"
        final.write_text("OLD\n", encoding="utf-8")
        receipt = dispatcher.dispatch(
            self.card(f"{final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        attempt_dir = Path(receipt["attempt_dir"])
        control = attempt_dir / "_control"
        self.assertTrue(control.is_dir(), "the control area lives in the attempt")
        # the journal belongs to the commit endpoint, not to the body
        journal = dispatcher._commit_journal_path(TASK)
        self.assertTrue(str(journal).startswith(str(self.home)), journal)
        self.assertNotIn(str(journal), str(attempt_dir), journal)
        # the body wrote the stage, the commit endpoint published the final
        self.assertEqual(receipt.get("direct_writes"), [])
        self.assertEqual(final.read_text(encoding="utf-8"), "GOOD\n")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
