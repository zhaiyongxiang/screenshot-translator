"""文本识别与版面分析（P0-2）：块 ID / 阅读序 / 块类型 / 长块切分 / 母块与子块关系。"""
from __future__ import annotations

import unittest

from screenshot_translator.config import AppConfig, Thresholds
from screenshot_translator.models import TextBlock
from screenshot_translator.preprocess import PreprocessedImage
from screenshot_translator.recognition import (JsonRecognizer, RecognitionModule, resplit_text)
from tests.helpers import StubRecognizer
from PIL import Image


def preprocessed():
    return PreprocessedImage(image=Image.new("RGB", (10, 10)), width=10, height=10, fmt="PNG")


class RecognitionStructureTest(unittest.TestCase):
    def _module(self, items, **threshold_overrides):
        cfg = AppConfig.from_dict(threshold_overrides)
        return RecognitionModule(cfg, StubRecognizer(items))

    def test_block_ids_sequential_and_immutable_fields(self):
        m = self._module([
            {"bbox": [0, 0, 100, 20], "text": "Title", "lang": "en", "confidence": 0.98, "block_type": "title"},
            {"bbox": [0, 40, 200, 20], "text": "Body", "lang": "en", "confidence": 0.9, "block_type": "paragraph"},
        ])
        blocks = m.recognize(preprocessed())
        self.assertEqual([b.block_id for b in blocks], ["b-001", "b-002"])
        self.assertEqual([b.reading_order for b in blocks], [0, 1])
        b = blocks[0]
        # 表 3 的 11 个字段齐备
        d = b.to_dict()
        self.assertEqual(set(d.keys()), {"block_id", "parent_id", "block_type", "bbox", "text", "lines",
                                         "lang", "confidence", "reading_order", "sensitive", "segments"})
        self.assertEqual(d["lines"], ["Title"])
        self.assertFalse(d["sensitive"])        # 识别层不判敏感，由隐私模块回填

    def test_reading_order_multi_column(self):
        # 两栏排版：输入顺序是"左栏行1、右栏行1、左栏行2、右栏行2"
        # 正确阅读序：左栏行1 → 左栏行2 → 右栏行1 → 右栏行2
        items = [
            {"bbox": [0, 0, 300, 20], "text": "L1", "confidence": 0.95},
            {"bbox": [400, 0, 300, 20], "text": "R1", "confidence": 0.95},
            {"bbox": [0, 60, 300, 20], "text": "L2", "confidence": 0.95},
            {"bbox": [400, 60, 300, 20], "text": "R2", "confidence": 0.95},
        ]
        blocks = self._module(items).recognize(preprocessed())
        self.assertEqual([b.text for b in blocks], ["L1", "L2", "R1", "R2"])
        self.assertEqual([b.reading_order for b in blocks], [0, 1, 2, 3])

    def test_watermark_not_in_reading_order(self):
        items = [
            {"bbox": [700, 400, 100, 20], "text": "DRAFT", "confidence": 0.5, "block_type": "watermark"},
            {"bbox": [0, 0, 200, 20], "text": "Real content", "confidence": 0.95},
        ]
        blocks = self._module(items).recognize(preprocessed())
        wm = next(b for b in blocks if b.block_type == "watermark")
        real = next(b for b in blocks if b.block_type == "paragraph")
        self.assertEqual(wm.reading_order, 0)
        self.assertEqual(real.reading_order, 0)      # 水印不占阅读序编号

    def test_empty_result_counts_no_text(self):
        m = self._module([])
        blocks = m.recognize(preprocessed())
        self.assertEqual(blocks, [])
        self.assertEqual(m.metrics.failed, 1)
        self.assertEqual(m.metrics.reason_buckets.get("no_text"), 1)

    def test_long_block_split_segments_and_ids(self):
        long_text = "\n".join("line %02d " % i + "x" * 40 for i in range(20))
        m = self._module([{"bbox": [0, 0, 400, 600], "text": long_text, "confidence": 0.95}],
                         max_block_chars=200)
        blocks = m.recognize(preprocessed())
        parents = [b for b in blocks if not b.is_segment]
        kids = [b for b in blocks if b.is_segment]
        self.assertEqual(len(parents), 1)
        parent = parents[0]
        self.assertEqual(parent.segments, len(kids))
        self.assertGreater(parent.segments, 1)
        self.assertEqual([k.block_id for k in kids],
                         ["b-001#%d" % i for i in range(1, len(kids) + 1)])
        self.assertTrue(all(k.parent_id == "b-001" for k in kids))
        # 母块保留完整原文，子块拼回去等于原文
        self.assertEqual("\n".join(k.text for k in kids).replace("\n", ""),
                         parent.text.replace("\n", ""))
        self.assertTrue(all(len(k.text) <= 200 for k in kids))
        self.assertIn("text_split", m.events)

    def test_resplit_text_keeps_parent_id(self):
        parent = TextBlock("b-002", text="short", segments=1)
        out = resplit_text(parent, "y" * 500, max_chars=200)
        self.assertEqual(out[0] is parent, True)
        self.assertEqual(parent.segments, 3)
        self.assertEqual([b.block_id for b in out], ["b-002", "b-002#1", "b-002#2", "b-002#3"])
        self.assertEqual(len(out[1].text), 200)
        # 缩短回单段：segments 复位
        out2 = resplit_text(parent, "tiny", max_chars=200)
        self.assertEqual([b.block_id for b in out2], ["b-002"])
        self.assertEqual(parent.segments, 1)


class JsonRecognizerTest(unittest.TestCase):
    def test_reads_blocks_from_json_file(self):
        import json
        import os
        import tempfile
        data = [{"bbox": [1, 2, 3, 4], "text": "Hi", "lang": "en", "confidence": 0.9,
                 "block_type": "button"}]
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            raw = JsonRecognizer(path).recognize(preprocessed())
            self.assertEqual(raw[0]["text"], "Hi")
            self.assertEqual(raw[0]["confidence"], 0.9)
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()