"""R14-FIX-B (§5-1) — 归因要有正证：不被误指控，也不覆盖他人字节。

R13-EVAL §3 的两条实测反例，本轮逐条钉住：

* **§3 B（误指控 + 先覆盖再拒收）**：一个独立线程在执行窗口里往 final
  写了 ``OTHER``（时间戳不动），旧逻辑把它判成 ``confirmed_violation``，
  **先**用控制副本覆盖掉 final，**再**拒收并指控执行体。新契约里 mtime
  只是线索：窗内不等于「谁写的」，没有正证就只记成 ``unattributed`` ——
  final 上别人的字节**不覆盖**，执行体**不被指控**。
* **§3 A（辅件的来源不明字节被签进下一代清单）**：来源无法证明的现物
  既不能 seed，也不能进这一代的清单；下一代要么自己产出这些字节，
  要么整批冻结。

另外两条硬要求：

* **快照失败即停**：读不到的 final 是**未知状态**，不是「空文件」——
  未知不能当基线，这一批在执行体跑之前就停下。
* **确证违规在切换之前拦下**：final 上的字节就是这一代执行体自己产出的
  字节时，才算越权；这一批一个字节都不发布，final 交回提交端。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import Isolation  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9730"


class _Body:
    """A body that writes the file the card names (the *staged* copy)."""

    def __init__(self, content: str = "GOOD\n", exit_code: int = 0):
        self.content = content
        self.exit_code = exit_code
        self.on_run = None
        self.ran = False
        self.seen: dict[str, str | None] = {}

    def run(self, task, **kwargs) -> RunResult:
        self.ran = True
        for line in (task or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("【验收】"):
                target = Path(stripped[len("【验收】"):].strip().split("::")[0].strip())
                # R14-FIX-B (§5-1) — 记录执行体看到的**基线**：来源无法
                # 证明的现物不得被 seed 进来。
                try:
                    self.seen[str(target)] = target.read_text(encoding="utf-8")
                except OSError:
                    self.seen[str(target)] = None
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.suffix:
                    target.write_text(self.content, encoding="utf-8")
            elif stripped.startswith("【可写路径】"):
                for item in stripped[len("【可写路径】"):].split():
                    path = Path(item)
                    try:
                        self.seen[str(path)] = path.read_text(encoding="utf-8")
                    except OSError:
                        self.seen[str(path)] = None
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


class UnattributedChangeTests(_Case):
    """R13-EVAL §3 B — 窗内的差异没有正证：不是违规，也不覆盖。"""

    def _stolen(self):
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        # 别的线程在执行窗口里写 final —— 时间戳不动（mtime 只是线索）。
        body.on_run = lambda: self.final.write_text("STOLEN\n", encoding="utf-8")
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        return dispatcher, receipt

    def test_the_change_is_not_named_as_the_work_of_the_body(self) -> None:
        _dispatcher, receipt = self._stolen()
        classes = receipt.get("change_classification") or []
        self.assertTrue(classes, "the detected change is classified")
        item = classes[0]
        self.assertEqual(
            item.get("class"),
            "unattributed",
            "a change without positive evidence is never a violation",
        )
        self.assertEqual(
            item.get("reason"),
            "changed_in_execution_window_without_evidence",
        )
        evidence = item.get("evidence") or {}
        self.assertFalse(evidence.get("attributed"), "no author is named")
        self.assertEqual(evidence.get("author"), "unknown")
        self.assertTrue(
            evidence.get("mtime_is_only_a_clue"),
            "the timestamp is a clue, never a proof of authorship",
        )
        self.assertFalse(evidence.get("body_digest_match"))

    def test_the_final_is_not_overwritten_and_the_body_is_not_accused(self) -> None:
        _dispatcher, receipt = self._stolen()
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        self.assertEqual(
            self.final.read_text(encoding="utf-8"),
            "STOLEN\n",
            "the bytes of another writer are never overwritten",
        )
        self.assertEqual(
            self.events("isolation_violation"),
            [],
            "an unattributed change is never blamed on the execution body",
        )
        self.assertTrue(self.events("write_rejected"))
        self.assertEqual(self.events("done"), [], "a refused batch never passes")

    def test_an_out_of_window_write_is_an_external_conflict(self) -> None:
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
        classes = receipt.get("change_classification") or []
        self.assertEqual(classes[0].get("class"), "external_conflict")
        self.assertEqual(receipt.get("commit_reason"), "external_conflict")
        self.assertEqual(self.final.read_text(encoding="utf-8"), "OTHER\n")
        self.assertEqual(self.events("isolation_violation"), [])


class ConfirmedViolationTests(_Case):
    """R14-FIX-B (§5-1) — 有正证才算越权：切换之前拦下，整批冻结。"""

    def _confirmed(self):
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        # 执行体把**自己这一代产出的字节**直接写进 final —— 隔离被绕过，
        # 而且作者可证。
        body.on_run = lambda: self.final.write_text("GOOD\n", encoding="utf-8")
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        return dispatcher, receipt

    def test_the_violation_is_confirmed_by_the_bytes(self) -> None:
        _dispatcher, receipt = self._confirmed()
        classes = receipt.get("change_classification") or []
        self.assertTrue(classes)
        item = classes[0]
        self.assertEqual(item.get("class"), "confirmed_violation")
        self.assertEqual(item.get("reason"), "body_bytes_in_final")
        evidence = item.get("evidence") or {}
        self.assertTrue(evidence.get("attributed"))
        self.assertEqual(evidence.get("author"), "execution_body")
        self.assertTrue(evidence.get("body_digest_match"))

    def test_the_batch_is_frozen_before_the_switch(self) -> None:
        dispatcher, receipt = self._confirmed()
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("commit_reason"), "isolation_violation")
        self.assertEqual(receipt.get("published"), [], "nothing is published")
        self.assertFalse(
            dispatcher._authority_path(TASK).exists(),
            "a frozen batch leaves no published-version pointer",
        )
        self.assertEqual(self.events("done"), [], "a frozen batch never passes")
        self.assertTrue(
            self.events("isolation_violation"),
            "a confirmed bypass of the isolation is recorded",
        )

    def test_the_final_is_handed_back_to_the_commit_endpoint(self) -> None:
        _dispatcher, receipt = self._confirmed()
        self.assertEqual(
            self.final.read_text(encoding="utf-8"),
            "OLD\n",
            "the final goes back to the trusted copy of before the body ran",
        )
        self.assertTrue(
            receipt.get("rolled_back"),
            "the rollback of the violating bytes is recorded",
        )


class SnapshotFailureTests(_Case):
    """R14-FIX-B (§5-1) — 快照失败即停：未知状态不能当基线。"""

    def _dispatch(self):
        original = Path.read_bytes
        armed = {"on": True}

        def patched(path):
            if armed["on"] and Path(path) == self.final:
                raise OSError("simulated read failure")
            return original(path)

        body = _Body(content="GOOD\n")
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
        return body, receipt

    def test_the_body_never_runs(self) -> None:
        body, receipt = self._dispatch()
        self.assertFalse(body.ran, "the attempt stops before the execution body")
        self.assertFalse(receipt.get("dispatched"))
        self.assertEqual(receipt.get("commit"), "rejected")
        self.assertEqual(receipt.get("commit_reason"), "snapshot_unreadable")
        self.assertEqual(receipt.get("published"), [])
        self.assertTrue(receipt.get("snapshot_errors"))

    def test_the_final_is_neither_read_as_a_baseline_nor_written(self) -> None:
        _body, receipt = self._dispatch()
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
        rejected = self.events("write_rejected")
        self.assertTrue(rejected)
        self.assertEqual(rejected[0].get("reason"), "snapshot_unreadable")
        refused = self.events("refused")
        self.assertTrue(refused)
        self.assertEqual(refused[0].get("reason"), "snapshot_unreadable")
        self.assertEqual(self.events("done"), [])


class UnprovenBaselineTests(_Case):
    """R13-EVAL §3 A — 来源无法证明的现物：不能 seed，也不能进清单。"""

    def _card(self):
        aux = self.production / "aux.md"
        if not aux.exists():
            aux.write_text("OLD\n", encoding="utf-8")
        return aux, self.card(
            f"{self.final}::contains=GOOD", [str(self.final), str(aux)]
        )

    def _first_generation(self):
        """Generation 1 — 别的线程在 final 上留了来源不明的字节。"""
        aux, card = self._card()
        body1 = _Body(content="GOOD\n")
        dispatcher1 = self.dispatcher(body1)
        body1.on_run = lambda: aux.write_text("STOLEN\n", encoding="utf-8")
        receipt1 = dispatcher1.dispatch(card, agent="writer", workdir=str(self.home))
        return dispatcher1, receipt1, aux

    def test_the_unproven_final_is_not_a_baseline_of_the_next_generation(self) -> None:
        _d1, receipt1, aux = self._first_generation()
        self.assertEqual(receipt1.get("commit"), "rejected")
        unproven = self.events("final_unproven")
        self.assertTrue(unproven, "the unproven bytes are recorded for the next one")
        self.assertIn(str(aux), [r.get("final") for r in unproven])

        _aux, card = self._card()
        body2 = _Body(content="GOOD\n")
        dispatcher2 = self.dispatcher(body2)
        receipt2 = dispatcher2.dispatch(card, agent="writer", workdir=str(self.home))
        self.assertIn(
            str(aux),
            receipt2.get("untrusted_targets") or {},
            "the unproven aux is not a baseline of the next generation",
        )
        # R14-FIX-B (§5-1) — 不得 seed：执行体看到的基线里没有那些
        # 来源不明的字节。
        for path, seen in body2.seen.items():
            self.assertNotEqual(
                seen,
                "STOLEN\n",
                f"the unproven bytes must not be seeded into {path}",
            )

    def test_a_batch_that_does_not_reproduce_the_bytes_freezes(self) -> None:
        self._first_generation()
        aux, card = self._card()

        class _OnlyMain(_Body):
            def run(self, task, **kwargs) -> RunResult:
                self.ran = True
                for line in (task or "").splitlines():
                    stripped = line.strip()
                    if stripped.startswith("【验收】"):
                        target = Path(
                            stripped[len("【验收】"):].strip().split("::")[0].strip()
                        )
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if target.suffix:
                            target.write_text(self.content, encoding="utf-8")
                return RunResult(exit_code=0, stdout="", stderr="")

        body2 = _OnlyMain(content="GOOD\n")
        dispatcher2 = self.dispatcher(body2)
        receipt2 = dispatcher2.dispatch(card, agent="writer", workdir=str(self.home))
        self.assertEqual(
            receipt2.get("commit_reason"),
            "unproven_baseline",
            "a batch that does not produce the unproven bytes is frozen",
        )
        self.assertEqual(receipt2.get("published"), [])
        self.assertEqual(
            self.final.read_text(encoding="utf-8"),
            "OLD\n",
            "the frozen batch does not touch the final either",
        )
        self.assertEqual(
            aux.read_text(encoding="utf-8"),
            "STOLEN\n",
            "the unproven bytes are left alone — the batch is frozen, not fixed",
        )
        self.assertEqual(self.events("done"), [])


class CleanPathTests(_Case):
    """回归 — 正常路径没有被误拒。"""

    def test_the_clean_path_still_publishes(self) -> None:
        body = _Body(content="GOOD\n")
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(f"{self.final}::contains=GOOD"),
            agent="writer",
            workdir=str(self.home),
        )
        self.assertEqual(receipt.get("direct_writes"), [])
        self.assertEqual(receipt.get("commit"), "published")
        self.assertEqual(
            [str(item.get("final")) for item in receipt.get("published") or []],
            [str(self.final)],
        )
        self.assertTrue(dispatcher._authority_path(TASK).exists())
        self.assertTrue(self.events("done"))
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")
        self.assertEqual(self.events("isolation_violation"), [])
        self.assertEqual(self.events("refused"), [])


class PostCheckWriteTests(_Case):
    """R13-EVAL §3 B — 检测之后、切换之前插进来的写：不能被盖掉。

    旧逻辑比较的是**备份那一刻**的现物：检测完到切换之间的写入会被
    当成「备份时的现物」而被控制副本盖掉（R13-EVAL §3 B 第 3 条）。
    新契约：切换时核对**被检查过的那一版**，对不上就不切。
    """

    def test_a_write_that_lands_after_the_check_is_not_overwritten(self) -> None:
        card = self.card(f"{self.final}::contains=GOOD")
        body = _Body(content="GOOD\n")
        final = self.final
        original = Isolation.detect_changes
        state = {"injected": False}

        def _detect_then_write(iso, *args, **kwargs):
            result = original(iso, *args, **kwargs)
            if not state["injected"]:
                state["injected"] = True
                # 检测刚做完，别人在切换之前动了 final。
                final.write_text("OTHER\n", encoding="utf-8")
            return result

        with unittest.mock.patch.object(
            Isolation, "detect_changes", _detect_then_write
        ):
            receipt = self.dispatcher(body).dispatch(
                card, agent="writer", workdir=str(self.home)
            )

        self.assertTrue(state["injected"], "the race was really injected")
        self.assertNotEqual(
            receipt.get("commit"),
            "published",
            "a batch that cannot switch onto the checked version is not published",
        )
        self.assertEqual(
            final.read_text(encoding="utf-8"),
            "OTHER\n",
            "the bytes that landed after the check are not overwritten",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
