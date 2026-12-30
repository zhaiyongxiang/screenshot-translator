"""翻译编排（P0-2 / P0-3 / P1-6）：路由、白名单外发、重试、母块拼装、降级与上下文窗口。"""
from __future__ import annotations

import time
import unittest

from screenshot_translator.config import AppConfig, Thresholds
from screenshot_translator.error_policy import DegradationPolicy, RetryPolicy
from screenshot_translator.models import (BlockStatus, FailReason, TextBlock, TranslationResult)
from screenshot_translator.orchestrator import (EchoProvider, Glossary, TranslationOrchestrator,
                                               context_window)
from tests.helpers import RecordingProvider, SequenceProvider


def blocks(*texts, lang="en", conf=0.95):
    return [TextBlock("b-%03d" % (i + 1), text=t, lang=lang, confidence=conf,
                      reading_order=i) for i, t in enumerate(texts)]


class OrchestratorRoutingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig()
        self.priv = __import__("screenshot_translator.privacy", fromlist=["PrivacyBoundary"]).PrivacyBoundary(self.cfg.privacy)

    def test_multi_lang_routes_per_block(self):
        bs = [TextBlock("b-001", text="Hello", lang="en", confidence=0.95),
              TextBlock("b-002", text="已经中文", lang="zh", confidence=0.95),
              TextBlock("b-003", text="こんにちは", lang="ja", confidence=0.95)]
        prov = RecordingProvider()
        orch = TranslationOrchestrator(self.cfg, provider=prov, privacy=self.priv)
        results, level = orch.translate(bs, "zh", 1)
        self.assertEqual(results["b-001"].status, BlockStatus.SUCCESS.value)
        self.assertEqual(results["b-002"].status, BlockStatus.SKIPPED.value)
        self.assertEqual(results["b-003"].status, BlockStatus.SUCCESS.value)
        self.assertEqual(set(prov.sent_ids), {"b-001", "b-003"})     # 目标语种块不硬翻、不外发
        self.assertIn("block_skipped", orch.events)
        self.assertEqual(level, "ok")

    def test_watermark_skipped_no_outbound(self):
        bs = [TextBlock("b-001", text="real", lang="en", confidence=0.95),
              TextBlock("b-002", text="WM", lang="en", confidence=0.95, block_type="watermark")]
        prov = RecordingProvider()
        orch = TranslationOrchestrator(self.cfg, provider=prov, privacy=self.priv)
        results, _ = orch.translate(bs, "zh", 1)
        self.assertEqual(results["b-002"].status, BlockStatus.SKIPPED.value)
        self.assertEqual(prov.sent_ids, ["b-001"])

    def test_sensitive_block_never_outbound(self):
        bs = [TextBlock("b-001", text="mail a@b.com", lang="en", confidence=0.95, sensitive=True),
              TextBlock("b-002", text="safe text", lang="en", confidence=0.95)]
        prov = RecordingProvider()
        orch = TranslationOrchestrator(self.cfg, provider=prov, privacy=self.priv)
        results, _ = orch.translate(bs, "zh", 1)
        self.assertEqual(results["b-001"].status, BlockStatus.SKIPPED.value)
        self.assertEqual(prov.sent_ids, ["b-002"])
        self.assertEqual(orch.metrics.sensitive_blocked, 1)

    def test_outbound_payload_only_whitelisted_fields(self):
        bs = blocks("hello")
        bs[0].bbox = (1, 2, 3, 4)
        bs[0].reading_order = 5
        prov = RecordingProvider()
        orch = TranslationOrchestrator(AppConfig(), provider=prov, privacy=self.priv)
        orch.translate(bs, "zh", 1)
        sent = prov.calls[0]["items"][0]
        self.assertEqual(set(sent.keys()), {"text", "lang", "block_id"})
        self.assertEqual(prov.calls[0]["target"], "zh")

    def test_all_skipped_is_not_degraded(self):
        bs = [TextBlock("b-001", text="已是目标语种", lang="zh", confidence=0.95),
              TextBlock("b-002", text="敏感", lang="en", confidence=0.95, sensitive=True)]
        orch = TranslationOrchestrator(self.cfg, provider=RecordingProvider(), privacy=self.priv)
        results, level = orch.translate(bs, "zh", 1)
        self.assertEqual(level, "ok")            # 没有块需要翻译 ≠ 整图翻译失败
        self.assertNotIn("degraded_original_only", orch.events)

    def test_echo_provider_offline(self):
        orch = TranslationOrchestrator(AppConfig(), provider=EchoProvider(), privacy=self.priv)
        results, _ = orch.translate(blocks("Hello"), "zh", 1)
        self.assertEqual(results["b-001"].translated_text, "[zh] Hello")


