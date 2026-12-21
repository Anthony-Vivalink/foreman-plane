"""R18-EVAL §4 新增回归 B（未重写子项误销标）—— 钉住，已知遗留。

父目录只登记清单、并不真正重写某个子项，却用闭合时的最新标记序号
（``final_proven(mark_seq=1)``）把「seed 之后才到、本批没碰过」的子项
标记消掉；后继不重写它也能读到旧字节、依赖 True。

**本轮不修**：这属于 §7 第 2 条「区分实际写集和沿用清单、冻结起始标记
序号」，卡的边界明令本轮不做。此处用 ``expectedFailure`` 把它钉住，
让它在 R20 修好后自动变成 ``unexpectedSuccess`` 提醒收口，绝不悄悄丢失。

只用合成事件，不触碰生产账本。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from foreman_plane.accepted import fold_source_proof, normalise_resource  # noqa: E402

CHILD = "/x/tree/item.md"
PARENT = "/x/tree"


class KnownRegressionB(unittest.TestCase):
    @unittest.expectedFailure
    def test_parent_manifest_must_not_clear_a_child_mark_it_did_not_rewrite(self) -> None:
        """父目录只发布报告、沿用子项清单，不得消掉后到的子项标记。"""
        events = [
            # 子项在 seed 之后被标为未证明（后到事件，本批没碰过它）。
            {"event": "final_unproven", "final": CHILD, "sha256": None},
            # 父目录 B 只登记清单，子项只是沿用，不是本批重写。
            {
                "event": "accepted_generation",
                "final": PARENT,
                "manifest": {
                    "kind": "dir",
                    "exists": True,
                    "items": {
                        "item.md": {
                            "item_path": CHILD,
                            "sha256": "NEW",
                            "exists": True,
                        }
                    },
                },
                "commit_id": "c2",
            },
            # B 的闭合按最新标记序号消标 —— 这正是误销标。
            {"event": "final_proven", "final": CHILD, "mark_seq": 1, "commit_id": "c2"},
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(
            normalise_resource(CHILD),
            marks,
            "父目录没重写这个子项，就不许消掉它的标记（§7-2 待修）",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
