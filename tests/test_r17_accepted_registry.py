"""R17-FIX — 登记簿的跨根删除、消标边界与旧账迁移 (R16-EVAL §4.4/§4.5/§5).

这些是**单元**测试：直接折叠账本事件，检查登记簿的行为。

三组：

1. **跨根删除 + 空树版本**（§4.4）—— 删除按**子项身份**记账：一个先被
   **独立**接受（作为自己的 final）、后被**父目录**的整版清单删掉的子项，
   必须被记为 ``exists=False``；两次连续的空树登记要报**最新**的提交号。
2. **消标的合成边界**（§4.5）—— 消标只认**同一个子项**上、落在「打标」与
   「消标」**之间**、且**没有被撤销**的写入。
3. **旧账迁移**（§5）—— 旧形状（「消标不带 ``mark_seq``」）只有在**显式**
   迁移之后才被认；迁移是**幂等**的，而且**保守**。
"""

from __future__ import annotations

import os
import tempfile
import unittest

from foreman_plane.accepted import (
    AcceptedRegistry,
    fold_source_proof,
    migrate_legacy_events,
    normalise_resource,
)


def _version(**fields):
    """一条 ``accepted_version`` 明细事件."""
    record = {"event": "accepted_version", "source": "published_commit"}
    record.update(fields)
    return record


def _generation(final, items, commit_id, kind="dir"):
    """一条 ``accepted_generation`` 整版清单事件."""
    return {
        "event": "accepted_generation",
        "final": final,
        "manifest": {"kind": kind, "exists": True, "items": items},
        "commit_id": commit_id,
    }


def _mark(final, sha256="9" * 64):
    """一条「未证明」标记事件."""
    return {
        "event": "final_unproven",
        "final": final,
        "sha256": sha256,
        "reason": "unproven_previous_attempt",
    }


def _unmark(final, commit_id, mark_seq=None):
    """一条「已证明」消标事件."""
    record = {
        "event": "final_proven",
        "final": final,
        "commit_id": commit_id,
    }
    if mark_seq is not None:
        record["mark_seq"] = mark_seq
    return record


