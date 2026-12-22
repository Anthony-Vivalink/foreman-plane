"""R23-FIX（R22-EVAL §7 第 1 条）—— 「先阻断未证放行」的 §4 反例硬验收。

只用临时目录与合成账本，不触碰生产账与 FOREMAN_HOME。

每一例都带**正对照**（同一账本在故障前/证明后确实放行），反例才不是
恒假的绿例：断言的是「未证 ⇒ 依赖/gate/ready/提交权一律不放行」，以及
「按同一操作键证明后 ⇒ 一致放行」。覆盖 §4：
* flush 窗口（主账 flush 后 fsync 前换实例）；
* defer 后重新放行 / 挂起后仍放行下游（真实重放路径）；
* 读错、零字节重试让未证 pass 生效；
* 部分取消 / 未证续租沿用权限；
* 重放借别的提交清 pending。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.gate import evaluate_gate  # noqa: E402
from foreman_plane.ledger import (  # noqa: E402
    DecisionSnapshot,
    Ledger,
    LedgerRepairError,
    ReceiptState,
    WriteOutcome,
    utcnow,
)
from foreman_plane.runner import Dispatcher  # noqa: E402

DEP = "T-20261221-01"
NEXT = "T-20261221-02"
TASK = "T-20261221-9751"
REAL_FSYNC = os.fsync


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def dispatcher(self, ledger: Ledger | None = None) -> Dispatcher:
        home = Path(self._tmp.name) / "home"
        home.mkdir(parents=True, exist_ok=True)
        config = load_config(
            {"FOREMAN_HOME": str(home), "FOREMAN_LEASE": "900", "FOREMAN_HEARTBEAT_S": "5"}
        )
        (home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": '"python" -c "pass" {task}'}}}),
            encoding="utf-8",
        )
        return Dispatcher(config, runner=object(), ledger=ledger or self.ledger)

    def card(self, task_id: str = NEXT, depends_on: str | None = DEP):
        text = f"【id】{task_id}"
        if depends_on:
            text += f"\n【depends_on】{depends_on}"
        return parse_task_card(text)

    def blocked(self, ledger: Ledger | None = None):
        """依赖 / gate / ready 三处一致不放行（判决点同源取证）。"""
        led = ledger or self.ledger
        self.assertFalse(led.is_dependency_satisfied(DEP))
        self.assertFalse(evaluate_gate(self.card(), led).allowed)
        self.assertEqual(self.dispatcher(led).ready_tasks(), [])

    def allowed(self, ledger: Ledger | None = None):
        led = ledger or self.ledger
        self.assertTrue(led.is_dependency_satisfied(DEP))
        self.assertTrue(evaluate_gate(self.card(), led).allowed)
        self.assertTrue(self.dispatcher(led).ready_tasks())

    def seed(self) -> None:
        self.path.write_text(
            json.dumps({"event": "attempt", "task_id": DEP, "epoch": 1}) + "\n"
            + json.dumps({"event": "blocked", "task_id": NEXT, "depends_on": [DEP]}) + "\n",
            encoding="utf-8",
        )

    def done_fields(self, **extra):
        fields = {"verdict": "pass", "acceptance_ok": True, "epoch": 1}
        fields.update(extra)
        return fields

    @staticmethod
    def fail_fsync(fd: int) -> None:
        raise OSError("fsync boom")


class CommonVersionTests(_Base):
    def test_main_ledger_op_and_receipt_share_verifiable_version(self) -> None:
        """写前意图 → op_id 同时落主账与收据；坏收据显式为 UNKNOWN 而非已证。"""
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())
        event = [e for e in self.ledger.events(strict=True) if e.get("event") == "done"][0]
        op_id = event.get("op_id")
        self.assertTrue(op_id, "主账事件必须带操作 ID")
        receipts, state = self.ledger._load_receipts()
        self.assertEqual(state, ReceiptState.OK)
        match = [r for r in receipts if r.get("op_id") == op_id]
        self.assertEqual(len(match), 1)
        self.assertEqual(match[0]["outcome"], WriteOutcome.PERSISTED)
        self.assertEqual(self.ledger._receipt_key(event), self.ledger._receipt_key(match[0]))
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.OK)
        snap = DecisionSnapshot(self.ledger)
        self.assertTrue(snap.terminal_is_proven(DEP, "done"))
        self.allowed()  # 正对照

        self.ledger._receipt_path().write_text("[null]", encoding="utf-8")
        self.assertEqual(self.ledger.receipt_state(), ReceiptState.UNKNOWN)
        snap = DecisionSnapshot(Ledger(self.path))
        self.assertEqual(snap.receipt_state, ReceiptState.UNKNOWN)
        self.assertFalse(snap.terminal_is_proven(DEP, "done"))
        self.blocked(Ledger(self.path))  # 未知不得当已证，也不得抛 AttributeError


class FlushWindowTests(_Base):
    def test_flush_window_cannot_release_before_fsync_proof(self) -> None:
        """主账 flush 后、fsync 抛错前的窗口内换实例，仍须一致阻断。"""
        self.seed()
        observed: list[bool] = []

        def fsync_with_window(fd: int) -> None:
            fresh = Ledger(self.path)
            snap = DecisionSnapshot(fresh)
            observed.append(not snap.terminal_is_proven(DEP, "done"))
            self.blocked(fresh)
            raise OSError("fsync boom")

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fsync_with_window):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields())
        self.assertEqual(observed, [True], "窗口内必须真的被检查到")
        self.blocked(Ledger(self.path))

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
            Ledger(self.path).append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))  # 证明后一致放行


class DeferTests(_Base):
    def _unproven_done(self) -> None:
        self.seed()
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields())

    def test_defer_changes_last_event_but_must_not_release_downstream(self) -> None:
        """§4 最重要反例：挂起事件改掉 last_event 后新实例仍不得放行。"""
        self._unproven_done()
        self.ledger.append("closure_deferred", DEP, reason="terminal_write_unverified", epoch=1)
        fresh = Ledger(self.path)
        state = fresh.states(strict=True)[DEP]
        self.assertEqual(state.get("last_event"), "closure_deferred")
        self.assertEqual(state.get("status"), "done", "done/pass 字节仍可见")
        self.assertFalse(fresh.write_is_proven(DEP, "done", None, 1))
        self.assertFalse(fresh.decision_snapshot().terminal_is_proven(DEP, "done"))
        self.blocked(fresh)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
            fresh.append("done", DEP, **self.done_fields())
        self.allowed(fresh)

    def test_replay_defer_does_not_release_downstream(self) -> None:
        """真实重放路径：写 closure_deferred 之后下游 gate/ready 仍须阻断。"""
        self._unproven_done()
        dispatcher = self.dispatcher()
        version = {"files": {}, "dirs": {}}
        commit_id = dispatcher._commit_id(DEP, None, 1, version)
        dispatcher._write_pending_closure(
            DEP, None, 1, commit_id, version, manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )
        dispatcher._replay_pending_closures(DEP)
        events = dispatcher.ledger.events(DEP)
        self.assertTrue(any(e.get("event") == "closure_deferred" for e in events))
        self.blocked(Ledger(self.path))


class ReadErrorAndRetryTests(_Base):
    def _proven_done(self) -> None:
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())

    def test_bad_receipt_json_is_unknown_not_proven(self) -> None:
        self._proven_done()
        self.allowed()
        original = self.ledger._receipt_path().read_bytes()
        for bad in ("{not json", "[null]", '"a string"'):
            with self.subTest(bad=bad):
                self.ledger._receipt_path().write_text(bad, encoding="utf-8")
                fresh = Ledger(self.path)
                self.assertEqual(fresh.receipt_state(), ReceiptState.UNKNOWN)
                self.assertFalse(fresh.write_is_proven(DEP, "done", None, 1))
                self.blocked(fresh)
        # 恢复**原有**收据字节后正对照仍放行（不是恒假的绿例；只补一条
        # 别的收据不足以证明 done，正是本轮按操作键取证的要求）。
        self.ledger._receipt_path().write_bytes(original)
        self.allowed()

    def test_zero_byte_retry_cannot_overwrite_pending_proof(self) -> None:
        """§4 零字节重试：open 失败、0 字节却报 not_written，新实例仍须挂起。"""
        self.seed()
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields())
        real_open = open

        def open_fails_for_main(path, mode="r", *args, **kwargs):
            if str(path) == str(self.path) and mode == "a":
                raise OSError("open boom")
            return real_open(path, mode, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=open_fails_for_main):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields())
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.NOT_WRITTEN)
        receipts, _ = self.ledger._load_receipts()
        self.assertFalse(
            any(r.get("event") == "done" and r.get("outcome") == WriteOutcome.PERSISTED for r in receipts)
        )
        self.blocked(Ledger(self.path))
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
            Ledger(self.path).append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))


class LeaseAndCancelTests(_Base):
    def _live_lease(self) -> Dispatcher:
        dispatcher = self.dispatcher()
        led = dispatcher.ledger
        led.append("attempt", TASK, attempt_id="att1", epoch=1)
        led.append("running", TASK, attempt_id="att1", epoch=1, lease_s=900)
        return dispatcher

    def test_unproven_renewal_and_partial_cancel_cannot_keep_authority(self) -> None:
        """未证续租 / 部分取消后，提交锁内重验须拒绝沿用权限。"""
        dispatcher = self._live_lease()
        led = dispatcher.ledger
        granted, reason = dispatcher._commit_admission(TASK, "att1", 1, utcnow())
        self.assertEqual((granted, reason), (True, "ok"), "正对照：有效租约确实可提交")

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                led.append("heartbeat", TASK, attempt_id="att1", epoch=1, lease_s=900)
        granted, reason = dispatcher._commit_admission(TASK, "att1", 1, utcnow())
        self.assertFalse(granted)
        # 租约点在同源快照里先看到未证操作，或提交锁重验时再看到，
        # 两条拒绝路径都不得沿用权限。
        self.assertIn(reason, ("unknown_state", "unproven_lease_operation"))

        other = self._live_lease()
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                other.ledger.append("cancelled", TASK, attempt_id="att1", epoch=1, reason="x")
        granted, reason = other._commit_admission(TASK, "att1", 1, utcnow())
        self.assertFalse(granted)
        # 部分取消的字节可见时，租约判决在 status=cancelled 就先拒绝；
        # 无论走哪条拒绝路径，权限都不得被沿用。
        self.assertIn(reason, ("task_cancelled", "unproven_lease_operation", "unknown_state"))


class BorrowedCommitTests(_Base):
    def test_replay_cannot_clear_pending_with_another_commit_proof(self) -> None:
        """§4.1/§4.3：异提交的 done/fail 不得给本提交借证，也不得先签后验。"""
        dispatcher = self.dispatcher()
        led = dispatcher.ledger
        version = {"files": {}, "dirs": {}}
        commit_id = dispatcher._commit_id(TASK, "att1", 1, version)
        self.assertTrue(dispatcher._record_published_version(TASK, "att1", 1, version, commit_id)[0])
        led.append("dispatch", TASK, attempt_id="att1", epoch=1)
        # 同代异提交、已证明持久化的 done/fail。
        led.append(
            "done", TASK, verdict="fail", acceptance_ok=False,
            attempt_id="att1", epoch=1, commit_id="c-other",
        )
        # 目标提交的 done/pass 同步失败 → pending。
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                led.append(
                    "done", TASK, verdict="pass", acceptance_ok=True,
                    attempt_id="att1", epoch=1, commit_id=commit_id,
                )
        self.assertFalse(led.write_is_proven(TASK, "done", "att1", 1), "缺 commit 也不得借旧证")
        self.assertFalse(
            led.write_is_proven(TASK, "done", "att1", 1, commit_id=str(commit_id)),
            "按 commit 精确核证必须仍为假",
        )
        dispatcher._write_pending_closure(
            TASK, "att1", 1, commit_id, version, manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )
        dispatcher._replay_pending_closures(TASK)
        self.assertTrue(dispatcher._pending_closure_path(TASK).exists())

        # 正对照：目标提交自己成功持久化后，重放才清 pending。
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
            led.append(
                "done", TASK, verdict="pass", acceptance_ok=True,
                attempt_id="att1", epoch=1, commit_id=commit_id,
            )
        dispatcher._replay_pending_closures(TASK)
        self.assertFalse(dispatcher._pending_closure_path(TASK).exists())

    def test_bogus_commit_is_rejected_before_any_side_effect(self) -> None:
        """§4.3 先签后验：错提交挂起前不得补 authority、登记、消标、签 done。"""
        dispatcher = self.dispatcher()
        version = {"files": {}, "dirs": {}}
        dispatcher._write_pending_closure(
            TASK, "att1", 1, "bogus", version, manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )
        dispatcher._replay_pending_closures(TASK)
        self.assertTrue(dispatcher._pending_closure_path(TASK).exists())
        self.assertFalse(dispatcher._authority_path(TASK).exists())
        done = [e for e in dispatcher.ledger.events(TASK) if e.get("event") == "done"]
        self.assertEqual(done, [])
        deferred = [e for e in dispatcher.ledger.events(TASK) if e.get("event") == "closure_deferred"]
        self.assertEqual(deferred[-1].get("reason"), "pending_closure_commit_mismatch")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
