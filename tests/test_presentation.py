"""结果组装与展示（P2-1 / 第七章表 5）：占位、母块拼装、视图切换、复制、导出、改字与附件。"""
from __future__ import annotations

import unittest

from screenshot_translator.config import AppConfig
from screenshot_translator.models import BlockStatus, TextBlock, TranslationResult
from screenshot_translator.presentation import (PH_FAILED, PH_REVIEW, PH_SENSITIVE, PH_SKIPPED,
                                               DisplayModel, PresentationModule)


def make(config=None):
    return PresentationModule(config or AppConfig())


class AssembleTest(unittest.TestCase):
    def test_status_and_placeholder_per_block(self):
        p = make()
        blocks = [
            TextBlock("b-001", text="OK block", reading_order=0),
            TextBlock("b-002", text="failed block", reading_order=1),
            TextBlock("b-003", text="already zh", lang="zh", reading_order=2),
            TextBlock("b-004", text="review block", reading_order=3),
            TextBlock("b-005", text="sensitive block", reading_order=4, sensitive=True),
            TextBlock("b-006", text="watermark", block_type="watermark", reading_order=0),
        ]
        results = {
            "b-001": TranslationResult("b-001", "译文1", BlockStatus.SUCCESS.value),
            "b-002": TranslationResult("b-002", "", BlockStatus.FAILED.value, fail_reason="timeout", retryable=True),
            "b-003": TranslationResult("b-003", "", BlockStatus.SKIPPED.value),
            "b-004": TranslationResult("b-004", "译文4", BlockStatus.SUCCESS.value),
            "b-005": TranslationResult("b-005", "", BlockStatus.SKIPPED.value),
        }
        verdict = type("V", (), {"low_conf_blocks": ["b-004"]})()
        model = p.assemble(blocks, results, verdict)
        items = {it.block_id: it for it in model.items}
        self.assertNotIn("b-006", items)                      # 水印不进入阅读序展示
        self.assertEqual([it.block_id for it in model.items], ["b-001", "b-002", "b-003", "b-004", "b-005"])
        self.assertEqual((items["b-001"].status, items["b-001"].placeholder), ("success", ""))
        self.assertEqual((items["b-002"].status, items["b-002"].placeholder), ("failed", PH_FAILED))
        self.assertTrue(items["b-002"].retryable)
        self.assertEqual(items["b-002"].fail_reason, "timeout")
        self.assertEqual((items["b-003"].status, items["b-003"].placeholder), ("skipped", PH_SKIPPED))
        self.assertEqual((items["b-004"].status, items["b-004"].placeholder), ("success", PH_REVIEW))
        self.assertEqual((items["b-005"].status, items["b-005"].placeholder), ("skipped", PH_SENSITIVE))
        self.assertTrue(items["b-005"].sensitive)
        # 失败/跳过的块保留原文，不隐藏、不跳位
        self.assertEqual(items["b-002"].original, "failed block")
        self.assertEqual(items["b-003"].original, "already zh")

    def test_reading_order_sorting(self):
        p = make()
        blocks = [TextBlock("b-001", text="second", reading_order=1),
                  TextBlock("b-002", text="first", reading_order=0)]
        model = p.assemble(blocks, {})
        self.assertEqual([it.block_id for it in model.items], ["b-002", "b-001"])

    def test_partial_parent_folded_placeholder(self):
        p = make()
        parent = TextBlock("b-001", text="long text", reading_order=0, segments=2)
        kids = [TextBlock("b-001#1", parent_id="b-001", text="seg1", reading_order=0),
                TextBlock("b-001#2", parent_id="b-001", text="seg2", reading_order=0)]
        results = {
            "b-001": TranslationResult("b-001", "译文1", BlockStatus.PARTIAL.value, "timeout", True),
            "b-001#1": TranslationResult("b-001#1", "译文1", BlockStatus.SUCCESS.value),
            "b-001#2": TranslationResult("b-001#2", "", BlockStatus.FAILED.value, "timeout", True),
        }
        model = p.assemble([parent] + kids, results)
        it = model.items[0]
        self.assertEqual(it.status, BlockStatus.PARTIAL.value)
        self.assertEqual(it.placeholder, PH_FAILED)
        self.assertEqual(it.segments_expected, 2)
        self.assertEqual(it.segments_received, 1)
        self.assertEqual(it.translated, "译文1")              # 已得片段，折叠在占位内可展开

    def test_complete_segments_assemble_by_index(self):
        p = make()
        parent = TextBlock("b-001", text="long", reading_order=0, segments=2)
        kids = [TextBlock("b-001#2", parent_id="b-001", text="seg2"),
                TextBlock("b-001#1", parent_id="b-001", text="seg1")]
        results = {
            "b-001": TranslationResult("b-001", "", BlockStatus.SUCCESS.value),
            "b-001#1": TranslationResult("b-001#1", "第一段", BlockStatus.SUCCESS.value),
            "b-001#2": TranslationResult("b-001#2", "第二段", BlockStatus.SUCCESS.value),
        }
        model = p.assemble([parent] + kids, results)
        it = model.items[0]
        self.assertEqual(it.status, "success")
        self.assertEqual(it.translated, "第一段\n第二段")        # 严格按段序，不按传入顺序

    def test_missing_segment_marks_parent_partial_even_if_parent_result_claims_success(self):
        p = make()
        parent = TextBlock("b-001", text="long", reading_order=0, segments=2)
        kids = [TextBlock("b-001#1", parent_id="b-001", text="s1"),
                TextBlock("b-001#2", parent_id="b-001", text="s2")]
        results = {
            "b-001": TranslationResult("b-001", "半截", BlockStatus.SUCCESS.value),
            "b-001#1": TranslationResult("b-001#1", "段1", BlockStatus.SUCCESS.value),
            "b-001#2": TranslationResult("b-001#2", "", BlockStatus.FAILED.value, "unavailable", True),
        }
        it = p.assemble([parent] + kids, results).items[0]
        self.assertEqual(it.status, "partial")
        self.assertEqual(it.placeholder, PH_FAILED)
        self.assertEqual(it.segments_received, 1)


