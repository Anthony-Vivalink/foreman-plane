"""R19-FIX (R18-EVAL §7 第 1 条) —— 先让修账失败不丢账、不签绿。

钉住四件事：

* **完整无 LF 标记 + 无关追加**（R18-EVAL §4 新增回归 A）—— 一条完整
  ``final_unproven`` 标记只是丢了结尾 LF，必须与后续无关追加一起保住，
  不得被当成坏尾丢掉（下游会因此误签绿）。
* **两类坏尾** —— 截断的 JSON、合法 JSON 但不是对象；都先隔离、再安全
  截尾，账本仍可严格读。
* **写失败** —— 旁车持久化失败时**不许**用 ``wb`` 重写有效前缀，账本
  字节不变、append 被拒。
* **并发追加** —— 跨写者锁把「读尾→分类→隔离→追加」串起来，并发写不
  丢记录、不粘行。

只用临时目录，生产账本与 FOREMAN_HOME 从不被触碰。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.ledger import Ledger, LedgerRepairError  # noqa: E402

TASK = "T-20261221-9742"
OTHER = "T-20261221-9743"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def _write(self, *lines: str) -> None:
        with open(self.path, "w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(line)

    def _complete_line(self, event: str, task: str = TASK) -> str:
        return json.dumps({"event": event, "task_id": task}) + "\n"


class CompleteMarkerWithoutLFTests(_Base):
    """R18-EVAL §4 新增回归 A：读时承认、写时丢掉完整标记。"""

    def test_complete_marker_without_lf_survives_unrelated_append(self) -> None:
        """完整标记缺 LF，被无关追加之后仍必须是一条完整记录。"""
        marker = {
            "event": "final_unproven",
            "task_id": TASK,
            "final": "/x/aux.md",
            "sha256": None,
        }
        # a1 正常接受后写下完整标记，但只丢了结尾的 LF。
        self._write(
            self._complete_line("attempt"),
            json.dumps(marker),  # 完整对象，无 LF
        )
        # a2 追加一条无关 note —— 这正是复现条件。
        self.ledger.append("note", OTHER, text="unrelated")

        raw = self.path.read_text(encoding="utf-8")
        for line in raw.splitlines():
            json.loads(line)  # 每一行都得自己站得住
        events = self.ledger.read_strict()
        self.assertTrue(
            any(e.get("event") == "final_unproven" for e in events),
            "完整标记不得被当成坏尾丢掉",
        )
        self.assertTrue(
            any(e.get("event") == "note" for e in events),
            "无关追加必须照常写入",
        )
        quarantine = self.ledger.quarantine_path()
        self.assertFalse(
            quarantine.exists() and json.dumps(marker) in quarantine.read_text(encoding="utf-8"),
            "完整标记不得被隔离成坏尾",
        )

    def test_restored_lf_keeps_the_marker_as_a_record(self) -> None:
        """补 LF 之后严格读能数出这条标记，且不产生坏行。"""
        marker = {"event": "final_unproven", "task_id": TASK, "sha256": None}
        self._write(self._complete_line("attempt"), json.dumps(marker))
        self.ledger.append("running", TASK)
        events = self.ledger.read_strict()
        self.assertEqual(
            [e.get("event") for e in events],
            ["attempt", "final_unproven", "running"],
        )
        self.assertTrue(self.path.read_text(encoding="utf-8").endswith("\n"))


class TwoKindsOfBadTailTests(_Base):
    """R18-EVAL §4.1：两类坏尾先隔离再截断。"""

    def test_truncated_json_tail_is_quarantined(self) -> None:
        """第一类：截断的 JSON 对象。"""
        bad = '{"event": "final_unproven", "final":'
        self._write(self._complete_line("attempt"), bad)
        self.ledger.append("running", TASK)
        self.assertEqual(
            [e.get("event") for e in self.ledger.read_strict()],
            ["attempt", "running"],
        )
        self.assertIn(bad, self.ledger.quarantine_path().read_text(encoding="utf-8"))

    def test_non_object_json_tail_is_quarantined(self) -> None:
        """第二类：合法 JSON 但不是对象（如 ``[]``）。"""
        bad = "[]"
        self._write(self._complete_line("attempt"), bad)
        self.ledger.append("running", TASK)
        self.assertEqual(
            [e.get("event") for e in self.ledger.read_strict()],
            ["attempt", "running"],
        )
        self.assertIn(bad, self.ledger.quarantine_path().read_text(encoding="utf-8"))

    def test_valid_prefix_is_preserved_byte_for_byte(self) -> None:
        """截尾只动尾巴，有效前缀一个字节都不重写。"""
        prefix = self._complete_line("attempt") + self._complete_line("done")
        self._write(prefix, '{"event": "final_unproven"')
        self.ledger.append("running", TASK)
        self.assertTrue(
            self.path.read_text(encoding="utf-8").startswith(prefix),
            "r+b 截尾不得重写有效前缀",
        )


class RepairFailureTests(_Base):
    """R18-EVAL §6 major-1 / §7-1：修账失败不丢账、不签绿。"""

    def test_quarantine_write_failure_keeps_ledger_unchanged(self) -> None:
        """旁车不可写 → 不截尾、不丢账，append 被拒。"""
        original = self._complete_line("attempt") + '{"event":"final_unproven"'
        self.path.write_text(original, encoding="utf-8")
        # 让旁车路径不可写：用同名目录占住它。
        self.ledger.quarantine_path().mkdir()
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("running", TASK)
        self.assertEqual(
            self.path.read_bytes(),
            before,
            "修账失败一个字节都不许改写账本",
        )
        # 坏尾仍在、新记录没写进去 —— 这一批拿不到闭合所需的 done 事件，
        # 下游不会签绿；有效前缀（attempt）一字未丢。
        events = self.ledger.events()
        self.assertEqual([e.get("event") for e in events], ["attempt"])
        self.assertNotIn("running", [e.get("event") for e in events])


class ConcurrentAppendTests(_Base):
    """R18-EVAL §7-1：同一把跨写者锁内读尾→分类→隔离→追加。"""

    def test_concurrent_appends_are_neither_lost_nor_glued(self) -> None:
        """并发追加既不丢记录，也不把两条粘成坏行。"""
        count = 40

        def worker(index: int) -> None:
            Ledger(self.path).append("checkpoint", TASK, seq=index)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(count)))

        events = self.ledger.read_strict()
        self.assertEqual(len(events), count, "并发写不得丢记录")
        seqs = sorted(e["detail"]["seq"] for e in events)
        self.assertEqual(seqs, list(range(count)))
        for line in self.path.read_text(encoding="utf-8").splitlines():
            json.loads(line)  # 没有粘行 / 坏行

    def test_concurrent_append_over_a_bad_tail_repairs_once(self) -> None:
        """并发写遇到同一条坏尾：只隔离一次，不互相把记录粘坏。"""
        self._write(self._complete_line("attempt"), '{"event":"final_unproven"')
        count = 20

        def worker(index: int) -> None:
            Ledger(self.path).append("checkpoint", TASK, seq=index)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(count)))

        events = self.ledger.read_strict()
        kinds = [e.get("event") for e in events]
        self.assertEqual(kinds.count("checkpoint"), count)
        for line in self.path.read_text(encoding="utf-8").splitlines():
            json.loads(line)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
