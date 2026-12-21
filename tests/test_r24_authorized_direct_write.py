"""R24-FIX — 已授权可写路径下的直写 final：验收按 final、归属有正证、越权仍被拦.

假失败链路（T-20261221-9749/9751）：scope=system / danger-full-access 的卡面
在【可写路径】里显式声明了验收件，执行体直接把它写到 final 真实路径上。
旧逻辑：

* ``rewrite_acceptance`` 把验收指向 stage 副本 → ``artifact_missing``；
* ``classify_changes`` 只认 stage 摘要作正证 → ``unattributed`` → 冲突 →
  ``commit_reason=unattributed_change`` → ``settle_commit`` 强制 fail。

本轮新增 ``authorized_direct_write``：权限依据（显式声明的高危权限 + 声明
的可写路径）、快照差异、窗口内 stat 凭证、验收字节匹配四证合一才算归属。
提交端**采纳**现物字节（manifest 记入、不切换、不覆盖、不回滚），
不废也不放宽「必须经隔离 / 不能越权写」：未声明的 final、未声明的权限、
无正证的差异仍走旧分类（冲突/违规）。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
"""

from __future__ import annotations

import hashlib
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

from foreman_plane.acceptance import verify  # noqa: E402
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9753"


class _Body:
    """A body that writes the *final* path, ignoring the rewritten card text."""

    def __init__(self, final: Path, content: str = "GOOD\n", exit_code: int = 0):
        self.final = final
        self.content = content
        self.exit_code = exit_code

    def run(self, task, **kwargs) -> RunResult:
        self.final.parent.mkdir(parents=True, exist_ok=True)
        self.final.write_text(self.content, encoding="utf-8")
        return RunResult(exit_code=self.exit_code, stdout="", stderr="")


class _NoopBody:
    def run(self, task, **kwargs) -> RunResult:
        return RunResult(exit_code=0, stdout="", stderr="")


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

    def dispatcher(self, body) -> Dispatcher:
        return Dispatcher(self.config, runner=body)

    def card(
        self,
        *,
        declared: bool = True,
        scope: bool = True,
        permission: bool = True,
    ) -> str:
        lines = []
        if scope:
            lines.append("【scope】system")
        if permission:
            lines.append("【permission】danger-full-access")
        lines.append(f"【id】{TASK}")
        lines.append(f"【验收】{self.final}::contains=GOOD")
        if declared:
            lines.append(f"【可写路径】{self.final}")
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def dispatch(self, body, **card_kwargs) -> tuple[Dispatcher, dict]:
        dispatcher = self.dispatcher(body)
        receipt = dispatcher.dispatch(
            self.card(**card_kwargs), agent="writer", workdir=str(self.home)
        )
        return dispatcher, receipt

    def events(self, kind: str) -> list[dict]:
        return [r for r in self.ledger.events(TASK) if r.get("event") == kind]


class AuthorisedDirectWriteTests(_Case):
    """正例 — 已授权可写路径下的直写 final 不再判负。"""

    def test_direct_final_write_is_accepted_and_attributed(self) -> None:
        dispatcher, receipt = self.dispatch(_Body(self.final, "GOOD\n"))
        self.assertTrue(receipt.get("acceptance_ok"), "验收按 final 通过")
        self.assertEqual(receipt.get("verdict"), "pass")
        self.assertNotEqual(receipt.get("commit_reason"), "unattributed_change")
        self.assertEqual(receipt.get("commit"), "published")
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")
        self.assertTrue(self.events("done"), "正常闭合，不是拒收")
        self.assertTrue(dispatcher._authority_path(TASK).exists(), "有已发布版本")
        auth = self.events("direct_write_authorized")
        self.assertTrue(auth, "直写 final 有明确的分类事件")
        self.assertEqual(auth[0].get("targets"), [str(self.final)])
        classes = [
            item.get("class")
            for item in (receipt.get("change_classification") or [])
        ]
        self.assertIn("authorized_direct_write", classes)
        self.assertNotIn("confirmed_violation", classes)
        self.assertNotIn("unattributed", classes)
        done = self.events("done")[-1]
        self.assertNotIn("isolation_violation", (done.get("commit_reason") or ""))

    def test_the_accepted_path_is_the_final_not_the_staged_copy(self) -> None:
        _dispatcher, receipt = self.dispatch(_Body(self.final, "GOOD\n"))
        self.assertEqual(receipt.get("acceptance_path"), str(self.final))
        self.assertTrue(receipt.get("acceptance_sha256"))
        # stage 里没有验收件：产物确实只在 final 上
        staged = Path(str(receipt.get("attempt_dir"))) / "_stage" / str(self.final).lstrip("/")
        self.assertFalse(staged.exists(), "body 没有写 stage 副本")

    def test_authorization_requires_all_four_evidence_factors(self) -> None:
        _dispatcher, receipt = self.dispatch(_Body(self.final, "GOOD\n"))
        auths = receipt.get("direct_write_authorizations") or []
        self.assertEqual(len(auths), 1)
        evidence = auths[0]["evidence"]
        basis = evidence["direct_write_basis"]
        # 1) 权限声明：scope=system + danger-full-access 显式声明
        self.assertEqual(basis.get("scope"), "system")
        self.assertEqual(basis.get("permission"), "danger-full-access")
        self.assertTrue(basis.get("permission_declared"))
        self.assertEqual(basis.get("permission_basis"), "declared_high_risk")
        # 2) 【可写路径】declared
        self.assertTrue(basis.get("declared"))
        # 3) 快照可读且有差异（现物字节不是快照字节）
        self.assertIs(basis.get("snapshot_readable"), True)
        self.assertTrue(basis.get("snapshot_exists"))
        self.assertNotEqual(basis.get("snapshot_sha256"), basis.get("live_sha256"))
        self.assertEqual(evidence.get("snapshot_sha256"), basis.get("snapshot_sha256"))
        # 4) stat 凭证的 mtime 落在执行窗口内
        self.assertIsNotNone(evidence.get("mtime_ns"))
        moment = float(basis["mtime_ns"]) / 1_000_000_000.0
        self.assertGreaterEqual(moment, basis["window_start"] - 2.0)
        self.assertLessEqual(moment, basis["window_end"] + 2.0)
        # 5) 验收字节就是 final 现物字节（归属正证，不只是时间线索）
        self.assertEqual(basis.get("acceptance_sha256"), receipt.get("acceptance_sha256"))
        self.assertEqual(basis.get("acceptance_sha256"), basis.get("live_sha256"))
        self.assertTrue(evidence.get("attributed"))
        self.assertEqual(evidence.get("author"), "execution_body")
        # freeze/publish/precheck 配套：采纳现物、不发布 stage 副本、不覆盖 final
        self.assertEqual(receipt.get("commit_reason"), "ok")
        self.assertEqual(receipt.get("published"), [])
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")


