"""R16-FIX — 来源证明按资源和整批生效、缺证即停 (R15-EVAL §6 第 1 条).

这些是**单元**测试：它们直接折叠账本事件，检查登记簿的行为 ——
不依赖整个调度流程，所以跑得快，也把「登记是原子的」这件事钉死在
单元层面。
"""

from __future__ import annotations

import os
import tempfile
import unittest

from foreman_plane.accepted import (
    AcceptedRegistry,
    fold_source_proof,
    normalise_resource,
)


def _event(**fields):
    record = {"event": "accepted_version", "source": "published_commit"}
    record.update(fields)
    return record


class CompleteManifestTests(unittest.TestCase):
    """§6-1「含存在性/空树的完整代际清单」."""

    def test_the_manifest_registers_every_final_of_the_batch(self):
        tree = os.path.join(tempfile.gettempdir(), "r16-tree")
        report = os.path.join(tempfile.gettempdir(), "r16-report.md")
        generation = {
            "finals": {
                normalise_resource(tree): {
                    "kind": "dir",
                    "exists": True,
                    "items": {"item.md": {"sha256": "a" * 64, "exists": True}},
                },
                normalise_resource(report): {
                    "kind": "file",
                    "exists": True,
                    "items": {"": {"sha256": "b" * 64, "exists": True}},
                },
            }
        }
        registry = AcceptedRegistry.from_events(
            [
                _event(
                    final=tree,
                    kind="dir_item",
                    rel="item.md",
                    sha256="a" * 64,
                    exists=True,
                    commit_id="c1",
                    generation=generation,
                )
            ]
        )
        # 只有第一条明细落盘 —— 清单已经让**整批**登记了：另一半的明细
        # 还没写，不等于另一半没有版本。
        self.assertEqual(
            sorted(registry.items(report).keys()), [""],
        )
        self.assertEqual(registry.items(report)[""]["sha256"], "b" * 64)
        self.assertEqual(registry.items(tree)["item.md"]["sha256"], "a" * 64)
        self.assertEqual(registry.commit_id(report), "c1")
        self.assertEqual(registry.commit_id(tree), "c1")

    def test_the_detail_events_of_the_same_commit_are_not_registered_twice(self):
        report = os.path.join(tempfile.gettempdir(), "r16-once.md")
        generation = {
            "finals": {
                normalise_resource(report): {
                    "kind": "file",
                    "exists": True,
                    "items": {"": {"sha256": "c" * 64, "exists": True}},
                }
            }
        }
        registry = AcceptedRegistry.from_events(
            [
                _event(
                    final=report,
                    rel="",
                    sha256="c" * 64,
                    exists=True,
                    commit_id="c1",
                    generation=generation,
                ),
                _event(
                    final=report,
                    rel="",
                    sha256="c" * 64,
                    exists=True,
                    commit_id="c1",
                    generation=generation,
                ),
            ]
        )
        versions = registry.item_versions[normalise_resource(report)]
        self.assertEqual(len(versions), 1)

    def test_an_empty_tree_leaves_no_item_but_the_tree_is_known(self):
        tree = os.path.join(tempfile.gettempdir(), "r16-empty")
        generation = {
            "finals": {
                normalise_resource(tree): {
                    "kind": "dir",
                    "exists": True,
                    "items": {},
                }
            }
        }
        registry = AcceptedRegistry.from_events(
            [
                _event(
                    final=tree,
                    kind="dir",
                    rel="",
                    sha256=None,
                    exists=True,
                    commit_id="c1",
                    generation=generation,
                )
            ]
        )
        self.assertTrue(registry.has_history(tree))
        self.assertEqual(registry.items(tree), {})

    def test_a_deleted_item_is_recorded_as_not_existing(self):
        tree = os.path.join(tempfile.gettempdir(), "r16-deleted")
        key = normalise_resource(tree)
        first = {
            "finals": {
                key: {
                    "kind": "dir",
                    "exists": True,
                    "items": {"gone.md": {"sha256": "d" * 64, "exists": True}},
                }
            }
        }
        second = {
            "finals": {
                key: {
                    "kind": "dir",
                    "exists": True,
                    "items": {},
                }
            }
        }
        registry = AcceptedRegistry.from_events(
            [
                _event(final=tree, rel="gone.md", sha256="d" * 64, commit_id="c1", generation=first),
                _event(final=tree, rel="", sha256=None, commit_id="c2", generation=second),
            ]
        )
        items = registry.items(tree)
        self.assertFalse(items["gone.md"]["exists"])

    def test_an_item_that_appears_in_the_live_tree_is_a_difference(self):
        tree = os.path.join(tempfile.gettempdir(), "r16-appear")
        key = normalise_resource(tree)
        generation = {
            "finals": {
                key: {
                    "kind": "dir",
                    "exists": True,
                    "items": {"kept.md": {"sha256": "e" * 64, "exists": True}},
                }
            }
        }
        registry = AcceptedRegistry.from_events(
            [_event(final=tree, rel="kept.md", sha256="e" * 64, commit_id="c1", generation=generation)]
        )
        live = {
            "kept.md": {"sha256": "e" * 64, "exists": True},
            "smuggled.md": {"sha256": "f" * 64, "exists": True},
        }
        diffs = registry.compare(tree, live)
        kinds = {(item["rel"], item["kind"]) for item in diffs}
        self.assertIn(("smuggled.md", "added"), kinds)