class CrossRootDeletionTests(unittest.TestCase):
    """§4.4「跨根删除 + 空树版本」."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.tree = os.path.join(self.root, "tree")
        self.item = os.path.join(self.tree, "item.md")
        os.makedirs(self.tree)
        with open(self.item, "w", encoding="utf-8") as handle:
            handle.write("old bytes")

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_child_deleted_through_the_parent_is_recorded_as_gone(self):
        """a1 独立接受子文件；a2 声明父目录（空树）—— 子项必须记为删除."""
        events = [
            # a1：子文件被**独立**接受（它自己的 final）
            _version(final=self.item, rel="", sha256="a" * 64, exists=True, commit_id="c1"),
            # a2：父目录的整版清单里**没有**这个子项了（空树）
            _generation(self.tree, {}, "c2"),
        ]
        registry = AcceptedRegistry.from_events(events)

        items = registry.items(self.tree)
        self.assertIn("item.md", items, "子项必须出现在父目录的清单里")
        self.assertFalse(
            items["item.md"]["exists"],
            "父目录的整版清单删掉的子项必须记为不存在（旧字节不能留在登记簿里）",
        )
        # 同一个子项，从它自己的 final 看也是「不存在」
        own = registry.items(self.item)
        self.assertIn("", own)
        self.assertFalse(own[""]["exists"])

    def test_the_old_bytes_are_not_proven_any_more(self):
        """删除之后，旧字节不再算「已证明」."""
        events = [
            _version(final=self.item, rel="", sha256="a" * 64, exists=True, commit_id="c1"),
            _generation(self.tree, {}, "c2"),
        ]
        registry = AcceptedRegistry.from_events(events)
        self.assertNotIn(normalise_resource(self.item), registry.prove_map())

    def test_a_later_generation_that_readds_other_bytes_is_a_change(self):
        """a3 把旧字节放回来 → 登记簿认得这是**变化**."""
        events = [
            _version(final=self.item, rel="", sha256="a" * 64, exists=True, commit_id="c1"),
            _generation(self.tree, {}, "c2"),
            _version(final=self.item, rel="", sha256="b" * 64, exists=True, commit_id="c3"),
        ]
        registry = AcceptedRegistry.from_events(events)

        # 删除之后又被重新接受：子项又存在了，摘要换了
        own = registry.items(self.item)[""]
        self.assertTrue(own["exists"])
        self.assertEqual("b" * 64, own["sha256"])

        diffs = registry.compare(self.item, {"": {"sha256": "b" * 64, "exists": True}})
        self.assertEqual([], diffs, "同样的字节不该有差异")

        diffs = registry.compare(self.item, {"": {"sha256": "c" * 64, "exists": True}})
        self.assertEqual(["changed"], [diff["kind"] for diff in diffs])

    def test_two_empty_trees_report_the_newest_commit(self):
        """两次连续的空树登记 → 报**最新**的提交号（不是最早的那个）."""
        events = [
            _generation(self.tree, {}, "c1"),
            _generation(self.tree, {}, "c2"),
        ]
        registry = AcceptedRegistry.from_events(events)
        self.assertEqual("c2", registry.commit_id(self.tree))

    def test_a_revoked_generation_is_skipped_by_the_commit_id(self):
        """被撤销的那一代不算数."""
        events = [
            _generation(self.tree, {}, "c1"),
            _generation(self.tree, {}, "c2"),
            {"event": "accepted_revoked", "commit_id": "c2"},
        ]
        registry = AcceptedRegistry.from_events(events)
        self.assertEqual("c1", registry.commit_id(self.tree))


class UnmarkBoundaryTests(unittest.TestCase):
    """§4.5「消标的合成边界」."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.report = os.path.join(self.root, "report.md")
        with open(self.report, "w", encoding="utf-8") as handle:
            handle.write("bytes")
        self.tree = os.path.join(self.root, "tree")
        os.makedirs(self.tree)
        self.child = os.path.join(self.tree, "item.md")
        with open(self.child, "w", encoding="utf-8") as handle:
            handle.write("child")

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_registration_after_the_unmark_cannot_clear_the_mark(self):
        """打标 → 消标 → **后来**的登记（同一个提交号）→ 标记必须留着."""
        events = [
            _mark(self.report),
            _unmark(self.report, "c2", mark_seq=1),
            _version(final=self.report, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(normalise_resource(self.report), marks)

    def test_a_registration_between_the_mark_and_the_unmark_clears_it(self):
        """打标 → 登记 → 消标（序号对、同一个子项）→ 标记被消掉."""
        events = [
            _mark(self.report),
            _version(final=self.report, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.report, "c2", mark_seq=1),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertNotIn(normalise_resource(self.report), marks)

    def test_the_parent_directory_is_not_the_same_item(self):
        """子文件上的标记，不会被父目录的一次登记消掉."""
        events = [
            _mark(self.child),
            _version(final=self.tree, rel="other.md", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.child, "c2", mark_seq=1),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(normalise_resource(self.child), marks)

    def test_a_child_registration_is_not_the_parent_item_either(self):
        """父目录上的标记，也不会被子文件的一次登记消掉（反过来也一样）."""
        events = [
            _mark(self.tree),
            _version(final=self.child, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.tree, "c2", mark_seq=1),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(normalise_resource(self.tree), marks)

    def test_the_same_item_still_clears_the_mark(self):
        """同一个子项上的登记仍然能消掉标记（规则没有被放松过头）."""
        events = [
            _mark(self.child),
            _version(final=self.child, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.child, "c2", mark_seq=1),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertNotIn(normalise_resource(self.child), marks)

    def test_a_revoked_commit_cannot_clear_the_mark(self):
        """被撤销的提交写的版本不算证据."""
        events = [
            _mark(self.report),
            _version(final=self.report, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            {"event": "accepted_revoked", "commit_id": "c2"},
            _unmark(self.report, "c2", mark_seq=1),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(normalise_resource(self.report), marks)

    def test_a_wrong_sequence_clears_nothing(self):
        """序号不对 → 什么也消不掉（R16 的规则不许被放松）."""
        events = [
            _mark(self.report),
            _version(final=self.report, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.report, "c2", mark_seq=99),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(normalise_resource(self.report), marks)

    def test_a_lone_proven_event_clears_nothing(self):
        """没有提交绑定的消标事件不认."""
        events = [
            _mark(self.report),
            _unmark(self.report, "", mark_seq=1),
        ]
        _registry, marks = fold_source_proof(events)
        self.assertIn(normalise_resource(self.report), marks)


class LegacyMigrationTests(unittest.TestCase):
    """§5「旧账兼容退化」—— 迁移是**显式**的，而且保守."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.report = os.path.join(self.root, "report.md")
        with open(self.report, "w", encoding="utf-8") as handle:
            handle.write("bytes")

    def tearDown(self):
        self._tmp.cleanup()

    def _legacy(self):
        """旧形状：打标 → 同资源的登记 c2 → 带着 c2 但**不带** mark_seq 的消标."""
        return [
            _mark(self.report),
            _version(final=self.report, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.report, "c2"),
        ]

    def test_the_legacy_shape_needs_the_explicit_migration(self):
        events = self._legacy()
        _registry, marks = fold_source_proof(events)
        self.assertIn(
            normalise_resource(self.report),
            marks,
            "默认（migrate=False）不认旧形状：它什么也消不掉",
        )
        _registry, marks = fold_source_proof(events, migrate=True)
        self.assertNotIn(
            normalise_resource(self.report),
            marks,
            "显式迁移之后，旧账里已经关闭的资源不能被重新冻上",
        )

    def test_the_migration_is_idempotent(self):
        once = migrate_legacy_events(self._legacy())
        twice = migrate_legacy_events(once)
        self.assertEqual(once, twice)

    def test_a_legacy_unmark_without_an_intervening_write_clears_nothing(self):
        """标记与消标**之间**没有同子项的写入 → 迁移也不认."""
        events = [
            _mark(self.report),
            _unmark(self.report, "c2"),
        ]
        migrated = migrate_legacy_events(events)
        self.assertEqual(events, migrated, "不合法的旧事件原样不动")
        _registry, marks = fold_source_proof(events, migrate=True)
        self.assertIn(normalise_resource(self.report), marks)

    def test_a_legacy_unmark_with_a_foreign_write_clears_nothing(self):
        """写入发生在**别的**资源上 → 不是同一个子项."""
        other = os.path.join(self.root, "other.md")
        with open(other, "w", encoding="utf-8") as handle:
            handle.write("other")
        events = [
            _mark(self.report),
            _version(final=other, rel="", sha256="a" * 64, exists=True, commit_id="c2"),
            _unmark(self.report, "c2"),
        ]
        migrated = migrate_legacy_events(events)
        self.assertEqual(events, migrated)
        _registry, marks = fold_source_proof(events, migrate=True)
        self.assertIn(normalise_resource(self.report), marks)

    def test_the_migration_marks_covered_detail_events(self):
        """同一提交的完整清单已经落盘 → 旧的明细事件被标成「已覆盖」."""
        tree = os.path.join(self.root, "tree")
        os.makedirs(tree)
        events = [
            _version(
                final=tree,
                rel="item.md",
                sha256="a" * 64,
                exists=True,
                commit_id="c1",
                generation={
                    "finals": {
                        normalise_resource(tree): {
                            "kind": "dir",
                            "exists": True,
                            "items": {"item.md": {"sha256": "a" * 64, "exists": True}},
                        }
                    }
                },
            ),
            _version(final=tree, rel="item.md", sha256="a" * 64, exists=True, commit_id="c1"),
        ]
        migrated = migrate_legacy_events(events)
        self.assertTrue(migrated[-1].get("covered"))
        # 幂等
        self.assertEqual(migrated, migrate_legacy_events(migrated))

    def test_a_covered_detail_keeps_the_version_of_the_manifest(self):
        """标成「已覆盖」的明细不丢版本：清单才是权威."""
        tree = os.path.join(self.root, "tree")
        os.makedirs(tree)
        events = [
            _version(
                final=tree,
                rel="item.md",
                sha256="a" * 64,
                exists=True,
                commit_id="c1",
                generation={
                    "finals": {
                        normalise_resource(tree): {
                            "kind": "dir",
                            "exists": True,
                            "items": {"item.md": {"sha256": "a" * 64, "exists": True}},
                        }
                    }
                },
            ),
            _version(final=tree, rel="item.md", sha256="a" * 64, exists=True, commit_id="c1"),
        ]
        migrated = migrate_legacy_events(events)
        registry = AcceptedRegistry.from_events(migrated)
        items = registry.items(tree)
        self.assertIn("item.md", items)
        self.assertEqual("a" * 64, items["item.md"]["sha256"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