class VerifyFallbackTests(_Case):
    """验收层 — 只有「被授权且 final 存在」才按 final 验收。"""

    def test_unauthorised_fallback_never_reads_the_final(self) -> None:
        staged = self.home / "stage.md"
        result = verify(
            f"{staged}::contains=GOOD",
            direct_final_path=self.final,
            direct_final_authorized=False,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "artifact_missing")
        self.assertEqual(result.path, str(staged))

    def test_authorised_fallback_reads_the_final_bytes(self) -> None:
        self.final.write_text("GOOD\n", encoding="utf-8")
        staged = self.home / "stage.md"
        result = verify(
            f"{staged}::contains=GOOD::min_bytes=5",
            direct_final_path=self.final,
            direct_final_authorized=True,
        )
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.path, str(self.final))
        self.assertEqual(result.sha256, hashlib.sha256(b"GOOD\n").hexdigest())

    def test_authorised_but_final_missing_is_still_artifact_missing(self) -> None:
        self.final.unlink()
        staged = self.home / "stage.md"
        result = verify(
            f"{staged}::contains=GOOD",
            direct_final_path=self.final,
            direct_final_authorized=True,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "artifact_missing")


class TrueMissingTests(_Case):
    """真缺件负例 — staged 与 final 都不存在，仍是 artifact_missing。"""

    def test_no_artefact_at_all_is_still_missing(self) -> None:
        self.final.unlink()
        dispatcher, receipt = self.dispatch(_NoopBody())
        self.assertEqual(receipt.get("acceptance_reason"), "artifact_missing")
        self.assertFalse(receipt.get("acceptance_ok"))
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertEqual(self.events("direct_write_authorized"), [])
        done = self.events("done")
        self.assertEqual([r.get("verdict") for r in done], ["fail"])

    def test_stale_final_does_not_satisfy_the_acceptance(self) -> None:
        # 现物还是旧字节，body 没产出：差异证据不成立，且 criteria 不满足
        dispatcher, receipt = self.dispatch(_NoopBody())
        self.assertEqual(receipt.get("acceptance_reason"), "artifact_missing")
        self.assertNotEqual(receipt.get("verdict"), "pass")


class UnauthorisedWriteTests(_Case):
    """对照 — 越权写入仍被拦，不因修判负而放宽隔离约束。"""

    def test_undeclared_direct_write_stays_unattributed(self) -> None:
        dispatcher, receipt = self.dispatch(_Body(self.final, "GOOD\n"), declared=False)
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertEqual(self.events("direct_write_authorized"), [])
        self.assertEqual(self.events("done"), [], "拒收不写 done")
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n", "不覆盖他人字节")
        self.assertEqual(self.events("isolation_violation"), [])

    def test_missing_high_risk_permission_declaration_stays_unattributed(self) -> None:
        dispatcher, receipt = self.dispatch(_Body(self.final, "GOOD\n"), permission=False)
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        self.assertEqual(self.events("direct_write_authorized"), [])
        self.assertEqual(self.events("done"), [])

    def test_workspace_scope_stays_unattributed(self) -> None:
        dispatcher, receipt = self.dispatch(_Body(self.final, "GOOD\n"), scope=False)
        self.assertEqual(receipt.get("commit_reason"), "unattributed_change")
        self.assertEqual(self.events("direct_write_authorized"), [])
        self.assertEqual(self.events("done"), [])

    def test_write_outside_execution_window_is_not_attributed(self) -> None:
        class _StaleBody(_Body):
            def run(self, task, **kwargs) -> RunResult:
                result = _Body.run(self, task, **kwargs)
                old_ns = int((time.time() - 100000) * 1_000_000_000)
                os.utime(self.final, ns=(old_ns, old_ns))
                return result

        dispatcher, receipt = self.dispatch(_StaleBody(self.final, "GOOD\n"))
        self.assertEqual(self.events("direct_write_authorized"), [])
        self.assertNotEqual(receipt.get("verdict"), "pass")
        self.assertEqual(
            self.final.read_text(encoding="utf-8"), "GOOD\n", "不覆盖他人字节"
        )
        classes = [
            item.get("class")
            for item in (receipt.get("change_classification") or [])
        ]
        self.assertNotIn("authorized_direct_write", classes)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
