"""R20-FIX（R19-EVAL §6 第 1 条）—— 封住无锁截尾与修账结果不确定。

硬验收：

* 锁创建/打开/加锁失败**触账前拒绝**（旧版 yield 无锁继续，慢写者用
  过期 head_len 截掉另一写者已成功返回的记录）；
* 读写共用字节行界与分类器，歧义/解析超限**保留并挂起**；
* 旁车持久化后同步父目录，区分未写 / 已写待核实 / 已持久化；
* 双写者确定性交错、真多进程、旁车次数、补 LF / 截尾 / 追加 / 解锁
  各失败点；
* §4「恢复仍可在读错后签绿」原例（R21-FIX 已修：authority 读错挂起，
  不再当不存在签绿）。

只用临时目录，生产账本与 FOREMAN_HOME 从不被触碰。
"""

from __future__ import annotations

import json
import multiprocessing
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.ledger import Ledger, LedgerRepairError, LedgerUnreadable, WriteOutcome  # noqa: E402
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.runner import Dispatcher  # noqa: E402

TASK = "T-20261221-9744"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def _line(self, event: str, **fields: object) -> str:
        record = {"event": event, "task_id": TASK}
        record.update(fields)
        return json.dumps(record) + "\n"

    def _seed(self, *lines: str) -> None:
        self.path.write_text("".join(lines), encoding="utf-8")


class LockFailureRefusalTests(_Base):
    """锁创建/打开/加锁失败一律在触账前拒绝。"""

    def test_lock_path_is_directory_refuses_before_touching_ledger(self) -> None:
        """R19 在 open 失败时 yield 无锁继续 —— 必须改成拒绝。"""
        self._seed(self._line("attempt"))
        self.ledger._lock_path().mkdir()
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("done", TASK, verdict="pass")
        self.assertEqual(self.path.read_bytes(), before, "触账前拒绝，账本一字未改")
        self.assertEqual([e.get("event") for e in self.ledger.events()], ["attempt"])
        self.assertFalse(self.ledger.quarantine_path().exists())

    def test_lock_ex_failure_refuses_before_touching_ledger(self) -> None:
        """仅 LOCK_EX 失败也必须拒绝，不能退化成无锁写。"""
        self._seed(self._line("attempt"))
        before = self.path.read_bytes()

        def flaky(*args: object) -> None:
            import fcntl as _fcntl

            if args[1] == _fcntl.LOCK_EX:
                raise OSError("LOCK_EX failed")

        with mock.patch("foreman_plane.ledger.fcntl.flock", side_effect=flaky):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", TASK, verdict="pass")
        self.assertEqual(self.path.read_bytes(), before)

    def test_unlock_failure_does_not_turn_committed_append_into_error(self) -> None:
        """解锁失败不得把已提交的 append 变成调用方可见错误。"""
        import fcntl as _fcntl

        real = _fcntl.flock

        def flaky(fd: int, op: int) -> None:
            if op == _fcntl.LOCK_UN:
                raise OSError("LOCK_UN failed")
            return real(fd, op)

        with mock.patch("foreman_plane.ledger.fcntl.flock", side_effect=flaky):
            self.ledger.append("done", TASK, verdict="pass")
        self.assertEqual(
            [e.get("event") for e in self.ledger.read_strict()], ["done"]
        )
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.PERSISTED)


class SharedClassificationTests(_Base):
    """读写共用行界与分类器；歧义 / 解析超限保留并挂起。"""

    def test_cr_separator_tail_is_preserved_and_append_refused(self) -> None:
        """读侧承认的标记 + CR + 截断对象：不得整段隔离。"""
        marker = json.dumps({"event": "final_unproven", "task_id": TASK, "final": "/x/a.md"})
        self._seed(self._line("attempt"), marker + "\r" + '{"event":"final_unproven"')
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("note", TASK, text="unrelated")
        self.assertEqual(self.path.read_bytes(), before, "歧义尾必须原样保留")
        self.assertFalse(self.ledger.quarantine_path().exists())
        with self.assertRaises(LedgerUnreadable):
            self.ledger.read_strict()

    def test_deep_tail_is_preserved_not_crashed(self) -> None:
        """1200 个未闭合 '['：保留并挂起，不抛原始 RecursionError。"""
        self._seed(self._line("attempt"), "[" * 1200)
        before = self.path.read_bytes()
        with self.assertRaises(LedgerRepairError):
            self.ledger.append("running", TASK)
        self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaises(LedgerUnreadable):
            self.ledger.read_strict()


