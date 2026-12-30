"""翻译编排（设计书第四章（一）4 / P0-2 / P0-3 / P1-6）。

职责：按语种路由（同目标跳过、混排按块分发）、按母块切分并批处理（上下文窗口、
轻量术语表随块传递）、逐块容错重试；产出带块ID、状态、失败原因、可重试标记的
译文集合。不关心像素位置，不拼装界面。

对外发送走字段白名单（只发 text / lang / block_id），敏感块不外发（P0-1）。
"""
from __future__ import annotations

import re
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .config import AppConfig
from .error_policy import DegradationPolicy, RetryPolicy
from .models import (BlockStatus, BlockType, FailReason, NON_READING_TYPES, StageMetrics,
                     TextBlock, TranslationResult)
from .privacy import PrivacyBoundary


class TranslationError(Exception):
    """翻译能力返回的错误（携带失败原因）。"""

    def __init__(self, reason: FailReason, message: str = ""):
        super().__init__(message or reason.value)
        self.reason = reason


class TranslationProvider:
    """外部翻译能力接口（依赖倒置：测试可注入桩实现）。"""

    def translate(self, items: List[dict], target_lang: str) -> Dict[str, str]:  # pragma: no cover
        """items: [{"text","lang","block_id"}]（白名单字段），返回 {block_id: translated_text}。"""
        raise NotImplementedError


class EchoProvider(TranslationProvider):
    """离线示例 Provider：不联网，用于无外部凭据时跑通链路与测试。"""

    def translate(self, items: List[dict], target_lang: str) -> Dict[str, str]:
        return {it["block_id"]: "[%s] %s" % (target_lang, it["text"]) for it in items}


@dataclass
class Glossary:
    """轻量术语表：首次出现建立、同图内生效、不跨会话（P1-6）。"""

    terms: Dict[str, str] = field(default_factory=dict)
    max_entries: int = 200

    def learn(self, text: str, translated: str) -> None:
        """从对齐句子里抽取"英文短语 → 中文"等候选（仅示意规则，可扩展）。"""
        if len(self.terms) >= self.max_entries:
            return
        for m in re.finditer(r"[A-Za-z][A-Za-z0-9\-]{2,}(?:\s+[A-Za-z][A-Za-z0-9\-]{2,})*", text):
            term = m.group(0).strip()
            if term and term not in self.terms:
                self.terms[term] = translated[:40]
                if len(self.terms) >= self.max_entries:
                    return


def context_window(block: TextBlock, siblings: List[TextBlock], parent: Optional[TextBlock],
                   target_lang: str) -> str:
    """上下文窗口 = 同块相邻 1 段 + 父块标题（若存在），只带文本、不带坐标与置信度。"""
    parts: List[str] = []
    if parent is not None and parent.block_type == BlockType.TITLE.value:
        parts.append(parent.text)
    idx = next((i for i, b in enumerate(siblings) if b.block_id == block.block_id), None)
    if idx is not None:
        for j in (idx - 1, idx + 1):
            if 0 <= j < len(siblings):
                parts.append(siblings[j].text)
    return "\n".join(parts)[:500]


