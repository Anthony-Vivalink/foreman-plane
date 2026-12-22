"""R19-FIX (R18-EVAL §7 第 1 条 / §4.4) —— 已有 fail 的重放对照。

R18-EVAL §4.4 实测：合成 pending 存 pass 证据、同代已有 done/fail，令
首次查账的底层读抛一次 OSError，宽松读吞成空 → 两版都把 fail 重放成
pass（依赖 True）。本轮把这条闭合决策的读改成严格读：读错即挂起，不签绿。

只用临时目录，生产账本与 FOREMAN_HOME 从不被触碰。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.runner import Dispatcher  # noqa: E402

TASK = "T-20261221-9742"


class _Body:
    def run(self, task, **kwargs):  # pragma: no cover - 不会被真正调用
        from foreman_plane.runner import RunResult

        return RunResult(exit_code=0, stdout="", stderr="")


class ClosureReadErrorReplayTests(unittest.TestCase):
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

    def test_existing_fail_with_read_error_is_not_replayed_to_pass(self) -> None:
        """读错时同代已有的 fail 不得被重放成 pass。"""
        dispatcher = self.dispatcher
        ledger = dispatcher.ledger
        version = {"files": {}, "dirs": {}}
        commit = dispatcher._commit_id(TASK, "att1", 1, version)
        self.assertTrue(dispatcher._record_published_version(TASK, "att1", 1, version, commit)[0])
        # 同代已有 fail 终态。
        ledger.append(
            "done",
            TASK,
            verdict="fail",
            raw_verdict="fail",
            acceptance_ok=False, commit_id=commit,
            attempt_id="att1",
            epoch=1,
        )
        # pending 却存着 pass 证据（§4.4 的合成矛盾记录）。
        dispatcher._write_pending_closure(
            TASK,
            "att1",
            1,
            commit,
            {"files": {}, "dirs": {}},
            manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )

        original = ledger.read_view
        state = {"fail": True}

        def flaky(*args, **kwargs):
            if state["fail"]:
                state["fail"] = False
                raise OSError("one-shot read failure")
            return original(*args, **kwargs)

        ledger.read_view = flaky  # type: ignore[method-assign]
        dispatcher._replay_pending_closures(TASK)

        # 没有写出新的 pass 终态：唯一的 done 仍是原来的 fail。
        self.assertFalse(state["fail"])
        dones = [e for e in ledger.events(TASK) if e.get("event") == "done"]
        self.assertEqual(len(dones), 1)
        self.assertEqual(dones[0].get("raw_verdict"), "fail")
        self.assertFalse(dones[0].get("acceptance_ok"))
        # pending 记录被挂起保留，没有清掉（等下一次重放）。
        self.assertTrue(dispatcher._pending_closure_path(TASK).exists())

    def test_existing_fail_without_read_error_still_suspends(self) -> None:
        """对照：同代已有 done/fail 时，正常重放也不会另写 pass。"""
        dispatcher = self.dispatcher
        ledger = dispatcher.ledger
        version = {"files": {}, "dirs": {}}
        commit = dispatcher._commit_id(TASK, "att1", 1, version)
        self.assertTrue(dispatcher._record_published_version(TASK, "att1", 1, version, commit)[0])
        ledger.append(
            "done",
            TASK,
            verdict="fail",
            raw_verdict="fail",
            acceptance_ok=False, commit_id=commit,
            attempt_id="att1",
            epoch=1,
        )
        dispatcher._write_pending_closure(
            TASK,
            "att1",
            1,
            commit,
            {"files": {}, "dirs": {}},
            manifest={},
            evidence={"raw_verdict": "pass", "acceptance_ok": True},
        )
        dispatcher._replay_pending_closures(TASK)
        dones = [e for e in ledger.events(TASK) if e.get("event") == "done"]
        self.assertTrue(all(not e.get("acceptance_ok") for e in dones))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