class WriteOutcomeTests(_Base):
    """补 LF / 截尾 / 追加 / 旁车各失败点，三态可区分。"""

    def _fsync_raiser(self, fail_on: int):
        real = __import__("os").fsync
        calls = {"n": 0}

        def fsync(fd: int) -> None:
            calls["n"] += 1
            if calls["n"] == fail_on:
                raise OSError("fsync boom")
            return real(fd)

        return fsync, calls

    def test_restore_lf_fsync_failure_is_pending_verify(self) -> None:
        marker = json.dumps({"event": "final_unproven", "task_id": TASK})
        self._seed(self._line("attempt"), marker)
        fsync, calls = self._fsync_raiser(1)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("running", TASK)
        self.assertGreaterEqual(calls["n"], 1)
        self.assertTrue(self.path.read_bytes().endswith(b"\n"), "LF 已可见")
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        self.assertNotIn("running", [e.get("event") for e in self.ledger.events()])

    def test_truncate_fsync_failure_is_pending_verify(self) -> None:
        bad = '{"event":"final_unproven"'
        self._seed(self._line("attempt"), bad)
        # fsync 顺序：旁车文件(1) -> 旁车目录(2) -> 主账截尾(3)
        fsync, calls = self._fsync_raiser(3)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("running", TASK)
        self.assertEqual(calls["n"], 3)
        self.assertNotIn(bad.encode("utf-8"), self.path.read_bytes(), "坏尾已不在主账")
        self.assertIn(bad, self.ledger.quarantine_path().read_bytes().decode("utf-8"))
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        self.assertNotIn("running", [e.get("event") for e in self.ledger.events()])

    def test_append_fsync_failure_is_pending_verify_not_plain_oserror(self) -> None:
        self._seed(self._line("attempt"))
        fsync, calls = self._fsync_raiser(1)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("done", TASK, verdict="pass")
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.WRITTEN_PENDING)
        self.assertIn(b'"done"', self.path.read_bytes(), "字节已可见但未证明持久化")

    def test_quarantine_fsync_failure_keeps_ledger_unchanged(self) -> None:
        bad = '{"event":"final_unproven"'
        self._seed(self._line("attempt"), bad)
        before = self.path.read_bytes()
        fsync, calls = self._fsync_raiser(1)
        with mock.patch("foreman_plane.ledger.os.fsync", side_effect=fsync):
            with self.assertRaises(LedgerRepairError):
                self.ledger.append("running", TASK)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(self.path.read_bytes(), before, "旁车未持久化就不截尾")

    def test_success_is_persisted(self) -> None:
        self.ledger.append("attempt", TASK)
        self.assertEqual(self.ledger.last_write_outcome, WriteOutcome.PERSISTED)


class DeterministicInterleaveTests(_Base):
    """双写者确定性交错：第二个写者必须等第一个出临界区。"""

    def test_second_writer_blocks_until_first_leaves_critical_section(self) -> None:
        original = Ledger._isolate_open_tail
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = {"n": 0}

        def wrapped(self_ledger: Ledger) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("release timeout")
            return original(self_ledger)

        self._seed(self._line("attempt"))
        before = self.path.read_bytes()
        results: list[BaseException | None] = [None, None]

        def writer(index: int) -> None:
            try:
                Ledger(self.path).append("checkpoint", TASK, seq=index)
            except BaseException as exc:  # pragma: no cover
                results[index] = exc

        with mock.patch.object(Ledger, "_isolate_open_tail", wrapped):
            first = threading.Thread(target=writer, args=(0,))
            first.start()
            self.assertTrue(entered.wait(5), "第一个写者未进入临界区")
            second = threading.Thread(target=writer, args=(1,))
            second.start()
            time.sleep(0.15)
            self.assertEqual(self.path.read_bytes(), before, "第二个写者不得在锁内写")
            release.set()
            first.join(10)
            second.join(10)

        self.assertEqual(results, [None, None])
        events = self.ledger.read_strict()
        self.assertEqual(
            sorted(e["detail"]["seq"] for e in events if e.get("event") == "checkpoint"),
            [0, 1],
        )


