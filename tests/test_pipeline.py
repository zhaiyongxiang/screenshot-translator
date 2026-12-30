"""端到端引擎测试：设计书第六章图 2 主流程、表 4 操作语义、P0/P1 关键防线的集成验证。"""
from __future__ import annotations

import json
import time
import unittest

from screenshot_translator.config import AppConfig
from screenshot_translator.models import FailReason
from screenshot_translator.orchestrator import TranslationError
from screenshot_translator.pipeline import (STATUS_CANCELLED, STATUS_DONE, STATUS_NO_TEXT,
                                            STATUS_PENDING_CONFIRM, STATUS_PRIVACY_PENDING,
                                            STATUS_QUALITY_INVALID, STATUS_REJECTED, STATUS_RETAKE,
                                            STATUS_SUPERSEDED, TranslationEngine)
from tests.helpers import RecordingProvider, StubRecognizer, raw_block, png_bytes


def make_engine(items, provider=None, **threshold_overrides):
    cfg = AppConfig.from_dict(threshold_overrides)
    return TranslationEngine(config=cfg, recognizer=StubRecognizer(items), provider=provider)


EN_BLOCKS = [
    raw_block("Hello world", lang="en", confidence=0.96, block_type="title", bbox=(0, 0, 200, 24)),
    raw_block("Body text line", lang="en", confidence=0.94, bbox=(0, 30, 200, 24)),
    raw_block("中文按钮", lang="zh", confidence=0.95, block_type="button", bbox=(0, 60, 80, 24)),
]


