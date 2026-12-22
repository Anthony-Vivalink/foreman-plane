"""R24-FIX（R23-EVAL §7 第 1 条）—— 「放行只认当前有效操作的同一版证据」。

只用临时目录与合成账本，不触碰生产账与 FOREMAN_HOME。每例带**正对照**：
故障前/合法重试成功后确实放行，反例断言的是「证据不一致 ⇒ 依赖/gate/ready
/提交权一致拒绝」，不是恒假的绿例。

覆盖 §3.2 同键跨操作交错、§3.1 结果目录同步失败、§3.3 短取消 / 续租
收据丢失 / 混合账新代 / 未知表覆盖，以及重试替代关系与迁移界线。
"""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from test_r23_unproven_release import DEP, NEXT, TASK, REAL_FSYNC, _Base

from foreman_plane.ledger import (
    DecisionSnapshot,
    Ledger,
    LedgerRepairError,
    ReceiptState,
    WriteOutcome,
    utcnow,
)


class SameVersionTests(_Base):
    def _proven_pass(self) -> Ledger:
        self.seed()
        self.ledger.append("done", DEP, **self.done_fields())
        return self.ledger

    def test_view_version_changed_forces_a_reread(self) -> None:
        """§3.2 交错：折叠 pass 后收据被另一次写替换，必须重取而非放行。"""
        self._proven_pass()
        self.allowed()  # 正对照

        other = Ledger(self.path)
        original = other._load_receipts

        def replace_receipt_then_load():
            result = original()
            other._load_receipts = original
            # 另一实例把同键收据换成另一次操作的证明（不进写者锁，避免
            # 与读锁互相等待）：版本指纹必须变化并触发重取。
            stale = [dict(r) for r in result[0]]
            for r in stale:
                if r.get("event") == "done" and r.get("outcome") == WriteOutcome.PERSISTED:
                    r["op_id"] = "another-operation"
            other._write_receipts(stale)
            return result

        other._load_receipts = replace_receipt_then_load
        snap = DecisionSnapshot(other)
        self.assertEqual(snap.receipt_state, ReceiptState.OK)
        receipts, _state = other._load_receipts()
        self.assertIn("another-operation", [r.get("op_id") for r in receipts])
        self.assertFalse(snap.terminal_is_proven(DEP, "done"), "重取后旧 op_id 的证明已不在同一版里")
        self.blocked(Ledger(self.path))

    def test_proof_is_bound_to_the_exact_op_id(self) -> None:
        """§3.2 单变量对照：只改已证收据的 op_id，三处必须拒。"""
        self._proven_pass()
        self.allowed()  # 正对照
        path = self.ledger._receipt_path()
        original = path.read_bytes()
        receipts = json.loads(original)
        for item in receipts:
            if item.get("outcome") == WriteOutcome.PERSISTED and item.get("event") == "done":
                item["op_id"] = "another-operation"
        path.write_text(json.dumps(receipts, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        snap = DecisionSnapshot(Ledger(self.path))
        self.assertEqual(snap.receipt_state, ReceiptState.UNKNOWN)
        self.assertFalse(snap.terminal_is_proven(DEP, "done"))
        self.blocked(Ledger(self.path))
        # 恢复原有证据字节（含目录同步锚点）后正对照重新放行。
        path.write_bytes(original)
        self.allowed(Ledger(self.path))

    def test_result_directory_sync_failure_is_unknown_on_both_instances(self) -> None:
        """§3.1：结果收据目录同步失败，本实例与新实例必须一致拒绝。"""
        self.seed()
        calls: list[int] = []

        def counting_fsync(fd: int) -> None:
            calls.append(1)
            if len(calls) == 6:  # 结果收据的目录 fsync
                raise OSError("receipt dir fsync boom")
            return REAL_FSYNC(fd)

        with mock.patch("foreman_plane.ledger._OS_FSYNC", side_effect=counting_fsync):
            with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
                with self.assertRaises(LedgerRepairError):
                    self.ledger.append("done", DEP, **self.done_fields())
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        fresh = Ledger(self.path)
        # 补偿把收据域恢复到已知（OK）但未证的状态：不是未知表空表覆盖，
        # 也不留一份新实例会误信的 persisted 证明。
        self.assertEqual(fresh.receipt_state(), ReceiptState.OK)
        self.assertFalse(fresh.write_is_proven(DEP, "done", None, 1))
        self.assertFalse(DecisionSnapshot(fresh).terminal_is_proven(DEP, "done"))
        self.blocked(fresh)
        # 正对照：重试成功、目录同步锚点写全后一致放行。
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
            Ledger(self.path).append("done", DEP, **self.done_fields())
        self.allowed(Ledger(self.path))

    def test_explicit_retry_substitution_relation(self) -> None:
        """失败写被合法重试取代：旧条记 superseded_by、新条记 replaces_op_id。"""
        self.seed()
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=self.fail_fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, **self.done_fields())
        self.blocked(Ledger(self.path))
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=REAL_FSYNC):
            self.ledger.append("done", DEP, **self.done_fields())
        receipts, state = self.ledger._load_receipts()
        self.assertEqual(state, ReceiptState.OK)
        old = [r for r in receipts if r.get("superseded_by_op_id")]
        new = [r for r in receipts if r.get("replaces_op_id")]
        self.assertEqual(len(old), 1)
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["replaces_op_id"], old[0]["op_id"])
        self.assertEqual(old[0]["superseded_by_op_id"], new[0]["op_id"])
        self.assertFalse(
            self.ledger.write_is_proven(DEP, "done", None, 1, op_id=old[0]["op_id"]),
            "被取代的旧操作不得再充当证明",
        )
        self.allowed(Ledger(self.path))  # 正对照：合法重试后放行

    def test_unknown_receipt_table_is_not_overwritten_by_an_empty_one(self) -> None:
        """§3.3：非法 UTF-8 的未知表不得由一条无关 note 刷成只含 note 的 OK 表。"""
        self._proven_pass()
        path = self.ledger._receipt_path()
        path.write_bytes(b"\xff\xfe not utf8")
        self.assertEqual(Ledger(self.path).receipt_state(), ReceiptState.UNKNOWN)
        with self.assertRaises(LedgerRepairError):
            Ledger(self.path).append("note", NEXT, text="unrelated")
        self.assertEqual(path.read_bytes(), b"\xff\xfe not utf8", "未知表原字节不得被覆盖")
        self.blocked(Ledger(self.path))

    def test_migration_boundary_keeps_legacy_pass_usable_in_mixed_ledger(self) -> None:
        """§3.3 新退化：混合账追加无关 note 后旧 pass 立即可用性不得丢失。"""
        self.path.write_text(
            json.dumps({"event": "attempt", "task_id": DEP, "epoch": 1}) + "\n"
            + json.dumps({
                "event": "done", "task_id": DEP, "epoch": 1,
                "verdict": "pass", "acceptance_ok": True,
            }) + "\n"
            + json.dumps({"event": "blocked", "task_id": NEXT, "depends_on": [DEP]}) + "\n",
            encoding="utf-8",
        )
        self.allowed(Ledger(self.path))  # 正对照：纯旧账按迁移放行
        Ledger(self.path).append("note", TASK, text="unrelated")
        receipts, state = Ledger(self.path)._load_receipts()
        self.assertEqual(state, ReceiptState.OK)
        marker = [r for r in receipts if r.get("event") == ReceiptState.MIGRATION_EVENT]
        self.assertEqual(len(marker), 1, "迁移界线必须显式记录在收据域")
        self.assertEqual(marker[0]["legacy_event_count"], 3)
        snap = DecisionSnapshot(Ledger(self.path))
        self.assertEqual(snap.migration_boundary, 3)
        self.assertTrue(snap.terminal_is_proven(DEP, "done"))
        self.allowed(Ledger(self.path))  # 正对照：新代 note 后旧账仍可用

    def test_short_cancel_and_lost_renewal_proof_block_release_points(self) -> None:
        """§3.3：短取消 / 续租收据丢失都进可恢复证明，三处一致拒绝。"""
        led = self._proven_pass()
        self.allowed()  # 正对照
        # 15 字节短写取消：开尾被严格读跳过，但收据是未证的 written_pending。
        op_id = led.record_write_intent(DEP, "cancelled", {"epoch": 1})
        self.assertIsNotNone(op_id)
        led.record_write_outcome(
            op_id, DEP, "cancelled", {"epoch": 1}, WriteOutcome.WRITTEN_PENDING
        )
        with open(self.path, "ab") as handle:
            handle.write(b'{"event":"cance')
        snap = DecisionSnapshot(Ledger(self.path))
        self.assertTrue(snap.has_unproven_operation(DEP))
        self.assertTrue(snap.terminal_is_proven(DEP, "done"))
        self.blocked(Ledger(self.path))  # 门不再只查未证 done
        # 单造 persisted 收据而没有主账事件，并非合法重试，仍不得放行。
        new_op = led.record_write_intent(DEP, "cancelled", {"epoch": 1})
        led.record_write_outcome(
            new_op, DEP, "cancelled", {"epoch": 1}, WriteOutcome.PERSISTED
        )
        self.blocked(Ledger(self.path))
        led.append("cancelled", DEP, epoch=1)
        self.assertEqual(Ledger(self.path).state_of(DEP)["status"], "cancelled")
        self.assertTrue(Ledger(self.path).write_is_proven(DEP, "cancelled", None, 1))
        self.blocked(Ledger(self.path))

    def test_lost_renewal_receipt_does_not_keep_commit_authority(self) -> None:
        """§3.3：续租事件可见但收据丢失，新实例提交权不得沿用。"""
        dispatcher = self.dispatcher()
        led = dispatcher.ledger
        led.append("attempt", TASK, attempt_id="att1", epoch=1)
        led.append("running", TASK, attempt_id="att1", epoch=1, lease_s=900)
        granted, reason = dispatcher._commit_admission(TASK, "att1", 1, utcnow())
        self.assertEqual((granted, reason), (True, "ok"), "正对照：有效租约确实可提交")
        led.append("heartbeat", TASK, attempt_id="att1", epoch=1, lease_s=900)
        receipts, state = led._load_receipts()
        self.assertEqual(state, ReceiptState.OK)
        kept = [r for r in receipts if r.get("event") != "heartbeat"]
        led._write_receipts(kept)  # 模拟续租收据丢失（锚点同步写回）
        fresh = self.dispatcher(Ledger(self.path))
        snap = DecisionSnapshot(fresh.ledger)
        self.assertTrue(snap.has_unproven_operation(TASK))
        granted, reason = fresh._commit_admission(TASK, "att1", 1, utcnow())
        self.assertFalse(granted)
        self.assertIn(reason, ("unknown_state", "unproven_lease_operation"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