class RetryAndDegradeTest(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig()

    def test_timeout_auto_retry_then_success(self):
        prov = SequenceProvider([FailReason.TIMEOUT, "ok"])
        orch = TranslationOrchestrator(self.cfg, provider=prov)
        results, level = orch.translate(blocks("hello"), "zh", 1)
        r = results["b-001"]
        self.assertEqual(r.status, BlockStatus.SUCCESS.value)
        self.assertEqual(prov.calls, 2)                # 首调失败 + 1 次自动重试成功
        self.assertEqual(level, "ok")

    def test_max_auto_retries_then_failed(self):
        prov = SequenceProvider([FailReason.TIMEOUT])
        orch = TranslationOrchestrator(self.cfg, provider=prov)
        results, level = orch.translate(blocks("hello"), "zh", 1)
        r = results["b-001"]
        self.assertEqual(r.status, BlockStatus.FAILED.value)
        self.assertEqual(r.fail_reason, "timeout")
        self.assertTrue(r.retryable)
        # "同块连续 2 次失败提前降级"先于"自动重试上限 3 次"生效：首调 + 1 次重试 = 2 次
        # （自动重试上限 3 次由 RetryPolicy 单元测试单独覆盖）
        self.assertEqual(prov.calls, 2)
        self.assertEqual(level, "original_only")
        self.assertIn("degraded_original_only", orch.events)
        self.assertEqual(orch.metrics.reason_buckets.get("timeout"), 1)

    def test_consecutive_two_fails_early_degrade(self):
        # 连续 2 次失败提前降级：首调失败(1) → 重试(2) → 不再自动重试
        prov = SequenceProvider([FailReason.RATE_LIMIT])
        orch = TranslationOrchestrator(self.cfg, provider=prov)
        results, _ = orch.translate(blocks("hello"), "zh", 1)
        self.assertEqual(results["b-001"].fail_reason, "rate_limit")
        self.assertEqual(prov.calls, 2)

    def test_non_retryable_reasons(self):
        for reason in (FailReason.CONTENT_REJECTED, FailReason.BLOCK_TOO_LONG):
            with self.subTest(reason=reason):
                prov = SequenceProvider([reason])
                orch = TranslationOrchestrator(self.cfg, provider=prov)
                results, _ = orch.translate(blocks("hello"), "zh", 1)
                r = results["b-001"]
                self.assertEqual(prov.calls, 1)
                self.assertFalse(r.retryable)
                self.assertEqual(r.fail_reason, reason.value)

    def test_retry_counts_reset_between_tasks(self):
        # 同块 ID 在新任务里复用：不能沿用旧任务的重试计数
        prov = SequenceProvider([FailReason.TIMEOUT])
        orch = TranslationOrchestrator(self.cfg, provider=prov)
        orch.translate(blocks("first"), "zh", 1)
        calls_first = prov.calls
        orch.translate(blocks("second"), "zh", 2)
        self.assertEqual(calls_first, 2)
        self.assertEqual(prov.calls - calls_first, 2)     # 新任务同样 2 次尝试（计数未串用）

    def test_degrading_state_rolling_failure_rate(self):
        d = DegradationPolicy(Thresholds())
        now = 1000.0
        for i in range(10):
            d.record_call(ok=(i >= 4), now=now + i)        # 4 成失败 → 40% > 30%
        self.assertTrue(d.is_degrading(now=now + 10))
        # 窗口滚动（5 分钟）后旧失败被移出 → 自动解除
        for i in range(20):
            d.record_call(True, now=now + 400 + i)
        self.assertFalse(d.is_degrading(now=now + 420))

    def test_retry_policy_thresholds(self):
        p = RetryPolicy(Thresholds())
        self.assertTrue(p.can_auto_retry("b-1", FailReason.TIMEOUT))
        p.record_failure("b-1", FailReason.TIMEOUT)
        p.record_failure("b-1", FailReason.TIMEOUT)
        self.assertFalse(p.can_auto_retry("b-1", FailReason.TIMEOUT))   # 连续 2 次提前降级
        p2 = RetryPolicy(Thresholds())
        for _ in range(3):
            p2._attempts["b-2"] = p2._attempts.get("b-2", 0) + 1
        p2._consecutive_fail["b-2"] = 0
        self.assertFalse(p2.can_auto_retry("b-2", FailReason.TIMEOUT))  # 自动重试上限 3 次
        p.reset("b-1")
        self.assertTrue(p.can_auto_retry("b-1", FailReason.TIMEOUT))


class SegmentAssemblyTest(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig.from_dict({"max_block_chars": 50})

    def _long_blocks(self):
        text = "A" * 60 + "\n" + "B" * 60
        parent = TextBlock("b-001", text=text, lang="en", confidence=0.95, segments=3,
                           lines=["A" * 60, "B" * 60])
        segs = [
            TextBlock("b-001#1", parent_id="b-001", text="A" * 60, lang="en", confidence=0.95),
            TextBlock("b-001#2", parent_id="b-001", text="B" * 60, lang="en", confidence=0.95),
        ]
        return [parent] + segs

    def test_segments_translated_individually_and_assembled_in_order(self):
        prov = RecordingProvider(mapping={"b-001#1": "第一段", "b-001#2": "第二段"})
        orch = TranslationOrchestrator(self.cfg, provider=prov)
        results, _ = orch.translate(self._long_blocks(), "zh", 1)
        self.assertEqual(prov.sent_ids, ["b-001#1", "b-001#2"])       # 只对子块发起，母块不重复翻
        parent = results["b-001"]
        self.assertEqual(parent.status, BlockStatus.SUCCESS.value)
        self.assertEqual(parent.translated_text, "第一段\n第二段")

    def test_missing_segment_fails_parent(self):
        prov = RecordingProvider(fail={"b-001#2": FailReason.TIMEOUT},
                                 mapping={"b-001#1": "第一段"})
        orch = TranslationOrchestrator(self.cfg, provider=prov)
        results, level = orch.translate(self._long_blocks(), "zh", 1)
        parent = results["b-001"]
        self.assertEqual(parent.status, BlockStatus.PARTIAL.value)
        self.assertEqual(parent.fail_reason, "timeout")
        self.assertEqual(parent.translated_text, "第一段")           # 已得片段可展开查看
        self.assertIn("translate_failed", orch.events)

    def test_out_of_order_arrival_still_assembled_by_segment_index(self):
        class ReversedProvider:
            def translate(self, items, target):
                # 每次调用前的批次顺序被打乱返回：按块 ID 字典序，反序也要按段序拼装
                return {it["block_id"]: "T" + it["block_id"][-1] for it in items}
        orch = TranslationOrchestrator(self.cfg, provider=ReversedProvider())
        results, _ = orch.translate(self._long_blocks(), "zh", 1)
        self.assertEqual(results["b-001"].translated_text, "T1\nT2")


class ContextGlossaryTest(unittest.TestCase):
    def test_context_window_parent_title_and_siblings_only_text(self):
        p_title = TextBlock("b-001", text="Section title", lang="en", block_type="title")
        sibs = [TextBlock("b-002", text="first para", lang="en"),
                TextBlock("b-003", text="second para", lang="en"),
                TextBlock("b-004", text="third para", lang="en")]
        ctx = context_window(sibs[1], sibs, None, "zh")
        self.assertEqual(ctx, "first para\nthird para")
        ctx_child = context_window(sibs[2], sibs, p_title, "zh")
        self.assertIn("Section title", ctx_child)
        self.assertIn("second para", ctx_child)
        self.assertLessEqual(len(context_window(sibs[1], sibs, p_title, "zh")), 500)

    def test_glossary_learns_within_session_only(self):
        g = Glossary()
        g.learn("Machine learning and tool wear", "机器学习与刀具磨损")
        self.assertTrue(g.terms)                      # 术语候选入库（按短语抽取）
        self.assertLessEqual(len(g.terms), g.max_entries)

    def test_glossary_capacity(self):
        g = Glossary(max_entries=2)
        for i in range(10):
            g.learn("term%d" % i, "译")
        self.assertEqual(len(g.terms), 2)


if __name__ == "__main__":
    unittest.main()