class MainFlowTest(unittest.TestCase):
    def test_full_chain_success(self):
        prov = RecordingProvider()
        eng = make_engine(EN_BLOCKS, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_DONE)
        self.assertEqual(r.task_seq, 1)
        self.assertIsNotNone(r.verdict)
        self.assertEqual(r.verdict["decision"], "continue")
        items = {it["block_id"]: it for it in r.model["items"]}
        self.assertEqual(items["b-001"]["translated"], "T:Hello world")
        self.assertEqual(items["b-002"]["translated"], "T:Body text line")
        self.assertEqual(items["b-003"]["status"], "skipped")
        self.assertEqual(items["b-003"]["placeholder"], "[跳过·已是目标语种]")
        # 只外发需要翻译的块，且只发白名单字段
        self.assertEqual(set(prov.sent_ids), {"b-001", "b-002"})
        for call in prov.calls:
            for it in call["items"]:
                self.assertEqual(set(it.keys()), {"text", "lang", "block_id"})
        self.assertEqual(set(eng.health()["stages"].keys()),
                         {"access", "preprocess", "recognition", "privacy", "quality_gate",
                          "orchestration", "presentation"})

    def test_default_target_by_ui_lang(self):
        eng = make_engine(EN_BLOCKS, RecordingProvider())
        self.assertEqual(eng.submit(png_bytes(), ui_lang="zh").target_lang, "en")
        self.assertEqual(eng.submit(png_bytes(), ui_lang="en").target_lang, "zh")
        self.assertEqual(eng.submit(png_bytes(), target_lang="ja").target_lang, "ja")

    def test_privacy_ack_required_before_chain(self):
        prov = RecordingProvider()
        eng = make_engine(EN_BLOCKS, prov)
        r = eng.submit(png_bytes(), target_lang="zh", privacy_ack=False)
        self.assertEqual(r.status, STATUS_PRIVACY_PENDING)
        self.assertEqual(r.task_seq, 0)                # 未确认不分配任务序号、不进链路
        self.assertEqual(prov.calls, [])
        self.assertIn("打码", r.message)

    def test_input_rejected(self):
        eng = make_engine(EN_BLOCKS)
        r = eng.submit(b"<svg></svg>", target_lang="zh")
        self.assertEqual(r.status, STATUS_REJECTED)
        self.assertEqual(r.error_code, "input_rejected")
        self.assertIn("input_rejected", r.events)
        self.assertIsNone(r.model)

    def test_no_text(self):
        eng = make_engine([])
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_NO_TEXT)
        self.assertEqual(r.error_code, "no_text_found")

    def test_quality_invalid(self):
        eng = make_engine([raw_block("blurry", confidence=0.3)])
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_QUALITY_INVALID)
        self.assertEqual(r.error_code, "quality_invalid")
        self.assertEqual(r.events, ["quality_invalid"])
        self.assertIsNone(r.model)

    def test_pending_confirm_does_not_translate_until_confirmed(self):
        prov = RecordingProvider()
        eng = make_engine([raw_block("blurry text", confidence=0.72)], prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_PENDING_CONFIRM)
        self.assertEqual(r.error_code, "quality_confirm")
        self.assertEqual(r.confirm_timeout_seconds, 60)
        self.assertEqual(prov.calls, [])                     # 未确认前不发起编排
        # 待确认时先展示原文（占位，无译文）
        self.assertEqual(r.model["items"][0]["placeholder"], "[原文·未翻译]")
        self.assertEqual(r.model["items"][0]["original"], "blurry text")

        r2 = eng.confirm(r.task_seq, "continue")
        self.assertEqual(r2.status, STATUS_DONE)
        self.assertEqual(r2.model["items"][0]["translated"], "T:blurry text")

    def test_pending_confirm_timeout_cancels(self):
        prov = RecordingProvider()
        eng = make_engine([raw_block("blurry text", confidence=0.72)], prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        session = eng._confirm[1]
        r2 = eng.confirm(r.task_seq, "continue", now=session.created_at + 60.0)
        self.assertEqual(r2.status, STATUS_CANCELLED)
        self.assertEqual(prov.calls, [])                     # 超时按取消处理，不默认放行
        self.assertIn("task_cancelled", r2.events)
        self.assertFalse(eng.access.is_current(r.task_seq))

    def test_pending_confirm_retake_and_cancel(self):
        for action, expected in (("retake", STATUS_RETAKE), ("cancel", STATUS_CANCELLED)):
            with self.subTest(action=action):
                prov = RecordingProvider()
                eng = make_engine([raw_block("blurry", confidence=0.72)], prov)
                r = eng.submit(png_bytes(), target_lang="zh")
                r2 = eng.confirm(r.task_seq, action)
                self.assertEqual(r2.status, expected)
                self.assertEqual(prov.calls, [])

    def test_low_conf_block_marked_review_and_can_edit_and_retranslate(self):
        # 均值 (0.99*3 + 0.50)/4 = 0.8675 ≥ T1 → 直接继续；b-004 单块 0.50 < T2 → 标"需复核"、仍进编排
        items = [raw_block("clear title", confidence=0.99),
                 raw_block("clear body one", confidence=0.99),
                 raw_block("clear body two", confidence=0.99),
                 raw_block("blurry body", confidence=0.50)]
        prov = RecordingProvider()
        eng = make_engine(items, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_DONE)
        it = {x["block_id"]: x for x in r.model["items"]}
        self.assertEqual(it["b-004"]["status"], "success")
        self.assertEqual(it["b-004"]["placeholder"], "[需复核]")
        self.assertEqual(it["b-004"]["translated"], "T:blurry body")

        # 手动改字：沿用原块 ID，清"需复核"，触发该块重译，并重新扫描敏感
        r2 = eng.edit_original(r.task_seq, "b-004", "correct body text")
        it2 = {x["block_id"]: x for x in r2.model["items"]}
        self.assertEqual(it2["b-004"]["block_id"], "b-004")
        self.assertEqual(it2["b-004"]["original"], "correct body text")
        self.assertEqual(it2["b-004"]["placeholder"], "")
        self.assertEqual(it2["b-004"]["translated"], "T:correct body text")
        self.assertEqual(prov.sent_ids.count("b-004"), 2)    # 原翻译 + 改字后重译各一次

    def test_edit_into_sensitive_text_blocks_outbound(self):
        items = [raw_block("safe text", confidence=0.95)]
        prov = RecordingProvider()
        eng = make_engine(items, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        r2 = eng.edit_original(r.task_seq, "b-001", "call me 13812345678")
        it = r2.model["items"][0]
        self.assertTrue(it["sensitive"])
        self.assertEqual(it["placeholder"], "[敏感·未外发]")
        self.assertEqual(len(prov.calls), 1)                 # 改敏感后不再外发
        self.assertIn("sensitive_blocked", r2.events)

    def test_edit_long_text_resplits_into_segments(self):
        prov = RecordingProvider()
        eng = make_engine([raw_block("short", confidence=0.95)], prov, max_block_chars=40)
        r = eng.submit(png_bytes(), target_lang="zh")
        long_text = "\n".join("paragraph line %02d with enough words" % i for i in range(6))
        r2 = eng.edit_original(r.task_seq, "b-001", long_text)
        blocks = eng.current_blocks()
        kids = [b for b in blocks if b.is_segment]
        self.assertGreaterEqual(len(kids), 2)
        self.assertTrue(all(k.parent_id == "b-001" for k in kids))
        self.assertEqual(r2.model["items"][0]["segments_expected"], len(kids))
        self.assertEqual(r2.model["items"][0]["status"], "success")
        self.assertIn("text_split", r2.events)


class SensitiveAndFailureFlowTest(unittest.TestCase):
    def test_sensitive_block_not_translated_but_visible(self):
        items = [raw_block("Mail: a@b.com", confidence=0.95), raw_block("normal text", confidence=0.95)]
        prov = RecordingProvider()
        eng = make_engine(items, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        its = {x["block_id"]: x for x in r.model["items"]}
        self.assertTrue(its["b-001"]["sensitive"])
        self.assertEqual(its["b-001"]["placeholder"], "[敏感·未外发]")
        self.assertEqual(its["b-001"]["original"], "Mail: a@b.com")
        self.assertEqual(set(prov.sent_ids), {"b-002"})
        self.assertIn("sensitive_blocked", r.events)
        self.assertEqual(r.metrics["privacy"]["sensitive_blocked"], 1)
        self.assertIn("email", r.metrics["privacy"]["sensitive_types"])

    def test_partial_failure_keeps_rest_and_supports_retry(self):
        prov = RecordingProvider(fail={"b-002": FailReason.CONTENT_REJECTED})
        eng = make_engine(EN_BLOCKS, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_DONE)
        its = {x["block_id"]: x for x in r.model["items"]}
        self.assertEqual(its["b-001"]["status"], "success")
        self.assertEqual(its["b-002"]["status"], "failed")
        self.assertEqual(its["b-002"]["fail_reason"], "rejected")
        self.assertFalse(its["b-002"]["retryable"])
        self.assertEqual(its["b-002"]["placeholder"], "[原文·未翻译]")
        self.assertEqual(r.message, "部分内容没翻译出来，可单条重试或重试全部")
        # 单条重试：Provider 恢复后该块转成功，其余块不受影响
        prov.fail.clear()
        r2 = eng.retry_block(r.task_seq, "b-002")
        its2 = {x["block_id"]: x for x in r2.model["items"]}
        self.assertEqual(its2["b-002"]["status"], "success")
        self.assertEqual(its2["b-002"]["translated"], "T:Body text line")
        self.assertEqual(its2["b-001"]["translated"], "T:Hello world")

    def test_all_failed_goes_original_only(self):
        class AllFail:
            def translate(self, items, target_lang):
                raise TranslationError(FailReason.SERVICE_UNAVAILABLE)

        eng = make_engine(EN_BLOCKS, AllFail())
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_DONE)
        self.assertEqual(r.image_level, "original_only")
        self.assertIn("degraded_original_only", r.events)
        self.assertIn("已保留原文", r.message)
        # 仅原文降级态下仍不丢原文、不跳位
        self.assertTrue(all(it["original"] for it in r.model["items"] if it["block_id"] != "b-003"))

    def test_retry_all(self):
        prov = RecordingProvider(fail={"b-001": FailReason.TIMEOUT, "b-002": FailReason.TIMEOUT})
        eng = make_engine(EN_BLOCKS, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.image_level, "original_only")
        prov.fail.clear()
        r2 = eng.retry_all(r.task_seq)
        self.assertEqual(r2.image_level, "ok")
        self.assertTrue(all(it["status"] == "success" for it in r2.model["items"]
                            if it["block_id"] in ("b-001", "b-002")))

    def test_retry_while_in_flight_is_ignored(self):
        eng = make_engine([raw_block("x", confidence=0.95)], RecordingProvider())
        r = eng.submit(png_bytes(), target_lang="zh")
        # 模拟同键请求进行中（幂等去重）
        eng.access.try_begin_retry(r.task_seq, "b-001")
        r2 = eng.retry_block(r.task_seq, "b-001")
        self.assertIn("正在重试中", r2.message)


class OperationSemanticsTest(unittest.TestCase):
    def test_cancel_blocks_further_results(self):
        eng = make_engine(EN_BLOCKS, RecordingProvider())
        r = eng.submit(png_bytes(), target_lang="zh")
        c = eng.cancel(r.task_seq)
        self.assertEqual(c.status, STATUS_CANCELLED)
        self.assertIn("task_cancelled", c.events)
        # 取消后：重试/改字/确认均按过期任务处理，不再回填结果
        self.assertEqual(eng.retry_block(r.task_seq, "b-001").status, STATUS_SUPERSEDED)
        self.assertEqual(eng.edit_original(r.task_seq, "b-001", "x").status, STATUS_SUPERSEDED)
        self.assertFalse(eng.access.is_current(r.task_seq))

    def test_new_submit_supersedes_old_task(self):
        eng = make_engine(EN_BLOCKS, RecordingProvider())
        r1 = eng.submit(png_bytes((120, 120), (255, 255, 255)), target_lang="zh")
        r2 = eng.submit(png_bytes((120, 120), (10, 10, 10)), target_lang="ja")
        self.assertEqual(r2.task_seq, r1.task_seq + 1)
        self.assertEqual(eng.confirm(r1.task_seq, "continue").status, STATUS_SUPERSEDED)
        self.assertEqual(eng.retry_block(r1.task_seq, "b-001").status, STATUS_SUPERSEDED)
        self.assertEqual(eng.snapshot()["task_seq"], r2.task_seq)

    def test_cancel_during_translation_does_not_backfill(self):
        class CancelMidway:
            def translate(self, items, target_lang):
                eng_ref[0].cancel(1)            # 翻译过程中用户取消
                return {it["block_id"]: "T:" + it["text"] for it in items}

        eng_ref = [None]
        eng = make_engine(EN_BLOCKS, CancelMidway())
        eng_ref[0] = eng
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertEqual(r.status, STATUS_CANCELLED)
        self.assertIsNone(eng.current_model())          # 结果不回填


class CacheAndPrivacyFlowTest(unittest.TestCase):
    def test_cache_hit_skips_provider(self):
        prov = RecordingProvider()
        eng = make_engine(EN_BLOCKS, prov)
        r1 = eng.submit(png_bytes(), target_lang="zh")
        r2 = eng.submit(png_bytes(), target_lang="zh")
        self.assertFalse(r1.cached)
        self.assertTrue(r2.cached)
        self.assertEqual(r2.model["items"][0]["translated"], "T:Hello world")
        self.assertEqual(len(prov.calls), 2)                  # 第二次命中缓存：不再新增外发（首轮 2 块各 1 次）
        # 换目标语种：缓存键不同，必须重新请求
        r3 = eng.submit(png_bytes(), target_lang="ja")
        self.assertFalse(r3.cached)
        self.assertEqual(len(prov.calls), 5)                  # +2 块英文 + 中文按钮（目标 ja，均需翻译）
        # 换图：缓存键不同
        r4 = eng.submit(png_bytes(color=(20, 20, 20)), target_lang="zh")
        self.assertFalse(r4.cached)

    def test_clear_cache_clears_glossary_and_state(self):
        eng = make_engine(EN_BLOCKS, RecordingProvider())
        eng.submit(png_bytes(), target_lang="zh")
        self.assertTrue(eng.orchestrator.glossary.terms)
        eng.clear_cache()
        self.assertFalse(eng.orchestrator.glossary.terms)
        self.assertIsNone(eng.current_model())
        r = eng.submit(png_bytes(), target_lang="zh")
        self.assertFalse(r.cached)                            # 清缓存后重新翻译

    def test_local_only_sends_nothing(self):
        prov = RecordingProvider()
        eng = make_engine(EN_BLOCKS, prov)
        r = eng.submit(png_bytes(), target_lang="zh", local_only=True)
        self.assertEqual(r.status, STATUS_DONE)
        self.assertEqual(prov.calls, [])
        self.assertTrue(all(it["placeholder"] == "[本地处理·未翻译]" for it in r.model["items"]))
        self.assertEqual(r.model["items"][0]["original"], "Hello world")

    def test_total_length_limit_truncates_with_scope(self):
        items = [raw_block("A" * 30, confidence=0.95), raw_block("B" * 30, confidence=0.95)]
        prov = RecordingProvider()
        eng = make_engine(items, prov, max_total_chars=35)
        r = eng.submit(png_bytes(), target_lang="zh")
        its = {x["block_id"]: x for x in r.model["items"]}
        self.assertEqual(its["b-001"]["status"], "success")
        self.assertEqual(its["b-002"]["status"], "failed")
        self.assertEqual(its["b-002"]["fail_reason"], "too_long")
        self.assertEqual(its["b-002"]["placeholder"], "[原文·未翻译]")
        self.assertIn("text_truncated", r.events)
        self.assertIn("剩余 1 块", " ".join(r.notes))
        self.assertEqual(prov.sent_ids, ["b-001"])


class ExportAndViewFlowTest(unittest.TestCase):
    def test_view_locate_expand_copy_export(self):
        items = [raw_block("First", confidence=0.95), raw_block("Second", confidence=0.95)]
        prov = RecordingProvider(fail={"b-002": FailReason.CONTENT_REJECTED})
        eng = make_engine(items, prov)
        r = eng.submit(png_bytes(), target_lang="zh")
        snap = eng.set_view(r.task_seq, "overlay")
        self.assertEqual(snap["view"], "overlay")
        snap = eng.locate(r.task_seq, "b-002")
        self.assertEqual(snap["active_block_id"], "b-002")
        snap = eng.toggle_expand(r.task_seq, "b-002")
        self.assertTrue(snap["expanded"]["b-002"])
        self.assertEqual(eng.copy_item(r.task_seq, "b-001"), "T:First")
        self.assertEqual(eng.copy_item(r.task_seq, "b-002"), "Second")
        txt = eng.export_text(r.task_seq, mode="bilingual_doc")
        self.assertIn("Second [原文·未翻译]", txt)
        plain = eng.export_text(r.task_seq, mode="plain_translation")
        self.assertNotIn("[原文·未翻译]", plain)

    def test_result_json_serializable(self):
        eng = make_engine(EN_BLOCKS, RecordingProvider())
        r = eng.submit(png_bytes(), target_lang="zh")
        payload = r.to_dict()
        text = json.dumps(payload, ensure_ascii=False)
        self.assertIn("b-001", text)
        self.assertIn("task_seq", text)


if __name__ == "__main__":
    unittest.main()