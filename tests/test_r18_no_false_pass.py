"""R18-FIX (R17-EVAL §6-1 第 1 条) —— 先堵误放行。

R17-EVAL §3 实测出来的误放行链，本轮逐条钉住：

* **§3.1 第 1 组（整目录首用 / 预置文件被签进清单）** —— 任务声明了
  一个目录却只写验收报告：目录里**预置**的字节（来源不明）不许被签进
  这一代的清单。目录资源的**子项**与文件资源走**同一道门禁**。
* **§3.1 第 2 组（失败批次���旁件被下一批签走）** —— 失败的一批写下的
  旁文件，下一批不许把它当成「已证明」签进清单。
* **§3.2 第 1 条（旧文件证明复活）** —— 同一个路径先是文件、后变目录，
  再把旧字节放回去：换型之后旧文件的证明**不再成立**。
* **§3.2 第 3 条（合法 JSONL 被当成坏账）** —— ``notes`` 里带 U+2028
  的**一条**记录必须被当成**一条**记录读出来（JSONL 的行界只有 ``\\n``）。
* **§3.3（坏尾、闭合读错、恢复漏查、干净后继）** —— 半截的尾巴被隔离
  之后还能继续追加；闭合时读账失败**不得**签绿；恢复路径按**完整受管
  集合**校验；「先标过子文件、后声明父目录并自产全部子项」的干净后继
  不会被误拒。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.accepted import (  # noqa: E402
    AcceptedRegistry,
    fold_source_proof,
    normalise_resource,
)
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.ledger import Ledger, LedgerUnreadable  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9739"
OTHER_TASK = "T-20261221-9740"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


class _Body:
    """一个可控的执行体：只写卡片点名的**隔离区副本**。"""

    def __init__(
        self,
        content: str = "GOOD\n",
        exit_code: int = 0,
        write_acceptance: bool = True,
        write_writable: bool = True,
        direct: tuple[tuple[str, str], ...] = (),
        inside: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.content = content
        self.exit_code = exit_code
        self.write_acceptance = write_acceptance
        self.write_writable = write_writable
        self.direct = list(direct)
        self.inside = list(inside)
        self.on_run = None
        self.ran = False
        self.seen: dict[str, str | None] = {}

    def run(self, task, **kwargs) -> RunResult:
        self.ran = True
        for line in (task or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("【验收】"):
                target = Path(
                    stripped[len("【验收】"):].strip().split("::")[0].strip()
                )
                self.seen[str(target)] = _read(target)
                if self.write_acceptance:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(self.content, encoding="utf-8")
            elif stripped.startswith("【可写路径】"):
                for item in stripped[len("【可写路径】"):].split():
                    path = Path(item)
                    self.seen[str(path)] = _read(path)
                    if path.suffix:
                        if self.write_writable:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_text(self.content, encoding="utf-8")
                    else:
                        for rel, text in self.inside:
                            child = path / rel
                            child.parent.mkdir(parents=True, exist_ok=True)
                            child.write_text(text, encoding="utf-8")
        for path, text in self.direct:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text, encoding="utf-8")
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
        self.report = self.production / "report.md"
        self.aux = self.production / "aux.md"
        self.aux.write_text("OLD\n", encoding="utf-8")
        self.tree = self.production / "tree"
        self.tree.mkdir(parents=True, exist_ok=True)
        (self.tree / "item.md").write_text("ITEM\n", encoding="utf-8")

    # -- helpers ---------------------------------------------------------
    def dispatcher(self, body=None) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def dispatch(
        self,
        body,
        writable: list[Path] | None = None,
        task: str = TASK,
        card_text: str | None = None,
    ) -> dict:
        text = card_text if card_text is not None else self.card(
            writable=writable, task=task
        )
        return self.dispatcher(body).dispatch(
            text,
            agent="writer",
            workdir=str(self.home),
            force=True,
        )

    def card(
        self,
        writable: list[Path] | None = None,
        task: str = TASK,
        acceptance: str | None = None,
    ) -> str:
        acc = acceptance or f"{self.report}::contains=GOOD"
        lines = [f"【id】{task}", f"【验收】{acc}"]
        if writable:
            lines.append("【可写路径】" + " ".join(str(item) for item in writable))
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def events(self, kind: str, task: str = TASK) -> list[dict]:
        return [r for r in self.ledger.events(task) if r.get("event") == kind]

    def mark_unproven(self, final: Path, task: str = TASK) -> None:
        self.ledger.append(
            "final_unproven",
            task,
            final=str(final),
            sha256=None,
            reason="unproven_previous_attempt",
        )


# ----------------------------------------------------------------------
# §3.2 第 3 条：合法 JSONL 不是坏账
# ----------------------------------------------------------------------
class LedgerLineBoundaryTests(unittest.TestCase):
    """R18-FIX (§6-1「读账按 JSONL 真实行界处理」)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def test_a_note_with_u2028_is_one_record(self) -> None:
        """``notes`` 里的 U+2028 不切行：整条记录必须读得出来."""
        note = "第一行 第二行"
        self.ledger.append("accepted_version", TASK, final="/x/a.md", notes=[note])
        records = self.ledger.read_strict()
        self.assertEqual(len(records), 1, "带 U+2028 的记录必须是一条，不是两条")
        self.assertEqual(records[0].get("notes"), [note])

    def test_the_ledger_is_not_reported_as_corrupt(self) -> None:
        """严格读不报 ``ledger_corrupt``."""
        self.ledger.append("accepted_version", TASK, final="/x/a.md", notes=["a b"])
        try:
            self.ledger.read_strict()
        except LedgerUnreadable as exc:  # pragma: no cover - the failure
            self.fail(f"合法的 JSONL 被当成坏账：{exc}")

    def test_a_broken_line_is_still_corrupt(self) -> None:
        """真的坏行仍然必须报 ``corrupt``（不能把闸门拆了）."""
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json}\n")
        with self.assertRaises(LedgerUnreadable) as caught:
            self.ledger.read_strict()
        self.assertEqual(caught.exception.reason, "corrupt")