class SourceProofTests(unittest.TestCase):
    """§6-1「消标要绑定同资源的提交与标记序号」「一次一致读账」."""

    def test_a_mark_is_only_cleared_by_the_same_commit_and_sequence(self):
        report = os.path.join(tempfile.gettempdir(), "r16-mark.md")
        key = normalise_resource(report)
        events = [
            _event(final=report, rel="", sha256="1" * 64, commit_id="c1"),
            {"event": "final_unproven", "final": report, "sha256": "9" * 64, "reason": "x"},
            # 序号不对：什么也消不掉
            {
                "event": "final_proven",
                "final": report,
                "commit_id": "c1",
                "mark_seq": 99,
            },
            # 序号对，但这个提交**没有**在标记之后写过这个资源
            {
                "event": "final_proven",
                "final": report,
                "commit_id": "c2",
                "mark_seq": 1,
            },
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(key, marks)

    def test_the_same_commit_clears_the_mark_it_owes(self):
        report = os.path.join(tempfile.gettempdir(), "r16-clear.md")
        key = normalise_resource(report)
        events = [
            {"event": "final_unproven", "final": report, "sha256": "9" * 64, "reason": "x"},
            _event(final=report, rel="", sha256="1" * 64, commit_id="c1"),
            {
                "event": "final_proven",
                "final": report,
                "commit_id": "c1",
                "mark_seq": 1,
            },
        ]
        _registry, marks = fold_source_proof(events)
        self.assertNotIn(key, marks)

    def test_one_read_gives_the_registry_and_the_marks(self):
        report = os.path.join(tempfile.gettempdir(), "r16-once-read.md")
        events = [
            _event(final=report, rel="", sha256="1" * 64, commit_id="c1"),
            {"event": "final_unproven", "final": report, "sha256": "9" * 64, "reason": "x"},
        ]
        registry, marks = fold_source_proof(events)
        self.assertTrue(registry.has_history(report))
        self.assertIn(normalise_resource(report), marks)


class IdentityTests(unittest.TestCase):
    """§6-1「锁与登记共用同一个资源身份」「父子声明投影到同一子项」."""

    def test_a_symlinked_declaration_is_one_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "real.md")
            link = os.path.join(tmp, "link.md")
            with open(real, "w", encoding="utf-8") as handle:
                handle.write("x")
            os.symlink(real, link)
            self.assertEqual(normalise_resource(real), normalise_resource(link))

    def test_a_child_accepted_on_its_own_is_the_same_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = os.path.join(tmp, "tree")
            os.makedirs(tree, exist_ok=True)
            child = os.path.join(tree, "item.md")
            with open(child, "w", encoding="utf-8") as handle:
                handle.write("x")
            registry = AcceptedRegistry.from_events(
                [_event(final=child, rel="", sha256="a" * 64, commit_id="c1")]
            )
            # 父目录看到的那个子项，就是这个孩子自己。
            self.assertEqual(registry.items(tree)["item.md"]["sha256"], "a" * 64)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
