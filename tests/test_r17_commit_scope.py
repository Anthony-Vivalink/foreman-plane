"""R17-FIX —— 清单只写一次、恢复共用登记、受管交付范围（R16-EVAL §5/§4.3/§1a）。

三组：

1. **§5 账本写放大 27.3 倍** —— 一代的**完整清单**只随**第一条**
   ``accepted_version`` 事件落盘；后面的明细不再各抄一份（旧实现把一个
   100 子项的提交写成 2,223,000 字节 —— 是父提交的 27.3 倍）。清单是
   权威，明细是冗余的：登记簿照样认得每一个子项。
2. **§4.3 恢复只补回执不登记** —— 恢复路径（committed journal 的补闭合）
   必须走**同一个**登记步骤：既有回执（``done``），也有登记
   （``accepted_version``）；有隔离标记时还消标（``final_proven``）。
3. **§1a 门禁误拒** —— ``__pycache__``、``.pyc/.pyo`` 和 ``.bak-*`` 备份
   不属于受管交付范围：期望清单与观察清单**同口径**，不会误判
   ``observe_mismatch``（9735 的 24 个缓存文件被误判）。

只使用临时目录；生产 ledger、生产资源和真实的 ``FOREMAN_HOME`` 从不被触碰。
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.accepted import AcceptedRegistry  # noqa: E402
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.isolation import (  # noqa: E402
    Isolation,
    build_write_set,
    is_managed_rel,
)
from foreman_plane.ledger import Ledger  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

TASK = "T-20261221-9737"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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

    def isolation(self, name: str = "a") -> Isolation:
        return Isolation(self.home / "attempts" / name)


# ======================================================================
# A —— §5：完整清单只写一次
# ======================================================================
class ManifestWrittenOnceTests(_Case):
    def _manifest(self, count: int = 40) -> tuple[dict, dict]:
        tree = self.production / "tree"
        tree.mkdir(parents=True, exist_ok=True)
        files = {}
        for index in range(count):
            rel = f"item-{index:03d}.md"
            (tree / rel).write_text(f"ITEM {index}\n", encoding="utf-8")
            files[rel] = _sha(f"ITEM {index}\n".encode("utf-8"))
        manifest = {str(tree): {"kind": "dir", "exists": True, "files": files}}
        version = {"files": {str(tree): {"exists": True, "sha256": None}}, "dirs": {}}
        return manifest, version

    def test_the_whole_manifest_is_written_exactly_once(self) -> None:
        """清单只在第一条 ``accepted_version`` 事件里，后面的明细不带它."""
        manifest, version = self._manifest(40)
        dispatcher = self.dispatcher()
        dispatcher._close_accepted_version(
            TASK, "a1", 1, version, manifest, commit_id="c1", actor="tester"
        )
        accepted = self.events("accepted_version")
        self.assertEqual(len(accepted), 40, "one detail event per child item")
        with_manifest = [e for e in accepted if isinstance(e.get("generation"), dict)]
        self.assertEqual(
            len(with_manifest),
            1,
            "the complete manifest must be written exactly once",
        )
        # 写放大的量级：旧实现**每条**明细都抄一份清单。
        manifest_bytes = len(json.dumps(with_manifest[0]["generation"]))
        total = sum(len(json.dumps(e)) for e in accepted)
        detail_bytes = sum(
            len(json.dumps({k: v for k, v in e.items() if k != "generation"}))
            for e in accepted
        )
        old_total = detail_bytes + len(accepted) * manifest_bytes
        self.assertLess(
            total,
            old_total / 3,
            f"the ledger grew by {total} bytes; the old shape would be "
            f"{old_total} bytes for a {manifest_bytes} byte manifest",
        )

    def test_the_registry_still_knows_every_child(self) -> None:
        """清单是权威：登记簿照样认得每一个子项（明细是冗余的）."""
        manifest, version = self._manifest(12)
        dispatcher = self.dispatcher()
        dispatcher._close_accepted_version(
            TASK, "a1", 1, version, manifest, commit_id="c1", actor="tester"
        )
        registry = AcceptedRegistry.from_events(self.ledger.events(TASK))
        items = registry.items(str(self.production / "tree"))
        self.assertEqual(len(items), 12, sorted(items))
        self.assertTrue(all(item["exists"] for item in items.values()), items)


# ======================================================================
# B —— §4.3：恢复与正常路径共用登记、消标
# ======================================================================
class RecoveryRegistersTheVersionTests(_Case):
    def _committed_journal(self, final: Path) -> dict:
        iso = self.isolation("j")
        manifest = {str(final): {"kind": "file", "exists": True, "sha256": _sha(b"NEW\n")}}
        # A journal supplies the original verdict, never an inferred pass.
        evidence = {"raw_verdict": "pass", "acceptance_ok": True}
        meta = {"task_id": TASK, "attempt_id": "a1", "epoch": 1, "evidence": evidence}
        manifest[str(final)]["closure"] = {
            "evidence_sha256": Isolation.closure_digest(evidence), "rewrite_marks": {},
            "plan_sha256": Isolation.closure_digest({str(final): _sha(b"NEW\n")}),
        }
        self.ledger.append("dispatch", TASK, attempt_id="a1", epoch=1,
                           lease_expires_at="2099-01-01T00:00:00Z")
        owner = self.dispatcher()
        version = owner._manifest_version(manifest)
        commit = owner._commit_id(TASK, "a1", 1, version)
        self.assertTrue(owner._record_published_version(TASK, "a1", 1, version, commit)[0])
        path = self.home / "commits" / "committed.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "meta": meta,
                    "phase": "committed",
                    "ops": [
                        {
                            "dst": str(final),
                            "existed": True,
                            "is_dir": False,
                            "backup": None,
                            "old_sha256": None,
                            "new_sha256": _sha(b"NEW\n"),
                            "switched": False,
                        }
                    ],
                    "temps": [],
                    "manifest": manifest,
                }
            ),
            encoding="utf-8",
        )
        card = parse_task_card(self.card(f"{final}::min_bytes=1"))
        ws = iso.bind(build_write_set(card, self.home))
        recovered = iso._recover_journal(
            path, write_set=ws, meta={"task_id": TASK}
        )
        entry = next(
            (r for r in recovered if r.get("action") == "committed_recovered"), None
        )
        self.assertIsNotNone(entry, recovered)
        return entry

    def test_the_recovery_registers_the_version_and_not_only_the_receipt(self) -> None:
        """恢复补的是「登记 + 回执」，不是只有回执（R16-EVAL §4.3）."""
        final = self.production / "out.md"
        final.write_text("NEW\n", encoding="utf-8")
        entry = self._committed_journal(final)
        dispatcher = self.dispatcher()
        dispatcher._close_recovered_journal(entry, actor="tester")
        # 回执
        done = self.events("done")
        self.assertEqual(len(done), 1, done)
        # 登记 —— 这一条以前是缺的
        accepted = self.events("accepted_version")
        self.assertTrue(
            accepted,
            "the recovery must register the accepted version, not only the receipt",
        )
        self.assertEqual(
            {e.get("final") for e in accepted},
            {str(final)},
            accepted,
        )
        self.assertEqual(
            {e.get("commit_id") for e in accepted},
            {done[0].get("commit_id")},
            "the registration binds the same commit as the receipt",
        )
        # 登记簿认得这一批的字节
        registry = AcceptedRegistry.from_events(self.ledger.events(TASK))
        item = registry.items(str(final)).get("")
        self.assertIsNotNone(item, "the recovery must register the bytes")
        self.assertTrue(item["exists"], item)
        self.assertEqual(item["sha256"], _sha(b"NEW\n"), item)


# ======================================================================
# C —— §1a：受管交付范围排除缓存与备份
# ======================================================================
class ManagedScopeTests(_Case):
    def test_the_scope_helper_rejects_caches_and_backups(self) -> None:
        self.assertTrue(is_managed_rel("report.md"))
        self.assertTrue(is_managed_rel("pkg/module.py"))
        self.assertFalse(is_managed_rel("__pycache__/module.cpython-310.pyc"))
        self.assertFalse(is_managed_rel("pkg/__pycache__/module.pyc"))
        self.assertFalse(is_managed_rel("module.pyc"))
        self.assertFalse(is_managed_rel("runner.py.bak-20261221-r13"))
        self.assertFalse(is_managed_rel("pkg/runner.py.bak-20261221-r13"))
        self.assertFalse(is_managed_rel(""))

    def test_the_expected_and_the_observed_share_one_scope(self) -> None:
        """缓存与备份不在受管范围里 —— 期望清单与观察清单同口径."""
        pkg = self.production / "pkg"
        (pkg / "__pycache__").mkdir(parents=True, exist_ok=True)
        (pkg / "keep.txt").write_text("KEEP\n", encoding="utf-8")
        (pkg / "__pycache__" / "keep.cpython-310.pyc").write_text("junk", encoding="utf-8")
        (pkg / "keep.txt.bak-20261221-r9").write_text("OLD\n", encoding="utf-8")
        card = parse_task_card(
            self.card(f"{pkg / 'report.md'}::contains=GOOD", writable=[str(pkg)])
        )
        iso = self.isolation()
        ws = iso.bind(build_write_set(card, self.home))
        iso.seed(ws, skip={str(pkg / "report.md")})
        staged = Path(next(t for t in ws.targets if t.scope).staged)
        staged.mkdir(parents=True, exist_ok=True)
        (staged / "report.md").write_text("GOOD\n", encoding="utf-8")
        frozen = iso.freeze(ws)
        entry = next(e for e in frozen.values() if e.get("kind") == "dir")
        self.assertEqual(
            sorted(entry["files"]),
            ["keep.txt"],
            "the cache and the backup must not be in the expected manifest",
        )
        # 观察口径 = 同一个范围函数：不会误判 observe_mismatch
        observed = iso._tree_manifest(pkg)
        self.assertEqual(
            sorted(observed),
            sorted(entry["files"]),
            "the observed scope must be the same as the expected one",
        )
        self.assertEqual(iso.verify_frozen(ws, frozen), [], "no observe mismatch")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