# ----------------------------------------------------------------------
# §3.3：坏尾隔离 —— 隔离之后还能继续追加
# ----------------------------------------------------------------------
class BadTailTests(unittest.TestCase):
    """R18-FIX (§6-1「坏尾先隔离修复再追加」)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def test_a_half_written_tail_is_quarantined(self) -> None:
        """半截的尾巴进隔离区，账本被截回到最后一条完整记录."""
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "attempt", "task_id": TASK}) + "\n")
            handle.write('{"event": "attempt", "task_id": "T-')  # 半截
        self.ledger.append("running", TASK, agent="writer")
        raw = self.path.read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"), "账本必须以完整行结尾")
        self.assertEqual(
            len(raw.splitlines()),
            2,
            "半截的尾巴不许留在账本里（只有两条完整记录）",
        )
        for line in raw.splitlines():
            json.loads(line)  # 每一条都必须自己站得住
        records = self.ledger.read_strict()
        self.assertEqual(len(records), 2, "半截尾巴不是记录")

    def test_the_quarantined_tail_is_kept_as_evidence(self) -> None:
        """隔离区保留了那半截尾巴（证据，不是记录）."""
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write('{"event": "attempt", "task_id": "T-')
        self.ledger.append("running", TASK, agent="writer")
        quarantine = self.path.with_name(self.path.name + ".quarantine")
        self.assertTrue(quarantine.exists(), "隔离区必须有那半截尾巴")
        self.assertIn("T-", quarantine.read_text(encoding="utf-8"))

    def test_the_next_record_is_readable(self) -> None:
        """隔离之后追加的记录必须读得出来（账本没有被写坏）."""
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write('{"event": "attempt", "task_id": "T-')
        self.ledger.append("running", TASK, agent="writer")
        records = self.ledger.read_strict()
        self.assertEqual([r.get("event") for r in records], ["running"])


# ----------------------------------------------------------------------
# §3.2 第 1 条：换型之后旧文件的证明不再成立
# ----------------------------------------------------------------------
class TypeChangeTests(unittest.TestCase):
    """R18-FIX (§6-1「旧文件证明复活」)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.aux = self.root / "aux.md"

    def _events(self):
        return [
            {
                "event": "accepted_version",
                "source": "published_commit",
                "final": str(self.aux),
                "rel": "",
                "sha256": "a" * 64,
                "exists": True,
                "commit_id": "c1",
            },
            {
                "event": "accepted_generation",
                "final": str(self.aux),
                "manifest": {"kind": "dir", "exists": True, "items": {}},
                "commit_id": "c2",
            },
        ]

    def test_the_old_file_proof_is_dropped(self) -> None:
        """文件 → 空目录之后，旧文件的摘要不再是「已证明」."""
        registry = AcceptedRegistry.from_events(self._events())
        self.assertNotIn(
            normalise_resource(self.aux),
            registry.prove_map(),
            "换型之后旧文件的证明必须作废",
        )

    def test_the_old_bytes_are_a_new_item(self) -> None:
        """把旧字节放回去 = **新增**（未被证明过），不是基线."""
        registry = AcceptedRegistry.from_events(self._events())
        diffs = registry.compare(
            str(self.aux), {"": {"sha256": "a" * 64, "exists": True}}
        )
        self.assertEqual(
            [d.get("kind") for d in diffs],
            ["added"],
            "旧字节回来之后不再有来源，必须自己产出",
        )

    def test_the_commit_id_follows_the_new_generation(self) -> None:
        """登记簿报的是**最新**一代的提交号."""
        registry = AcceptedRegistry.from_events(self._events())
        self.assertEqual(registry.commit_id(self.aux), "c2")


