"""R21-FIX（R20-EVAL §7 第 1 条）—— 把修账结果接到所有放行点。

硬验收（全部只用临时目录，不触碰生产账本）：

* §3 —— 一次解析同时给读写返回记录与分类，区分语法错、资源超限、
  字符串内容：NBSP、整数上限、CR 取消、合法字符边缘（U+2028 / 4096 个
  ``[`` 在字符串内）。读写两侧分类一致，歧义/超限保留并挂起。
* §3 新回归 —— 严格决策覆盖状态、依赖和 ready：宽松读漏掉的取消不得
  让待核实 pass 放行依赖、不得把后继放进 ready。
* §4 —— 按操作 ID / 写入阶段记录可恢复结果：部分写保守按待核实，
  待核实的 pass 不放行依赖；持久化后放行。

其中 §4/§5 的 authority 读错覆盖回执原例已修在 R20 测试文件里，并撤掉
``expectedFailure``；回归 B 属 §7 第 2 条，本轮不做，仍挂起。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.ledger import (  # noqa: E402
    Ledger,
    LedgerRepairError,
    LedgerUnreadable,
    WriteOutcome,
)
from foreman_plane.runner import Dispatcher  # noqa: E402

DEP = "T-DEP"
NEXT = "T-NEXT"
TASK = "T-20261221-9746"


def _line(event: str, task_id: str, **fields: object) -> str:
    record = {"event": event, "task_id": task_id}
    record.update(fields)
    return json.dumps(record) + "\n"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)


class UnifiedParseTests(_Base):
    """§3：读写共用一次解析，分类一致。"""

    def test_nbsp_tail_is_ambiguous_and_preserved_not_swallowed(self) -> None:
        """完整标记 + NBSP（非 JSON 空白）：读方不得 strip 后承认、写方不得隔离。"""
        mark = json.dumps({"event": "final_unproven", "task_id": TASK, "final": "/x/a.md"})
        tail = mark + "\xa0"
        self.path.write_text(_line("attempt", TASK) + tail, encoding="utf-8")
        # 读写两侧必须给出同一份分类。
        self.assertEqual(self.ledger._classify_bytes(tail.encode("utf-8"))[0], "ambiguous")
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("note", TASK, text="unrelated")
        self.assertEqual(self.path.read_bytes(), before, "歧义尾原样保留")
        self.assertFalse(self.ledger.quarantine_path().exists())
        with self.assertRaises(LedgerUnreadable):
            self.ledger.read_strict()

    def test_integer_overlimit_is_overlimit_not_syntax(self) -> None:
        """5000 位整数触发 Python 转换上限：资源超限，保留并挂起。"""
        tail = '{"x":' + "9" * 5000 + "}"
        self.path.write_text(_line("attempt", TASK) + tail, encoding="utf-8")
        self.assertEqual(self.ledger._classify_bytes(tail.encode("utf-8"))[0], "overlimit")
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("running", TASK)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.ledger.quarantine_path().exists())
        with self.assertRaises(LedgerUnreadable):
            self.ledger.read_strict()

    def test_cr_cancel_tail_is_ambiguous_and_preserved(self) -> None:
        """完整取消 + CR + 截断对象：不得被宽松读合成一条坏行吞掉。"""
        cancelled = json.dumps({"event": "cancelled", "task_id": DEP, "epoch": 1})
        tail = cancelled + "\r" + '{"event":"final_unproven"'
        self.path.write_text(_line("attempt", TASK) + tail, encoding="utf-8")
        self.assertEqual(self.ledger._classify_bytes(tail.encode("utf-8"))[0], "ambiguous")
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("note", TASK, text="x")
        self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaises(LedgerUnreadable):
            self.ledger.read_strict()

    def test_legal_string_content_is_complete(self) -> None:
        """字符串内的 U+2028 与 4096 个 ``[`` 不是行界/超限，应完整读回。"""
        for notes in ("a\u2028b", "[" * 4096):
            with self.subTest(notes=notes[:8]):
                path = Path(self._tmp.name) / ("legal-%d.jsonl" % len(notes))
                ledger = Ledger(path)
                mark = json.dumps({"event": "final_unproven", "task_id": TASK, "notes": notes})
                path.write_text(mark, encoding="utf-8")  # 仅缺 LF
                self.assertEqual(ledger._classify_bytes(mark.encode("utf-8"))[0], "complete")
                ledger.append("note", TASK, text="after")
                events = ledger.read_strict()
                self.assertTrue(any(e.get("event") == "final_unproven" for e in events))
                self.assertTrue(any(e.get("event") == "note" for e in events))
                self.assertEqual(ledger.last_write_outcome, WriteOutcome.PERSISTED)


class StrictDecisionTests(_Base):
    """§3 新回归：严格决策覆盖状态、依赖和 ready。"""

    def _dispatcher(self) -> Dispatcher:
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
        return Dispatcher(config, runner=object())

    def test_cr_cancel_does_not_release_dependency_or_ready(self) -> None:
        """宽松读漏掉的取消，不得让依赖翻绿、不得把后继放进 ready。"""
        cancelled = json.dumps({"event": "cancelled", "task_id": DEP, "epoch": 1})
        self.path.write_text(
            _line("attempt", DEP, epoch=1)
            + _line("done", DEP, verdict="pass", acceptance_ok=True, epoch=1)
            + _line("blocked", NEXT, depends_on=[DEP])
            + cancelled
            + "\r"
            + '{"event":"final_unproven"',
            encoding="utf-8",
        )
        # 宽松读（缺陷旧行为）会丢掉取消 → 这里用严格决策验证已堵。
        self.assertFalse(self.ledger.is_dependency_satisfied(DEP, strict=True))
        dispatcher = self._dispatcher()
        self.assertEqual(dispatcher.ready_tasks(), [])

    def test_pending_pass_does_not_release_dependency(self) -> None:
        """已写待核实的 done/pass 不放行依赖；持久化后才放行。"""
        self.path.write_text(_line("attempt", DEP), encoding="utf-8")
        real_fsync = __import__("os").fsync

        def fail_once(fd: int) -> None:
            raise OSError("fsync boom")

        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fail_once):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", DEP, verdict="pass", acceptance_ok=True)
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        self.assertIn(b'"done"', self.path.read_bytes(), "字节可见但未证明持久化")
        self.assertFalse(self.ledger.is_dependency_satisfied(DEP), "待核实不得放行")

        # 同一次成功持久化后清除待核实，依赖才放行。
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=real_fsync):
            self.ledger.append("done", DEP, verdict="pass", acceptance_ok=True)
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.PERSISTED)
        self.assertTrue(self.ledger.is_dependency_satisfied(DEP))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