def _mp_worker(path: str, start: "multiprocessing.Event", base: int, count: int) -> None:
    ledger = Ledger(Path(path))
    start.wait(30)
    for index in range(count):
        ledger.append("checkpoint", TASK, seq=base + index)


class MultiProcessTests(_Base):
    """真多进程 + 旁车次数。"""

    def test_multi_process_appends_and_sidecar_exactly_once(self) -> None:
        ctx = multiprocessing.get_context("fork")
        bad = '{"event":"final_unproven"'
        self._seed(self._line("attempt"), bad)
        start = ctx.Event()
        procs = []
        workers, each = 4, 5
        for i in range(workers):
            proc = ctx.Process(
                target=_mp_worker, args=(str(self.path), start, i * each, each)
            )
            proc.start()
            procs.append(proc)
        start.set()
        for proc in procs:
            proc.join(40)
            if proc.is_alive():  # pragma: no cover
                proc.terminate()
                proc.join()
        self.assertTrue(
            all(p.exitcode == 0 for p in procs),
            f"子进程退出码 {[p.exitcode for p in procs]}",
        )
        events = self.ledger.read_strict()
        kinds = [e.get("event") for e in events]
        self.assertEqual(kinds.count("checkpoint"), workers * each)
        self.assertEqual(
            sorted(e["detail"]["seq"] for e in events if e.get("event") == "checkpoint"),
            list(range(workers * each)),
        )
        quarantine = self.ledger.quarantine_path().read_text(encoding="utf-8")
        self.assertEqual(quarantine.count(bad), 1, "旁车里坏尾精确一份")


class _Body:
    def run(self, task, **kwargs):  # pragma: no cover
        from foreman_plane.runner import RunResult

        return RunResult(exit_code=0, stdout="", stderr="")


class RecoveryReadErrorTests(unittest.TestCase):
    """§4 原例：恢复仍可在读错后签绿 —— 钉住为已知缺口（§6 第 2 条）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.config = load_config(
            {
                "FOREMAN_HOME": str(self.home),
                "FOREMAN_LEASE": "900",
                "FOREMAN_HEARTBEAT_S": "5",
            }
        )
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": '"python" -c "pass" {task}'}}}),
            encoding="utf-8",
        )
        self.dispatcher = Dispatcher(self.config, runner=_Body())

    # R21-FIX：§4/§5 原例已修 —— authority 读错挂起而非当不存在签绿。
    def test_unreadable_authority_must_not_sign_green(self) -> None:
        """authority 文件读错应挂起，不得当成不存在后补登、消标、签绿。"""
        dispatcher = self.dispatcher
        dispatcher._write_pending_closure(
            TASK,
            "att1",
            1,
            "new-commit",
            {"files": {}, "dirs": {}},
            manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )
        authority = dispatcher._authority_path(TASK)
        authority.parent.mkdir(parents=True, exist_ok=True)
        authority.write_text(json.dumps({"commit_id": "old-commit"}), encoding="utf-8")

        real_read_text = Path.read_text
        state = {"fail": True}

        def flaky(self_path: Path, *args: object, **kwargs: object) -> str:
            if self_path == authority and state["fail"]:
                state["fail"] = False
                raise OSError("one-shot authority read failure")
            return real_read_text(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", flaky):
            dispatcher._replay_pending_closures(TASK)

        # 期望：pending 保留、没有新的 done/pass 签绿。
        self.assertTrue(dispatcher._pending_closure_path(TASK).exists())
        greens = [
            e
            for e in dispatcher.ledger.events(TASK)
            if e.get("event") == "done" and e.get("acceptance_ok") is True
        ]
        self.assertEqual(greens, [], "读错后不得签绿")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