# ----------------------------------------------------------------------
# §3.1 第 1 组：整目录首用 —— 预置的字节不许被签进清单
# ----------------------------------------------------------------------
class WholeDirectoryFirstUseTests(_Case):
    """R18-FIX (§6-1「目录逐项同门禁」)."""

    def test_a_preplaced_file_in_a_declared_directory_is_not_signed(self) -> None:
        """声明了目录却只写报告 → 目录里预置的字节不许被签进清单."""
        stolen = self.tree / "stolen.md"
        stolen.write_text("STOLEN\n", encoding="utf-8")
        body = _Body(content="GOOD\n", write_writable=False)
        receipt = self.dispatch(body, writable=[self.report, self.tree])

        signed = [
            item.get("final")
            for item in self.events("accepted_version")
        ]
        for final in signed:
            self.assertNotEqual(
                normalise_resource(final),
                normalise_resource(stolen),
                "来源不明的预置字节不许成为已接受的版本",
            )
        published = [str(item) for item in receipt.get("published") or []]
        self.assertNotIn(str(stolen), published, "预置的字节不许被发布")

    def test_the_batch_is_not_green(self) -> None:
        """预置字节没被签 → 这一批不得是绿色的."""
        stolen = self.tree / "stolen.md"
        stolen.write_text("STOLEN\n", encoding="utf-8")
        body = _Body(content="GOOD\n", write_writable=False)
        receipt = self.dispatch(body, writable=[self.report, self.tree])
        self.assertNotEqual(
            receipt.get("commit"),
            "published",
            "有来源不明的子项时这一批不得发布",
        )
        self.assertFalse(self.events("done"), "这一批不得是绿色终态")

    def test_a_batch_that_produces_the_bytes_may_publish(self) -> None:
        """自己产出的子项照签（门禁不是一刀切）."""
        body = _Body(
            content="GOOD\n",
            inside=(("stolen.md", "MINE\n"), ("item.md", "MINE\n")),
        )
        receipt = self.dispatch(body, writable=[self.report, self.tree])
        self.assertEqual(
            receipt.get("commit"),
            "published",
            "自己产出全部子项的一批照常发布（门禁不是一刀切）",
        )


# ----------------------------------------------------------------------
# §3.3：闭合时读账失败 —— 不得签绿
# ----------------------------------------------------------------------
class ClosureReadErrorTests(_Case):
    """R18-FIX (§6-1「任一闭合读错不得签绿」)."""

    def test_a_closure_read_error_does_not_sign_green(self) -> None:
        """闭合那一刻账本读不出来 → 不登记、不签绿."""
        dispatcher = self.dispatcher(_Body(content="GOOD\n"))
        original = dispatcher._source_proof
        state = {"fail": False}

        def _failing(snapshot=None):
            if state["fail"]:
                return None, {}, "ledger_unreadable"
            return original(snapshot)

        dispatcher._source_proof = _failing  # type: ignore[method-assign]
        body = dispatcher.runner  # the body object
        body.on_run = lambda: state.update(fail=True)
        receipt = dispatcher.dispatch(
            self.card(writable=[self.report, self.aux]),
            agent="writer",
            workdir=str(self.home),
            force=True,
        )
        self.assertNotEqual(receipt.get("commit"), "published")
        self.assertEqual(
            self.events("accepted_version"),
            [],
            "读不出账本就不许登记已接受版本",
        )
        # R26: unknown is not a new verdict. Retain the original decision
        # until another instance can prove the publication and the lease.
        self.assertFalse(receipt["ok"])
        self.assertTrue(receipt["terminal_deferred"])
        self.assertEqual(self.events("done"), [])
        self.assertEqual(self.events("superseded"), [])
        self.assertTrue(dispatcher._pending_closure_path(TASK).exists())
        self.assertFalse(self.ledger.is_dependency_satisfied(TASK))
        self.assertTrue(self.dispatcher()._replay_pending_closures(TASK))
        self.assertEqual([r["verdict"] for r in self.events("done")], ["pass"])


# ----------------------------------------------------------------------
# §3.3：干净后继 —— 目录声明并自产全部子项后不留过期标记
# ----------------------------------------------------------------------
class CleanSuccessorTests(_Case):
    """R18-FIX (§6-1「消标按子项覆盖」)."""

    def test_the_child_mark_is_cleared_by_the_parent(self) -> None:
        """先标过子文件，后由父目录自产全部子项 → 子标记被消掉."""
        self.mark_unproven(self.tree / "item.md")
        body = _Body(content="GOOD\n", inside=(("item.md", "NEW\n"),))
        receipt = self.dispatch(body, writable=[self.report, self.tree])
        self.assertEqual(receipt.get("commit"), "published")
        _registry, marks = fold_source_proof(self.ledger.events())
        self.assertNotIn(
            normalise_resource(str(self.tree / "item.md")),
            marks,
            "干净后继不许留下过期的子项标记",
        )

    def test_the_next_generation_is_not_refused(self) -> None:
        """下一代单独声明那个子项时不得被误判成 ``unproven_baseline``."""
        self.mark_unproven(self.tree / "item.md")
        body = _Body(content="GOOD\n", inside=(("item.md", "NEW\n"),))
        self.dispatch(body, writable=[self.report, self.tree])

        again = _Body(content="GOOD\n", write_writable=True)
        receipt = self.dispatch(
            again,
            writable=[self.report, self.tree / "item.md"],
            task=OTHER_TASK,
        )
        self.assertNotEqual(
            receipt.get("commit_reason"),
            "unproven_baseline",
            "干净后继之后不许再报 unproven_baseline",
        )
        self.assertEqual(receipt.get("commit"), "published")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