class TranslationOrchestrator:
    def __init__(self, config: AppConfig, provider: Optional[TranslationProvider] = None,
                 privacy: Optional[PrivacyBoundary] = None):
        self.t = config.thresholds
        self.provider = provider or EchoProvider()
        self.privacy = privacy or PrivacyBoundary(config.privacy)
        self.retry_policy = RetryPolicy(self.t)
        self.degrade = DegradationPolicy(self.t)
        self.metrics = StageMetrics(stage="orchestration")
        self.glossary = Glossary()
        self.events: List[str] = []

    # ── 主入口 ─────────────────────────────────────────────────────────────
    def translate(self, blocks: List[TextBlock], target_lang: str,
                  task_seq: int = 1, is_current=None) -> Tuple[Dict[str, TranslationResult], str]:
        """返回 (block_id → TranslationResult, image_level: ok / original_only)。

        is_current(task_seq) -> bool：可选，用于丢弃过期任务结果（P1-4）。
        """
        start = time.time()
        # 重试计数按"一次调用内的块"统计：块 ID 在不同图片/任务间会复用（b-001…），
        # 不能在任务之间串用重试计数。
        self.retry_policy.reset_all()
        parents = [b for b in blocks if not b.is_segment]
        segs = [b for b in blocks if b.is_segment]
        by_parent: Dict[str, List[TextBlock]] = defaultdict(list)
        for s in segs:
            by_parent[s.parent_id].append(s)
        for lst in by_parent.values():
            lst.sort(key=lambda s: int(s.block_id.rsplit("#", 1)[-1]))  # 按段序

        results: Dict[str, TranslationResult] = {}

        # 1) 语种路由：目标一致的跳过；敏感块阻断外发；水印不翻译
        to_translate: List[TextBlock] = []
        for b in parents:
            if b.block_type in NON_READING_TYPES:
                results[b.block_id] = TranslationResult(
                    block_id=b.block_id, status=BlockStatus.SKIPPED.value)
                continue
            if self._is_target(b.lang, target_lang):
                results[b.block_id] = TranslationResult(
                    block_id=b.block_id, status=BlockStatus.SKIPPED.value)
                self._event("block_skipped")
                # 子块同步标记跳过
                for s in by_parent.get(b.block_id, []):
                    results[s.block_id] = TranslationResult(
                        block_id=s.block_id, status=BlockStatus.SKIPPED.value)
                continue
            if b.sensitive:
                # 敏感块仅本地展示、不外发
                results[b.block_id] = TranslationResult(
                    block_id=b.block_id, status=BlockStatus.SKIPPED.value)
                for s in by_parent.get(b.block_id, []):
                    results[s.block_id] = TranslationResult(
                        block_id=s.block_id, status=BlockStatus.SKIPPED.value)
                self.metrics.sensitive_blocked += 1
                continue
            to_translate.append(b)

        if not to_translate:
            self.metrics.elapsed_ms += (time.time() - start) * 1000
            # 全部块被跳过（已是目标语种/敏感/水印）不算"整图失败"，不进仅原文降级态
            return results, "ok"

        # 2) 切分块：母块需先翻（若无子块），有子块的母块由子块结果按段序拼装
        work_units: List[TextBlock] = []
        for b in to_translate:
            kids = by_parent.get(b.block_id, [])
            if kids:
                work_units.extend(kids)
            else:
                work_units.append(b)

        # 3) 批处理：按批并发（同母块各段可能乱序返回，但拼装在 4 步按段序完成）
        batch_size = 20
        batches = [work_units[i:i + batch_size] for i in range(0, len(work_units), batch_size)]
        for batch in batches:
            with ThreadPoolExecutor(max_workers=min(4, len(batch))) as pool:
                for unit_result in pool.map(
                        lambda b: self._translate_one(b, blocks, parents, target_lang, task_seq),
                        batch):
                    if is_current is not None and not is_current(task_seq):
                        self._event("task_superseded")
                        break
                    results[unit_result.block_id] = unit_result

        # 4) 母块拼装：按段序，缺段即判该母块失败（不允许半截译文当成功）
        for b in to_translate:
            kids = by_parent.get(b.block_id, [])
            if not kids:
                continue
            results[b.block_id] = self._assemble_parent(b, kids, results)

        if is_current is not None and not is_current(task_seq):
            self._event("task_superseded")

        self.metrics.elapsed_ms += (time.time() - start) * 1000
        # 只能对"实际尝试翻译的块"判整图降级：全部失败/为空 → 仅原文降级态
        image_level = self.degrade.image_level(
            [results[b.block_id] for b in to_translate if b.block_id in results])
        if image_level == "original_only":
            self._event("degraded_original_only")
        return results, image_level

    # ── 单块翻译（含重试、降级记录）────────────────────────────────────────
    def _translate_one(self, block: TextBlock, all_blocks: List[TextBlock],
                       parents: List[TextBlock], target_lang: str, task_seq: int) -> TranslationResult:
        start = time.time()
        parent = next((p for p in parents if p.block_id == block.parent_id), None) \
            if block.parent_id else None
        siblings: List[TextBlock] = [s for s in all_blocks
                                     if (s.parent_id == block.parent_id and block.parent_id)
                                     or (s.parent_id is None and block.parent_id is None
                                         and s.block_type not in NON_READING_TYPES
                                         and s.block_type != BlockType.TITLE.value)]
        ctx = context_window(block, siblings, parent, target_lang)
        # 白名单载荷：只发 text / lang / block_id
        payload = [self.privacy.build_outbound_payload(block)]
        attempts = 0
        last_err: Optional[FailReason] = None
        while True:
            try:
                out = self.provider.translate(payload, target_lang)
                self.degrade.record_call(True)
                text = out.get(block.block_id, "")
                self.retry_policy.record_success(block.block_id)
                self.glossary.learn(block.text, text)
                self.metrics.ok += 1
                self.metrics.elapsed_ms += (time.time() - start) * 1000
                return TranslationResult(block_id=block.block_id, translated_text=text,
                                         status=BlockStatus.SUCCESS.value)
            except TranslationError as e:
                last_err = e.reason
                self.degrade.record_call(False)
                self.retry_policy.record_failure(block.block_id, e.reason)
                if self.retry_policy.can_auto_retry(block.block_id, e.reason):
                    attempts += 1
                    time.sleep(min(self.retry_policy.backoff_seconds(attempts), 0.05))
                    continue
                break
            except Exception as e:  # 未知异常按服务不可用处理，保证失败可观测
                last_err = FailReason.SERVICE_UNAVAILABLE
                self.degrade.record_call(False)
                self.retry_policy.record_failure(block.block_id, last_err)
                if self.retry_policy.can_auto_retry(block.block_id, last_err):
                    attempts += 1
                    time.sleep(min(self.retry_policy.backoff_seconds(attempts), 0.05))
                    continue
                break

        reason = last_err or FailReason.SERVICE_UNAVAILABLE
        retryable = reason in {FailReason.TIMEOUT, FailReason.RATE_LIMIT, FailReason.SERVICE_UNAVAILABLE}
        self.metrics.failed += 1
        self.metrics.reason_buckets[reason.value] = self.metrics.reason_buckets.get(reason.value, 0) + 1
        self.metrics.elapsed_ms += (time.time() - start) * 1000
        return TranslationResult(block_id=block.block_id, status=BlockStatus.FAILED.value,
                                 fail_reason=reason.value, retryable=retryable)

    # ── 母块拼装（按段序，缺段判失败）──────────────────────────────────────
    def _assemble_parent(self, parent: TextBlock, kids: List[TextBlock],
                         results: Dict[str, TranslationResult]) -> TranslationResult:
        ok_texts: List[str] = []
        missing = False
        for kid in kids:                          # kids 已按段序排序
            r = results.get(kid.block_id)
            if r is None or r.status != BlockStatus.SUCCESS.value:
                missing = True
                break
            ok_texts.append(r.translated_text)
        if missing:
            self._event("translate_failed")
            reason = None
            for kid in kids:
                r = results.get(kid.block_id)
                if r is not None and r.fail_reason:
                    reason = r.fail_reason
                    break
            return TranslationResult(
                block_id=parent.block_id, translated_text="\n".join(ok_texts),
                status=BlockStatus.PARTIAL.value, fail_reason=reason,
                retryable=reason in {FailReason.TIMEOUT.value, FailReason.RATE_LIMIT.value,
                                     FailReason.SERVICE_UNAVAILABLE.value})
        return TranslationResult(block_id=parent.block_id, translated_text="\n".join(ok_texts),
                                 status=BlockStatus.SUCCESS.value)

    @staticmethod
    def _is_target(lang: str, target_lang: str) -> bool:
        return (lang or "").lower() == (target_lang or "").lower()

    def _event(self, name: str) -> None:
        if not self.events or self.events[-1] != name:
            self.events.append(name)