class ViewAndActionTest(unittest.TestCase):
    def setUp(self):
        self.p = make()
        self.model = DisplayModel(items=[])
        self.model = self.p.assemble(
            [TextBlock("b-001", text="Hello", reading_order=0),
             TextBlock("b-002", text="World", reading_order=1)],
            {"b-001": TranslationResult("b-001", "你好", "success"),
             "b-002": TranslationResult("b-002", "", "failed", "timeout", True)})

    def test_view_switch_keeps_locate_and_expand(self):
        p = self.p
        p.locate(self.model, "b-002")
        p.toggle_expand(self.model, "b-002")
        p.set_view(self.model, "overlay")
        self.assertEqual(self.model.view, "overlay")
        self.assertEqual(self.model.active_block_id, "b-002")
        self.assertTrue(self.model.expanded["b-002"])
        with self.assertRaises(ValueError):
            p.set_view(self.model, "split")

    def test_locate_returns_same_block(self):
        it = self.p.locate(self.model, "b-001")
        self.assertEqual(it.block_id, "b-001")
        self.assertIsNone(self.p.locate(self.model, "b-999"))

    def test_copy_rules(self):
        self.assertEqual(self.p.copy_item(self.model, "b-001"), "你好")
        self.assertEqual(self.p.copy_item(self.model, "b-002"), "World")   # 失败只复制原文
        self.assertEqual(self.p.copy_item(self.model, "nope"), "")

    def test_export_modes(self):
        model = self.model
        bilingual = self.p.export(model, "bilingual_doc")
        self.assertIn("你好", bilingual)
        self.assertIn("World %s" % PH_FAILED, bilingual)
        plain = self.p.export(model, "plain_translation")
        self.assertIn("你好", plain)
        self.assertIn("World", plain)
        self.assertNotIn(PH_FAILED, plain)

    def test_edit_original_keeps_id_rescans_sensitive(self):
        blocks = [TextBlock("b-001", text="call 13812345678", reading_order=0)]
        self.p.privacy.scan_blocks(blocks)
        model = self.p.assemble(blocks, {})
        block = blocks[0]
        self.p.edit_original(model, block, "call [打码]")
        self.assertFalse(block.sensitive)
        self.assertEqual(model.items[0].original, "call [打码]")
        self.assertFalse(model.items[0].sensitive)
        self.assertEqual(model.items[0].block_id, "b-001")     # 沿用原块 ID

    def test_partial_copy_returns_empty(self):
        parent = TextBlock("b-001", text="long", reading_order=0, segments=2)
        kids = [TextBlock("b-001#1", parent_id="b-001", text="s1"),
                TextBlock("b-001#2", parent_id="b-001", text="s2")]
        results = {"b-001#1": TranslationResult("b-001#1", "段1", "success"),
                   "b-001#2": TranslationResult("b-001#2", "", "failed", "timeout", True)}
        model = self.p.assemble([parent] + kids, results)
        self.assertEqual(model.items[0].status, "partial")
        self.assertEqual(self.p.copy_item(model, "b-001"), "")   # 不提供"复制整块"


if __name__ == "__main__":
    unittest.main()