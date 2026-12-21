"""R12-FIX (§5-1) — 隔离违规的可执行门禁：违规即拒收，不算已发布.

R11 的评审 §5 第 1 条要求「先修提交与隔离」。本轮把 §3 的隔离违规
（``isolation_violation``）从一个*记录*变成一个*判定*：

* 执行体越权写了 final 目标 → 这一批**不是**已发布版本：
  ``receipt["commit"]`` 是 ``rejected``，不是 ``published``；
* 不写 sidecar（没有可被冒认的已发布版本指针）；
* 不写 done 事件（不假 pass，也不把任务关掉）；
* 已经落到 final 的字节按 R7 语义**不动**（final 仍是控制端那份 GOOD），
  半发布的证据由**未提交**的 journal 留着，下一次被授权的尝试再条件恢复。

**R14-FIX-B（§5-1）的契约变更（2026-12-21）：**

「越权写」现在必须**有正证**才能指认执行体 —— 只有当 final 上的字节
就是这一代执行体自己产出的字节时，才算 ``isolation_violation``。没有
正证的差异（mtime 落在窗口内、时间戳被回拨、别的进程同时写）一律是
**冲突**：这一批被拒收，final **不被覆盖**，执行体**不被指控**。
R13-EVAL §3 B 实测：窗内写（不改时间戳）被旧逻辑判成 ``confirmed_violation``
并先覆盖再拒收 —— 那正是「用线索当作者」的错误。

因此本文件里与「STOLEN 覆盖 final」相关的断言按新契约改写：
STOLEN 不是执行体产出的字节，所以它留在 final 上（**不覆盖他人字节**），
这一批被拒收，而账本里记的是 ``unattributed_change``。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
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
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9722"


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
        self.final = self.production / "out.md"
        self.final.write_text("OLD\n", encoding="utf-8")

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


class IsolationViolationTests(_Case):
    """§5-1 — 越权写 → 拒收这一批。"""

    def _violating_receipt(self):
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        body.on_run = lambda: self.final.write_text("STOLEN\n", encoding="utf-8")
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        return dispatcher, receipt

    def test_the_violation_is_not_a_published_version(self) -> None:
        dispatcher, receipt = self._violating_receipt()
        self.assertTrue(receipt.get("direct_writes"), "the direct write is seen")
        self.assertEqual(
            receipt.get("commit"),
            "rejected",
            "a batch that bypassed the isolation is never a published version",
        )
        # R14-FIX-B (§5-1) — 没有正证就不指认执行体：final 上的字节不是
        # 这一代产出的字节，所以它既不是「违规」也不是「外部冲突」，
        # 而是一个**无法归因**的差异。
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        self.assertEqual(receipt.get("published"), [])
        self.assertFalse(receipt.get("ok"), "the attempt is not a pass")
        self.assertNotEqual(receipt.get("verdict"), "pass")

    def test_no_sidecar_is_written_for_the_refused_commit(self) -> None:
        dispatcher, _receipt = self._violating_receipt()
        authority = dispatcher._authority_path(TASK)
        self.assertFalse(
            authority.exists(),
            f"a refused commit must not leave a published-version pointer: {authority}",
        )

    def test_no_done_event_closes_the_refused_attempt(self) -> None:
        _dispatcher, receipt = self._violating_receipt()
        # R14-FIX-B (§5-1) — 没有正证就没有「违规」事件：不能因为时间戳
        # 落在窗口里就指控执行体（R13-EVAL §3 B 的实测反例）。
        self.assertEqual(
            self.events("isolation_violation"),
            [],
            "an unattributed change is never blamed on the execution body",
        )
        rejected = self.events("write_rejected")
        self.assertTrue(rejected, "the refusal is recorded")
        self.assertEqual(rejected[0].get("reason"), "unattributed_change")
        self.assertEqual(
            self.events("done"),
            [],
            "a refused commit never writes a done event (no false pass)",
        )
        self.assertNotEqual(receipt.get("verdict"), "pass")

    def test_the_published_bytes_are_not_rolled_back_by_the_refusal(self) -> None:
        _dispatcher, _receipt = self._violating_receipt()
        self.assertEqual(
            self.final.read_text(encoding="utf-8"),
            "STOLEN\n",
            "R14-FIX-B (§5-1) — 没有正证就不能覆盖：拒收不碰 final 上"
            "的字节（谁写的不知道，就不动它）",
        )

    def test_the_journal_stays_prepared_as_the_evidence(self) -> None:
        dispatcher, receipt = self._violating_receipt()
        journal = dispatcher._commit_journal_path(TASK)
        # R14-FIX-B (§5-1) — 冲突在**切换之前**就被发现：这一批根本没有
        # 开始切，所以没有 prepared 日志可留；证据是控制区里的那份
        # 被拒收的现场（rejected 目录）。
        self.assertFalse(
            journal.exists(),
            "the refusal happens before the switch — there is no prepared journal",
        )
        attempt_dir = Path(receipt["attempt_dir"])
        rejected = list(attempt_dir.glob("_control/rejected/*"))
        self.assertTrue(
            rejected,
            "the refused state is kept as evidence in the control area",
        )


class CleanPathTests(_Case):
    """回归 — 正常路径仍然是已发布、有 sidecar、有 done。"""

    def _receipt(self):
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        return dispatcher, receipt

    def test_the_clean_path_still_publishes(self) -> None:
        dispatcher, receipt = self._receipt()
        self.assertEqual(receipt.get("direct_writes"), [])
        self.assertEqual(receipt.get("commit"), "published")
        self.assertTrue(dispatcher._authority_path(TASK).exists())
        self.assertTrue(self.events("done"), "the clean attempt closes the task")
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
