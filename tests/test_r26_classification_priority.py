"""R26-FIX — 分类优先级：四证齐全的已声明验收件直写先于 body_bytes_in_final.

假失败链路（T-20261221-9758）：scope=system / danger-full-access 的卡面在
【可写路径】里显式声明了验收件，执行体在窗口内直接把它写到 final 上，快照
可读、现物 sha == acceptance_sha —— 四证齐全。但执行体也在 stage 里产出过
同样的字节（``body_digests`` 命中），``classify_changes`` 把
``confirmed_violation / body_bytes_in_final`` 排在 ``authorized_direct_write``
之前，于是验收件被签成隔离违规、被拒收。

本轮把四证判定前置：只有**不满足**四证（未声明 / 无权限声明 / 窗口外 /
非验收件等）才回落到 ``confirmed_violation``。四证逐项核过、缺一即回落，
既不放松隔离约束，也不把「作者可证」误当成「越权」。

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
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import Isolation, Target, WriteSet  # noqa: E402
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9761"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.production = self.home / "production"
        self.final = self.production / "outbox" / "report.md"
        self.final.parent.mkdir(parents=True)
        self.final.write_text("OLD\n", encoding="utf-8")
        self.aux = self.production / "aux.md"
        self.aux.write_text("OLD\n", encoding="utf-8")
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

    def events(self, kind: str) -> list[dict]:
        return [r for r in self.ledger.events(TASK) if r.get("event") == kind]

    def card(self, *, declared: bool = True, permission: bool = True) -> str:
        lines = [
            "【scope】system",
            *(["【permission】danger-full-access"] if permission else []),
            f"【id】{TASK}",
            f"【验收】{self.final}::contains=GOOD",
        ]
        if declared:
            lines.append(f"【可写路径】{self.final}")
        lines.append(f"【可写路径】{self.aux}")
        lines.append("干活。")
        return "\n".join(lines) + "\n"

    def probe(
        self,
        *,
        declared: bool = True,
        permission_declared: bool = True,
        scope: str = "system",
        permission: str = "danger-full-access",
        stale: bool = False,
        acceptance_sha: str | None = None,
        content: bytes = b"GOOD\n",
        body_digests: set[str] | None = None,
    ) -> tuple[list[dict], dict[str, dict]]:
        """Replay the commit-endpoint classification on real temp files."""
        attempt = self.home / "attempt"
        staged = attempt / "_stage" / str(self.final).lstrip("/")
        target = Target(
            literal=str(self.final),
            relative=False,
            final=str(self.final),
            key=str(self.final),
            staged=str(staged),
            declared=declared,
            scope=False,
        )
        write_set = WriteSet(targets=(target,))
        isolation = Isolation(attempt)
        snapshot = isolation.snapshot(write_set)
        self.final.write_bytes(content)
        if stale:
            old_ns = int((time.time() - 100000) * 1_000_000_000)
            os.utime(self.final, ns=(old_ns, old_ns))
        window = (time.time() - 1.0, time.time() + 1.0)
        card = SimpleNamespace(
            scope=scope, permission=permission, permission_declared=permission_declared
        )
        candidates = Dispatcher._direct_final_candidates(
            card, write_set, isolation, snapshot, window
        )
        # runner.py:3423-3426 — a file candidate is bound to the accepted
        # artefact's sha only when the acceptance path is that final.
        direct_writes = {
            final: dict(basis, acceptance_sha256=acceptance_sha or _sha(content))
            for final, basis in candidates.items()
            if basis.get("target_kind") != "dir"
        }
        classified = isolation.classify_changes(
            isolation.detect_changes(write_set, snapshot),
            window=window,
            snapshot=snapshot,
            body_digests={_sha(content)} if body_digests is None else body_digests,
            direct_writes=direct_writes,
        )
        return classified, candidates


class PriorityTests(_Case):
    """四证齐全时 authorized_direct_write 必须抢在 confirmed_violation 前."""

    def test_declared_acceptance_direct_write_wins_over_body_bytes(self) -> None:
        classified, candidates = self.probe()
        self.assertTrue(candidates, "收集端给出了已声明验收件的候选")
        self.assertEqual(len(classified), 1)
        item = classified[0]
        self.assertEqual(item.get("kind"), "written")
        self.assertEqual(item.get("class"), "authorized_direct_write")
        self.assertEqual(item.get("reason"), "authorized_final_written_in_window")
        evidence = item["evidence"]
        self.assertTrue(evidence.get("attributed"))
        self.assertEqual(evidence.get("author"), "execution_body")
        self.assertTrue(evidence.get("body_digest_match"), "本例 body 也在 stage 产出过同字节")
        self.assertTrue(evidence.get("mtime_is_only_a_clue"))
        basis = evidence["direct_write_basis"]
        self.assertEqual(basis.get("permission_basis"), "declared_high_risk")
        self.assertIs(basis.get("permission_declared"), True)
        self.assertEqual(basis.get("scope"), "system")
        self.assertEqual(basis.get("permission"), "danger-full-access")
        self.assertTrue(basis.get("declared"))
        self.assertIs(basis.get("snapshot_readable"), True)
        self.assertEqual(basis.get("acceptance_sha256"), _sha(b"GOOD\n"))
        self.assertEqual(basis.get("acceptance_sha256"), basis.get("live_sha256"))

    def test_classification_checks_permission_declared_itself(self) -> None:
        """分类处也逐项核权限依据，而不只信收集端的候选。"""
        now_ns = int(time.time() * 1_000_000_000)
        sha = _sha(b"GOOD\n")
        final = str(self.final)
        change = {
            "final": final,
            "kind": "written",
            "sha256": sha,
            "stat": {"mtime_ns": now_ns},
        }
        basis = {
            "permission_basis": "declared_high_risk",
            "scope": "system",
            "permission": "danger-full-access",
            "permission_declared": True,
            "declared": True,
            "snapshot_readable": True,
            "acceptance_sha256": sha,
            "target_kind": "file",
        }
        isolation = Isolation(self.home / "attempt")
        window = (time.time() - 1.0, time.time() + 1.0)
        snapshot = {final: {"sha256": _sha(b"OLD\n"), "exists": True}}

        def classify(b: dict) -> dict:
            return isolation.classify_changes(
                [change],
                window=window,
                snapshot=snapshot,
                body_digests={sha},
                direct_writes={final: b},
            )[0]

        self.assertEqual(classify(basis).get("class"), "authorized_direct_write")
        for broken in (
            dict(basis, permission_declared=False),
            dict(basis, permission_declared=None),
            dict(basis, scope="workspace"),
            dict(basis, permission="read-only"),
            dict(basis, permission_basis=""),
            dict(basis, declared=False),
            dict(basis, snapshot_readable=False),
            dict(basis, acceptance_sha256=_sha(b"OTHER\n")),
        ):
            item = classify(broken)
            self.assertEqual(
                item.get("class"), "confirmed_violation", f"basis={broken}"
            )
            self.assertEqual(item.get("reason"), "body_bytes_in_final")
            self.assertNotIn("direct_write_basis", item["evidence"])

    def test_undeclared_path_direct_write_stays_confirmed_violation(self) -> None:
        classified, candidates = self.probe(declared=False)
        self.assertEqual(candidates, {})
        self.assertEqual(classified[0].get("class"), "confirmed_violation")
        self.assertEqual(classified[0].get("reason"), "body_bytes_in_final")
        self.assertTrue(classified[0]["evidence"].get("attributed"))

    def test_missing_permission_declaration_stays_confirmed_violation(self) -> None:
        classified, candidates = self.probe(permission_declared=False)
        self.assertEqual(candidates, {})
        self.assertEqual(classified[0].get("class"), "confirmed_violation")
        self.assertEqual(classified[0].get("reason"), "body_bytes_in_final")

    def test_outside_window_stays_confirmed_violation(self) -> None:
        classified, candidates = self.probe(stale=True)
        self.assertEqual(candidates, {}, "窗口外的 stat 凭证不产生候选")
        item = classified[0]
        self.assertEqual(item.get("class"), "confirmed_violation")
        self.assertEqual(item.get("reason"), "body_bytes_in_final")
        self.assertNotIn("direct_write_basis", item["evidence"])

    def test_non_acceptance_artefact_stays_confirmed_violation(self) -> None:
        classified, candidates = self.probe(acceptance_sha=_sha(b"OTHER\n"))
        self.assertTrue(candidates, "候选存在，但验收字节不匹配")
        item = classified[0]
        self.assertEqual(item.get("class"), "confirmed_violation")
        self.assertEqual(item.get("reason"), "body_bytes_in_final")
        self.assertNotIn("direct_write_basis", item["evidence"])


class EndToEndTests(_Case):
    """提交端全链路：验收件直写 + 别处 stage 同字节，仍判 pass 且采纳现物。"""

    class _CollisionBody:
        """Writes the acceptance final directly, plus a staged copy of aux."""

        def __init__(self, final: Path, aux: Path):
            self.final = final
            self.aux = aux

        def run(self, task, attempt_dir=None, **kwargs) -> RunResult:
            self.final.parent.mkdir(parents=True, exist_ok=True)
            self.final.write_text("GOOD\n", encoding="utf-8")
            staged = Path(attempt_dir) / "_stage" / str(self.aux).lstrip("/")
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_text("GOOD\n", encoding="utf-8")
            return RunResult(exit_code=0, stdout="", stderr="")

    def test_declared_final_direct_write_is_adopted_not_rejected(self) -> None:
        dispatcher = Dispatcher(
            self.config, runner=self._CollisionBody(self.final, self.aux)
        )
        receipt = dispatcher.dispatch(
            self.card(), agent="writer", workdir=str(self.home)
        )
        self.assertTrue(receipt.get("acceptance_ok"), receipt.get("acceptance_reason"))
        self.assertEqual(receipt.get("acceptance_path"), str(self.final))
        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        self.assertEqual(receipt.get("commit"), "published")
        self.assertEqual(self.final.read_text(encoding="utf-8"), "GOOD\n")
        classes = [
            item.get("class") for item in (receipt.get("change_classification") or [])
        ]
        self.assertIn("authorized_direct_write", classes)
        self.assertNotIn("confirmed_violation", classes)
        self.assertTrue(self.events("direct_write_authorized"))
        done = self.events("done")[-1]
        self.assertNotIn("isolation_violation", (done.get("commit_reason") or ""))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
