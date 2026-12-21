"""R17-FIX — 读账本时必须区分「空 / 损坏 / 读不了」(R16-EVAL §4.1).

旧的读取器把每一次读失败都吞掉并返回 ``[]``：读不了的账本和**空**账本
长得一模一样。上游把「哪些字节已经被证明」折叠成状态时，看到的是
「没有历史」，于是把在线字节当成全新的基线 —— 没被证明过的字节被签收，
整批放行。

严格读取器在**读边界**上把这三种状态分开：

* **空**（文件不存在）→ ``[]``，永远不是错误；
* **读不了**（``OSError`` / UTF-8 解码失败）→ :class:`LedgerUnreadable`，
  ``reason == "unreadable"``；
* **损坏**（某一行不是合法 JSON，或不是 JSON 对象）→ :class:`LedgerUnreadable`，
  ``reason == "corrupt"``。

唯一仍然宽容的情况：文件**没有以换行结尾**时的最后一行 —— 那是写到一半
就崩了的尾巴，和宽容模式一样跳过。

宽容模式（默认）保持原样：读失败 → ``[]``，坏行跳过。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from foreman_plane.ledger import Ledger, LedgerUnreadable


class StrictLedgerReaderTests(unittest.TestCase):
    """读边界上的三态分离。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    # -- helpers -------------------------------------------------------
    def _ledger(self, name: str = "ledger.jsonl") -> Ledger:
        return Ledger(self.tmp / name)

    def _write(self, text: str, name: str = "ledger.jsonl") -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    @staticmethod
    def _record(task_id: str = "T-1", event: str = "dispatch") -> str:
        return json.dumps({"ts": "2026-12-21T00:00:00+00:00", "event": event, "task_id": task_id})

    # -- empty ---------------------------------------------------------
    def test_a_missing_ledger_is_empty_and_never_an_error(self) -> None:
        ledger = self._ledger("missing.jsonl")
        self.assertEqual(ledger.events(strict=True), [])
        self.assertEqual(ledger.read_strict(), [])
        # the lenient default keeps its behaviour
        self.assertEqual(ledger.events(), [])

    # -- unreadable ----------------------------------------------------
    def test_an_unreadable_ledger_raises_in_strict_mode(self) -> None:
        # a directory path: ``Path.read_text`` raises IsADirectoryError,
        # an OSError — reliable even when running as root.
        path = self.tmp / "a-directory"
        path.mkdir()
        ledger = Ledger(path)
        with self.assertRaises(LedgerUnreadable) as ctx:
            ledger.events(strict=True)
        self.assertEqual(ctx.exception.reason, "unreadable")
        self.assertEqual(str(ctx.exception.path), str(path))
        self.assertIn("unreadable", str(ctx.exception))
        # lenient: the failure is swallowed, an empty history is returned
        self.assertEqual(ledger.events(), [])
        with self.assertRaises(LedgerUnreadable):
            ledger.read_strict()

    def test_a_broken_utf8_byte_sequence_is_unreadable(self) -> None:
        path = self.tmp / "broken.jsonl"
        path.write_bytes(b'{"event": "dispatch", "task_id": "\xff\xfe"}\n')
        ledger = Ledger(path)
        with self.assertRaises(LedgerUnreadable) as ctx:
            ledger.events(strict=True)
        self.assertEqual(ctx.exception.reason, "unreadable")
        # lenient: the failure is swallowed
        self.assertEqual(ledger.events(), [])

    # -- corrupt -------------------------------------------------------
    def test_a_corrupt_line_raises_in_strict_mode(self) -> None:
        path = self._write(
            self._record() + "\n"
            + "{not json at all}\n"
            + self._record(event="running") + "\n"
        )
        ledger = Ledger(path)
        with self.assertRaises(LedgerUnreadable) as ctx:
            ledger.events(strict=True)
        self.assertEqual(ctx.exception.reason, "corrupt")
        self.assertIn("corrupt", str(ctx.exception))
        # lenient: the bad line is skipped, the valid events come through
        events = ledger.events()
        self.assertEqual([record["event"] for record in events], ["dispatch", "running"])

    def test_a_json_line_that_is_not_an_object_is_corrupt(self) -> None:
        path = self._write(self._record() + "\n" + "[1, 2, 3]\n" + self._record() + "\n")
        ledger = Ledger(path)
        with self.assertRaises(LedgerUnreadable) as ctx:
            ledger.events(strict=True)
        self.assertEqual(ctx.exception.reason, "corrupt")
        # lenient: skipped, the two valid events survive
        self.assertEqual(len(ledger.events()), 2)

    # -- half written tail ---------------------------------------------
    def test_a_half_written_final_line_stays_tolerated(self) -> None:
        # the file does not end with a newline -> the last line is a
        # half-written tail (a crash during the append)
        path = self._write(self._record() + "\n" + '{"ts": "2026-12-21T00:00:01+00:00", "even')
        ledger = Ledger(path)
        events = ledger.events(strict=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "dispatch")
        # the lenient reader agrees
        self.assertEqual(len(ledger.events()), 1)

    def test_a_terminated_bad_line_is_corrupt_even_at_the_end(self) -> None:
        # the bad line *is* terminated -> it is corruption, not a tail
        path = self._write(self._record() + "\n" + "{not json at all}\n")
        ledger = Ledger(path)
        with self.assertRaises(LedgerUnreadable) as ctx:
            ledger.events(strict=True)
        self.assertEqual(ctx.exception.reason, "corrupt")

    # -- order & filter -------------------------------------------------
    def test_the_events_keep_the_order_of_the_file(self) -> None:
        path = self._write(
            self._record(task_id="T-1", event="dispatch")
            + "\n"
            + self._record(task_id="T-2", event="running")
            + "\n"
            + self._record(task_id="T-1", event="done")
            + "\n"
        )
        ledger = Ledger(path)
        events = ledger.events(strict=True)
        self.assertEqual(
            [record["event"] for record in events], ["dispatch", "running", "done"]
        )
        # the task filter still works in strict mode
        filtered = ledger.events("T-1", strict=True)
        self.assertEqual([record["event"] for record in filtered], ["dispatch", "done"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
