"""质量门（P0-4 / P1-5）：阈值口径、无文字、待确认状态机与 60 秒超时。"""
from __future__ import annotations

import time
import unittest

from screenshot_translator.config import AppConfig
from screenshot_translator.models import TextBlock
from screenshot_translator.quality_gate import ConfirmSession, QualityGate


def blocks_with(confs, block_type="paragraph"):
    return [TextBlock(block_id="b-%03d" % (i + 1), text="t%d" % i, confidence=c,
                      block_type=block_type) for i, c in enumerate(confs)]


class QualityThresholdTest(unittest.TestCase):
    def setUp(self):
        self.gate = QualityGate(AppConfig())

    def test_continue_at_or_above_t1(self):
        v = self.gate.judge(blocks_with([0.85]))
        self.assertEqual(v.decision, "continue")
        v = self.gate.judge(blocks_with([0.86, 0.96]))     # 均值 0.91
        self.assertEqual(v.decision, "continue")
        self.assertEqual(v.low_conf_blocks, [])

    def test_confirm_between_t2_and_t1(self):
        v = self.gate.judge(blocks_with([0.60]))
        self.assertEqual(v.decision, "confirm")
        self.assertEqual(v.reason, "low_quality")
        v = self.gate.judge(blocks_with([0.50, 0.90]))     # 均值 0.70 → 需确认；b-001 单块 < T2 需复核
        self.assertEqual(v.decision, "confirm")
        self.assertEqual(v.low_conf_blocks, ["b-001"])

    def test_invalid_below_t2(self):
        v = self.gate.judge(blocks_with([0.59]))
        self.assertEqual(v.decision, "invalid")
        v = self.gate.judge(blocks_with([0.40, 0.70]))     # 均值 0.55
        self.assertEqual(v.decision, "invalid")

    def test_empty_is_no_text(self):
        v = self.gate.judge([])
        self.assertEqual(v.decision, "invalid")
        self.assertEqual(v.reason, "no_text")

    def test_whitespace_only_text_is_no_text(self):
        v = self.gate.judge([TextBlock("b-001", text="   \n  ", confidence=0.99)])
        self.assertEqual(v.decision, "invalid")
        self.assertEqual(v.reason, "no_text")

    def test_watermark_excluded_from_mean(self):
        blocks = blocks_with([0.95, 0.95]) + [TextBlock("b-003", text="WM", confidence=0.1,
                                                        block_type="watermark")]
        v = self.gate.judge(blocks)
        self.assertEqual(v.decision, "continue")
        self.assertAlmostEqual(v.avg_confidence, 0.95)

    def test_segments_not_double_counted(self):
        parent = TextBlock("b-001", text="long", confidence=0.9, segments=2)
        segs = [TextBlock("b-001#1", parent_id="b-001", text="a", confidence=0.9),
                TextBlock("b-001#2", parent_id="b-001", text="b", confidence=0.9)]
        v = self.gate.judge([parent] + segs)
        self.assertAlmostEqual(v.avg_confidence, 0.9)

    def test_thresholds_are_configurable_and_change_verdict(self):
        cfg = AppConfig.from_dict({"quality_t1": 0.95, "quality_t2": 0.80})
        gate = QualityGate(cfg)
        self.assertEqual(gate.judge(blocks_with([0.90])).decision, "confirm")
        self.assertEqual(gate.judge(blocks_with([0.70])).decision, "invalid")
        self.assertEqual(gate.judge(blocks_with([0.96])).decision, "continue")


class ConfirmSessionTest(unittest.TestCase):
    def test_three_actions(self):
        gate = QualityGate(AppConfig())
        for action, expected in (("continue", "continue"), ("retake", "retake"), ("cancel", "cancelled")):
            s = gate.confirm_state(gate.judge(blocks_with([0.7])))
            self.assertEqual(s.decide(action), expected)
        with self.assertRaises(ValueError):
            gate.confirm_state(gate.judge(blocks_with([0.7]))).decide("pass")

    def test_timeout_cancels_not_passes(self):
        gate = QualityGate(AppConfig())
        s = gate.confirm_state(gate.judge(blocks_with([0.7])))
        self.assertEqual(s.timeout_seconds, 60)
        self.assertEqual(s.check_timeout(now=s.created_at + 59.9), "pending")
        self.assertEqual(s.check_timeout(now=s.created_at + 60.0), "cancelled")   # 超时按取消
        self.assertEqual(s.decide("continue"), "cancelled")                       # 已取消后不能再放行

    def test_first_decision_wins(self):
        gate = QualityGate(AppConfig())
        s = gate.confirm_state(gate.judge(blocks_with([0.7])))
        s.decide("retake")
        self.assertEqual(s.decide("continue"), "retake")


if __name__ == "__main__":
    unittest.main()