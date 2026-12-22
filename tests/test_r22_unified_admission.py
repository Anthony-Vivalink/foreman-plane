"""R22-FIX（R21-EVAL §7 第 1 条）—— 统一放行点与可恢复写入收据的硬验收。

全部只用临时目录与合成账本，不触碰生产账本与 FOREMAN_HOME。

覆盖：
* 同账正负对照：同一账本上 gate 先放行、追加歧义尾后不放行；
* 真实 U+2028（ensure_ascii=False，原始分隔字符）、合法长行、合法长取消；
* 待核实 pass 的依赖放行对照（依赖 / gate / ready 三处一致）；
* 重复恢复：未证明 fsync 的终态写不得清 pending，证明后才清；
* §5 authority 错误类型（null / []）与非法 UTF-8 读错原例一律挂起。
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
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.gate import evaluate_gate  # noqa: E402
from foreman_plane.ledger import (  # noqa: E402
    DecisionSnapshot,
    Ledger,
    LedgerRepairError,
    WriteOutcome,
)
from foreman_plane.runner import Dispatcher  # noqa: E402

# R22-FIX: 合成卡也要用契约合法的任务号（TASK_ID_RE = T-\d{8}-\d{2,}），
# 否则 parse_task_card 解析不出 task_id，evaluate_gate 在 "task_id_missing"
# 就返回，根本到不了依赖判决分支 —— 同账正负对照会退化成假阴性。
DEP = "T-20261221-01"
NEXT = "T-20261221-02"
TASK = "T-20261221-9748"


def _line(event: str, task_id: str, **fields: object) -> str:
    record = {"event": event, "task_id": task_id}
    record.update(fields)
    return json.dumps(record, ensure_ascii=False) + "\n"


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
            {
                "FOREMAN_HOME": str(home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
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


class GateSnapshotTests(_Base):
    def test_gate_same_ledger_positive_negative(self) -> None:
        """同账正负对照：先放行；同一账本追加歧义开尾后 gate 不放行。"""
        self.path.write_text(
            _line("attempt", DEP, epoch=1)
            + _line("done", DEP, verdict="pass", acceptance_ok=True, epoch=1)
            + _line("blocked", NEXT, depends_on=[DEP]),
            encoding="utf-8",
        )
        # 正：上游 pass 且账本干净 → gate 放行。
        self.assertTrue(evaluate_gate(self.card(), self.ledger).allowed)

        # 负：同一账本追加“合法取消 + CR + 截断对象”歧义开尾（无 LF）。
        cancelled = json.dumps(
            {"event": "cancelled", "task_id": DEP, "epoch": 1}, ensure_ascii=False
        )
        with open(self.path, "ab") as handle:
            handle.write((cancelled + "\r" + '{"event":"final_unproven"').encode("utf-8"))

        decision = evaluate_gate(self.card(), self.ledger)
        self.assertFalse(decision.allowed, "实际依赖门必须走严格判决快照")
        # 同一账本上 ready / 依赖也必须一致不放行。
        self.assertFalse(self.ledger.is_dependency_satisfied(DEP, strict=True))
        self.assertEqual(self.dispatcher().ready_tasks(), [])

    def test_compound_cr_ambiguity_is_preserved_not_quarantined(self) -> None:
        """复合 CR 歧义（对象内 CR 空白 + 对象后 CR + {）保留挂起，不隔离。"""
        cancelled = json.dumps({"event": "cancelled", "task_id": DEP, "epoch": 1})
        # 首个冒号后插入 JSON 允许的 CR 空白，再接 CR + 截断对象。
        tail = cancelled.replace(":", ":\r", 1) + "\r{"
        with open(self.path, "wb") as handle:
            handle.write((_line("attempt", DEP) + tail).encode("utf-8"))
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("note", DEP, text="x")
        self.assertEqual(self.path.read_bytes(), before, "歧义尾原样保留")
        self.assertFalse(self.ledger.quarantine_path().exists())


class LongLineTests(_Base):
    def test_real_u2028_in_string_is_complete(self) -> None:
        """真实 U+2028（未转义）在字符串内不是行界，严格读完整可见。"""
        notes = "a\u2028b"
        mark = json.dumps(
            {"event": "final_unproven", "task_id": TASK, "notes": notes},
            ensure_ascii=False,
        )
        self.assertIn("\u2028", mark, "必须是原始分隔字符而非 \\u2028 转义")
        self.path.write_text(mark + "\n", encoding="utf-8")
        events = self.ledger.read_strict()
        self.assertTrue(any(e.get("event") == "final_unproven" for e in events))
        self.assertEqual(events[0].get("notes"), notes)

    def test_legal_long_line_and_long_cancel_are_read_back(self) -> None:
        """525000 字符的合法长取消是合法行，必须读回为 cancelled 且 gate 拒绝。"""
        path = Path(self._tmp.name) / "long.jsonl"
        ledger = Ledger(path)
        ledger.append("dispatch", DEP, epoch=1)
        ledger.append("done", DEP, verdict="pass", acceptance_ok=True, epoch=1)
        # 与本版自己写出的合法长行一致：reason 同时进顶层与 detail。
        ledger.append("cancelled", DEP, reason="x" * 525000)
        self.assertEqual(ledger.states(strict=True)[DEP]["status"], "cancelled")
        self.assertFalse(evaluate_gate(self.card(), ledger).allowed)
        self.assertFalse(ledger.is_dependency_satisfied(DEP, strict=True))


class PendingPassTests(_Base):
    def test_pending_pass_blocks_dependency_gate_and_ready(self) -> None:
        """待核实 pass：依赖 / gate / ready 三处一致不放行；持久化后一致放行。"""
        self.path.write_text(
            _line("attempt", DEP, epoch=1)
            + _line("blocked", NEXT, depends_on=[DEP]),
            encoding="utf-8",
        )
        real_fsync = os.fsync

        def fail_once(fd: int) -> None:
            raise OSError("fsync boom")

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fail_once):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append(
                    "done", DEP, verdict="pass", acceptance_ok=True, epoch=1
                )
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        self.assertFalse(self.ledger.is_dependency_satisfied(DEP))
        self.assertFalse(evaluate_gate(self.card(), self.ledger).allowed)
        self.assertEqual(self.dispatcher().ready_tasks(), [])

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=real_fsync):
            self.ledger.append(
                "done", DEP, verdict="pass", acceptance_ok=True, epoch=1
            )
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.PERSISTED)
        self.assertTrue(self.ledger.is_dependency_satisfied(DEP))
        self.assertTrue(evaluate_gate(self.card(), self.ledger).allowed)
        self.assertTrue(self.dispatcher().ready_tasks())


class CrossInstanceReceiptTests(_Base):
    """§7 第 1 条硬验收补项：新进程对账与检查交错（R21-EVAL §4）。"""

    def test_new_instance_honours_persisted_pending_receipt(self) -> None:
        self.path.write_text(
            _line("attempt", DEP, epoch=1)
            + _line("blocked", NEXT, depends_on=[DEP]),
            encoding="utf-8",
        )
        real_fsync = os.fsync

        def fail_once(fd: int) -> None:
            raise OSError("fsync boom")

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fail_once):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append(
                    "done", DEP, verdict="pass", acceptance_ok=True, epoch=1
                )
        # 新实例（等价新进程）读同账：字节可见的 done/pass 不得盖掉未证明收据。
        fresh = Ledger(self.path)
        self.assertFalse(fresh.write_is_proven(DEP, "done", None, 1))
        self.assertFalse(fresh.is_dependency_satisfied(DEP))
        self.assertFalse(evaluate_gate(self.card(), fresh).allowed)
        self.assertEqual(self.dispatcher(fresh).ready_tasks(), [])

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=real_fsync):
            fresh.append("done", DEP, verdict="pass", acceptance_ok=True, epoch=1)
        self.assertTrue(fresh.write_is_proven(DEP, "done", None, 1))
        self.assertTrue(fresh.is_dependency_satisfied(DEP))
        self.assertTrue(evaluate_gate(self.card(), fresh).allowed)
        self.assertTrue(self.dispatcher(fresh).ready_tasks())

    def test_interleaved_pending_write_cannot_open_decision_window(self) -> None:
        """读事件后、冻结未证明集合前插入失败的终态写，快照仍须挂起。"""
        self.path.write_text(_line("attempt", DEP, epoch=1), encoding="utf-8")
        original_fold = self.ledger._fold
        injected: list[bool] = []

        def fold_then_append(events):
            folded = original_fold(events)
            if not injected:
                injected.append(True)

                def fail_once(fd: int) -> None:
                    raise OSError("fsync boom")

                with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fail_once):
                    with self.assertRaises(LedgerRepairError):
                        self.ledger.append(
                            "done", DEP, verdict="pass", acceptance_ok=True, epoch=1
                        )
            return folded

        with mock.patch.object(self.ledger, "_fold", side_effect=fold_then_append):
            snapshot = DecisionSnapshot(self.ledger)
        self.assertTrue(snapshot.unverified_terminal(DEP, "done"))
        self.assertFalse(snapshot.is_dependency_satisfied(DEP))
        self.assertFalse(evaluate_gate(self.card(), self.ledger, snapshot=snapshot).allowed)


class ReplayVerificationTests(_Base):
    def test_replay_keeps_pending_until_terminal_write_is_proven(self) -> None:
        """重复恢复：未证明 fsync 的终态写不得清 pending；证明后才清。"""
        dispatcher = self.dispatcher()
        ledger = dispatcher.ledger
        ledger.append("dispatch", TASK, attempt_id="att1", epoch=1)
        version = {"files": {}, "dirs": {}}
        commit_id = dispatcher._commit_id(TASK, "att1", 1, version)
        self.assertTrue(dispatcher._record_published_version(TASK, "att1", 1, version, commit_id)[0])
        real_fsync = os.fsync

        def fail_once(fd: int) -> None:
            raise OSError("fsync boom")

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fail_once):
            with self.assertRaises(LedgerRepairError):
                ledger.append(
                    "done", TASK, verdict="pass", acceptance_ok=True,
                    attempt_id="att1", epoch=1, commit_id=commit_id,
                )
        dispatcher._write_pending_closure(
            TASK, "att1", 1, commit_id, version, manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )
        dispatcher._replay_pending_closures(TASK)
        self.assertTrue(
            dispatcher._pending_closure_path(TASK).exists(),
            "未证明持久化的终态写不得清 pending",
        )
        deferred = [
            e for e in ledger.events(TASK) if e.get("event") == "closure_deferred"
        ]
        self.assertTrue(
            any(e.get("reason") == "terminal_write_unverified" for e in deferred)
        )

        # 同一键成功持久化后，重放核实通过才清 pending。
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=real_fsync):
            ledger.append(
                "done", TASK, verdict="pass", acceptance_ok=True,
                attempt_id="att1", epoch=1, commit_id=commit_id,
            )
        dispatcher._replay_pending_closures(TASK)
        self.assertFalse(dispatcher._pending_closure_path(TASK).exists())

    def test_authority_wrong_type_and_invalid_utf8_are_deferred(self) -> None:
        """§5 原例：authority 为 [] 或非法 UTF-8 时都挂起，不重写、不签绿、不清 pending。"""
        for payload in ("[]", "null"):
            with self.subTest(payload=payload):
                dispatcher = self.dispatcher()
                dispatcher._write_pending_closure(
                    TASK, "att1", 1, "c1", {"files": {}, "dirs": {}}, manifest={},
                    evidence={"raw_verdict": "pass", "acceptance_ok": True},
                )
                authority = dispatcher._authority_path(TASK)
                authority.parent.mkdir(parents=True, exist_ok=True)
                authority.write_text(payload, encoding="utf-8")
                dispatcher._replay_pending_closures(TASK)
                self.assertTrue(dispatcher._pending_closure_path(TASK).exists())
                self.assertEqual(
                    [e for e in dispatcher.ledger.events(TASK) if e.get("event") == "done"],
                    [],
                )

        with self.subTest(payload="invalid-utf8"):
            dispatcher = self.dispatcher()
            dispatcher._write_pending_closure(
                TASK, "att1", 1, "c1", {"files": {}, "dirs": {}}, manifest={},
                evidence={"raw_verdict": "pass", "acceptance_ok": True},
            )
            authority = dispatcher._authority_path(TASK)
            authority.parent.mkdir(parents=True, exist_ok=True)
            authority.write_bytes(b"\xff\xfe")
            dispatcher._replay_pending_closures(TASK)
            self.assertTrue(dispatcher._pending_closure_path(TASK).exists())
            deferred = [
                e for e in dispatcher.ledger.events(TASK)
                if e.get("event") == "closure_deferred"
            ]
            self.assertEqual(
                deferred[-1].get("reason"), "authority_unreadable_at_recovery"
            )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
