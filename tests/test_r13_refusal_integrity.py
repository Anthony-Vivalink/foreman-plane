"""R13-FIX (§5-1) — 拒收不再污染 final：分类、恢复基线、尝试终止。

R12-EVAL §3 的三条回归，本轮一一钉住：

* 回归一（拒收后残留 prepared 日志 → 违规字节在下一代复活）：
  拒收之后，那份 prepared 日志必须**不可用**；被授权的下一代不得
  用它把 final 从 GOOD 改回 STOLEN。
* 回归二（把差异/读错一律归因给执行体）：
  切换之前必须区分「确证违规 / 外部冲突 / 读错」；外部冲突与读错
  一律**不覆盖** final，也**不**指控执行体。
* 回归三（拒收后任务未关、尝试未退）：
  拒收要写一类「不授予成功」的终止事件（``refused``），任务立刻
  可再派发，该代的写权立刻被撤销。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9731"


class _Body:
    """A body that writes the files the card names (the *staged* copies)."""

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

    def state(self) -> dict:
        return self.ledger.state_of(TASK)


class TwoGenerationsTests(_Case):
    """回归一 — 拒收留下的日志不得让违规字节在下一代复活。"""

    def _card(self):
        aux = self.production / "aux.md"
        if not aux.exists():
            aux.write_text("OLD\n", encoding="utf-8")
        return aux, self.card(
            f"{self.final}::contains=GOOD", [str(self.final), str(aux)]
        )

    def _dispatch_first(self):
        """Generation 1 — the body writes the aux final behind the isolation."""
        aux, card = self._card()
        body1 = _Body(content="GOOD\n")
        dispatcher1 = self.dispatcher(body1)
        body1.on_run = lambda: aux.write_text("STOLEN\n", encoding="utf-8")
        receipt1 = dispatcher1.dispatch(card, agent="writer", workdir=str(self.home))
        return dispatcher1, receipt1, aux

    def _dispatch_pair(self):
        dispatcher1, receipt1, aux = self._dispatch_first()
        _aux, card = self._card()

        # generation 2: a clean attempt, authorised by the ledger
        body2 = _Body(content="GOOD\n")
        dispatcher2 = self.dispatcher(body2)
        receipt2 = dispatcher2.dispatch(card, agent="writer", workdir=str(self.home))
        return dispatcher1, receipt1, dispatcher2, receipt2, aux

    def test_the_refused_journal_is_marked_unusable(self) -> None:
        dispatcher1, receipt1, _aux = self._dispatch_first()
        self.assertEqual(receipt1.get("commit"), "rejected")
        # R14-FIX-B (§5-1) — 没有正证就没有「违规」：final 上的 STOLEN
        # 不是这一代执行体产出的字节，只能记成无法归因的差异。
        self.assertEqual(receipt1.get("commit_reason"), "unattributed_change")
        journal = dispatcher1._commit_journal_path(TASK)
        # R14-FIX-B (§5-1) — 冲突在切换之前就被拦下：这一批根本没有开始
        # 切，所以没有 prepared 日志 —— 也就没有「准备好的违规字节」
        # 可以被下一代复活。
        self.assertFalse(
            journal.exists(),
            "the refused batch never opened a journal — there is nothing to revive",
        )

    def test_the_next_generation_does_not_resurrect_the_violating_bytes(self) -> None:
        _d1, receipt1, _d2, receipt2, aux = self._dispatch_pair()
        self.assertEqual(receipt1.get("commit"), "rejected")
        self.assertEqual(
            receipt2.get("commit"),
            "published",
            "the next authorised attempt is not poisoned by the refused one",
        )
        self.assertEqual(
            aux.read_text(encoding="utf-8"),
            "GOOD\n",
            "the violating bytes must not come back through the old journal",
        )
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")
        # R14-FIX-B (§5-1) — 下一代必须**自己产出**那个辅件的字节：
        # 来源无法证明的现物既不能 seed，也不能签进这一代的清单。
        self.assertIn(
            str(aux),
            receipt2.get("untrusted_targets") or {},
            "the unproven aux is not a baseline of the next generation",
        )

    def test_the_refused_attempt_never_closes_the_task(self) -> None:
        dispatcher1, receipt1, _aux = self._dispatch_first()
        # R14-FIX-B (§5-1) — 没有正证就不指控执行体：这里的事件是
        # 「拒收」，不是「违规」。
        self.assertEqual(self.events("isolation_violation"), [])
        self.assertTrue(self.events("write_rejected"))
        self.assertTrue(
            self.events("refused"),
            "the refused attempt ends with a 'no success' termination event",
        )
        refused_attempt = receipt1.get("attempt_id")
        closed = [
            r
            for r in self.events("done")
            if r.get("attempt_id") == refused_attempt
        ]
        self.assertEqual(
            closed,
            [],
            "a refused commit never writes a done event (no false pass)",
        )


class ReadErrorTests(_Case):
    """回归二 — 读错不是违规：不得覆盖，也不得指控执行体。"""

    def test_a_read_error_stops_without_overwriting(self) -> None:
        original = Path.read_bytes
        armed = {"on": False}

        def patched(path):
            if armed["on"] and Path(path) == self.final:
                raise OSError("simulated read failure")
            return original(path)

        body = _Body(content="GOOD\n")
        body.on_run = lambda: armed.__setitem__("on", True)
        dispatcher = self.dispatcher(body)
        Path.read_bytes = patched
        self.addCleanup(setattr, Path, "read_bytes", original)
        try:
            receipt = dispatcher.dispatch(
                self.card(f"{self.final}::contains=GOOD"),
                agent="writer",
                workdir=str(self.home),
            )
        finally:
            Path.read_bytes = original

        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("commit_reason"), "final_unreadable")
        self.assertEqual(
            self.final.read_text(encoding="utf-8"),
            "OLD\n",
            "an unreadable final is never overwritten",
        )
        self.assertEqual(
            self.events("isolation_violation"),
            [],
            "a read error is not a violation of the isolation",
        )
        self.assertTrue(self.events("refused"))
        self.assertEqual(self.events("done"), [])


class ExternalConflictTests(_Case):
    """回归二 — 外部改写不是违规：不得覆盖，也不得指控执行体。"""

    def test_an_external_write_is_not_blamed_on_the_body(self) -> None:
        body = _Body(content="GOOD\n")

        def external_write():
            self.final.write_text("OTHER\n", encoding="utf-8")
            stale = time.time() - 3600.0
            os.utime(self.final, (stale, stale))

        body.on_run = external_write
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("commit_reason"), "external_conflict")
        self.assertEqual(
            self.final.read_text(encoding="utf-8"),
            "OTHER\n",
            "the bytes of another writer are never overwritten",
        )
        self.assertEqual(
            self.events("isolation_violation"),
            [],
            "an external conflict is not a violation of the isolation",
        )
        self.assertTrue(self.events("refused"))


class TerminationTests(_Case):
    """回归三 — 拒收之后：任务可再派发，该代写权被撤销。"""

    def _refused(self):
        body = _Body(content="GOOD\n")
        body.on_run = lambda: self.final.write_text("STOLEN\n", encoding="utf-8")
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        return dispatcher, receipt

    def test_the_task_is_re_dispatchable_right_after_the_refusal(self) -> None:
        _dispatcher, receipt = self._refused()
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertFalse(
            self.ledger.is_already_dispatched(TASK),
            "the refused attempt does not keep the task hostage for 900s",
        )
        self.assertEqual(self.state().get("status"), "refused")

    def test_the_write_right_of_the_refused_generation_is_revoked(self) -> None:
        dispatcher, receipt = self._refused()
        granted, reason = dispatcher._commit_admission_locked(
            TASK,
            receipt.get("attempt_id"),
            receipt.get("epoch"),
            time.time(),
        )
        self.assertFalse(
            granted,
            "a refused generation may not write anything any more",
        )
        self.assertNotEqual(reason, "ok")
        marker = dispatcher._lease_loss_path(TASK, receipt.get("epoch"))
        self.assertTrue(
            marker.exists(),
            "the revocation is durable — it survives the crash of the instance",
        )

    def test_the_next_attempt_after_a_refusal_can_publish(self) -> None:
        self._refused()
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        self.assertEqual(receipt.get("commit"), "published")
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")
        self.assertTrue(self.events("done"))


class CleanPathTests(_Case):
    """回归 — 正常路径没有被误拒。"""

    def test_the_clean_first_order_still_publishes(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        self.assertEqual(receipt.get("direct_writes"), [])
        self.assertEqual(receipt.get("commit"), "published")
        self.assertNotEqual(receipt.get("commit_reason"), "external_conflict")
        self.assertNotEqual(receipt.get("commit_reason"), "final_unreadable")
        self.assertTrue(dispatcher._authority_path(TASK).exists())
        self.assertTrue(self.events("done"))
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")
        self.assertEqual(self.events("refused"), [])

    def test_the_clean_path_leaves_no_unusable_journal_behind(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        journal = dispatcher._commit_journal_path(TASK)
        if journal.exists():
            payload = json.loads(journal.read_text(encoding="utf-8"))
            self.assertTrue(
                payload.get("usable", True),
                "a committed journal stays usable until it is closed",
            )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
