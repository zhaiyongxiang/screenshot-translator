"""隐私边界（P0-1）：分跳清单的接口行为、敏感扫描、字段白名单、改字放行。"""
from __future__ import annotations

import unittest

from screenshot_translator.config import AppConfig, PrivacyPolicy
from screenshot_translator.models import TextBlock
from screenshot_translator.orchestrator import EchoProvider
from screenshot_translator.privacy import PrivacyBoundary


class PrivacyBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.p = PrivacyBoundary(AppConfig().privacy)

    def test_whitelist_only_three_fields(self):
        block = TextBlock(block_id="b-001", text="hello", lang="en", confidence=0.93,
                          bbox=(1, 2, 3, 4), reading_order=7, sensitive=False, lines=["hello"])
        payload = self.p.build_outbound_payload(block)
        self.assertEqual(set(payload.keys()), {"text", "lang", "block_id"})
        # 坐标、置信度、阅读序、敏感标记、行结构、块类型一律不外发
        for forbidden in ("bbox", "confidence", "reading_order", "sensitive", "lines", "block_type"):
            self.assertNotIn(forbidden, payload)

    def test_filter_is_allowlist_not_denylist(self):
        payload = {"text": "x", "lang": "en", "block_id": "b-1", "bbox": [0, 0, 1, 1],
                   "debug_token": "secret", "confidence": 0.9}
        self.assertEqual(self.p.filter_outbound(payload),
                         {"text": "x", "lang": "en", "block_id": "b-1"})

    def test_scan_flags_sensitive_types(self):
        blocks = [
            TextBlock("b-001", text="Order shipped to 13812345678"),
            TextBlock("b-002", text="id 110101199003074477"),
            TextBlock("b-003", text="mail me: someone@example.com"),
            TextBlock("b-004", text="api_key: sk-abcdef123456"),
            TextBlock("b-005", text="nothing sensitive here"),
        ]
        _, hits = self.p.scan_blocks(blocks)
        self.assertEqual(blocks[0].sensitive, True)
        self.assertEqual(blocks[1].sensitive, True)
        self.assertEqual(blocks[2].sensitive, True)
        self.assertEqual(blocks[3].sensitive, True)
        self.assertEqual(blocks[4].sensitive, False)
        self.assertEqual(set(hits.keys()), {"mobile", "id_card", "email", "api_key"})
        self.assertFalse(self.p.is_outbound_allowed(blocks[0]))
        self.assertTrue(self.p.is_outbound_allowed(blocks[4]))

    def test_sensitive_flag_propagates_parent_child(self):
        blocks = [
            TextBlock("b-001", text="long text with a phone 13900001111 ...", segments=2),
            TextBlock("b-001#1", parent_id="b-001", text="long text with a phone 13900001111"),
            TextBlock("b-001#2", parent_id="b-001", text="clean tail"),
        ]
        self.p.scan_blocks(blocks)
        self.assertTrue(blocks[0].sensitive)
        self.assertTrue(blocks[1].sensitive)
        # 母块敏感 → 全部子块一并阻断（宁严勿漏）
        self.assertTrue(blocks[2].sensitive)

    def test_unblock_after_edit_rescans(self):
        b = TextBlock("b-001", text="call 13812345678")
        self.p.scan_blocks([b])
        self.assertTrue(b.sensitive)
        self.p.unblock_after_edit(b, "call [已打码]")
        self.assertFalse(b.sensitive)
        self.assertEqual(b.text, "call [已打码]")
        self.p.unblock_after_edit(b, "call 13812345678 again")
        self.assertTrue(b.sensitive)            # 再次命中重新阻断


class PrivacyJumpChecklistTest(unittest.TestCase):
    """分跳清单：四个环节各自独立生效（表 2-1 的自动化核对）。"""

    def test_access_prompt_has_no_content_judgement(self):
        # 接入层只提示风险并取确认，不做内容级判定
        prompt = PrivacyBoundary.access_prompt()
        self.assertIn("打码", prompt)
        self.assertIn("本地处理", prompt)

    def test_custom_patterns_configurable(self):
        policy = PrivacyPolicy(sensitive_patterns=(("employee_no", r"EMP-\d{6}"),))
        p = PrivacyBoundary(policy)
        blocks = [TextBlock("b-001", text="badge EMP-123456")]
        _, hits = p.scan_blocks(blocks)
        self.assertTrue(blocks[0].sensitive)
        self.assertEqual(hits, {"employee_no": 1})


if __name__ == "__main__":
    unittest.main()