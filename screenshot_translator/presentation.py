"""结果组装与展示（设计书第四章（一）5 / 第七章 / 表 5 / P2-1）。

只做一件事：按块 ID 把原文、译文、位置、阅读序并成展示模型，并决定用哪种视图
呈现。只按母块合并、严格按段序拼装；母块内任一段失败即该母块标失败并保留整块
原文占位。不发起翻译、不改写识别结果。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .config import AppConfig
from .models import (BlockStatus, BlockType, DisplayItem, NON_READING_TYPES, StageMetrics,
                     TextBlock, TranslationResult)
from .privacy import PrivacyBoundary


# 占位标签（表 5；另加敏感阻断占位 PH_SENSITIVE，见 README「占位标签」）
PH_FAILED = "[原文·未翻译]"
PH_SKIPPED = "[跳过·已是目标语种]"
PH_REVIEW = "[需复核]"
PH_SENSITIVE = "[敏感·未外发]"
PH_LOCAL = "[本地处理·未翻译]"


@dataclass
class DisplayModel:
    items: List[DisplayItem] = field(default_factory=list)
    view: str = "compare"                     # compare / overlay
    active_block_id: Optional[str] = None     # 双向定位高亮
    expanded: Dict[str, bool] = field(default_factory=dict)
    events: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "view": self.view,
            "active_block_id": self.active_block_id,
            "items": [
                {
                    "block_id": it.block_id,
                    "reading_order": it.reading_order,
                    "bbox": list(it.bbox) if it.bbox else None,
                    "original": it.original,
                    "translated": it.translated,
                    "status": it.status,
                    "fail_reason": it.fail_reason,
                    "retryable": it.retryable,
                    "placeholder": it.placeholder,
                    "sensitive": it.sensitive,
                    "block_type": it.block_type,
                    "segments_expected": it.segments_expected,
                    "segments_received": it.segments_received,
                }
                for it in self.items
            ],
        }


class PresentationModule:
    def __init__(self, config: AppConfig, privacy: Optional[PrivacyBoundary] = None):
        self.t = config.thresholds
        self.privacy = privacy or PrivacyBoundary(config.privacy)
        self.metrics = StageMetrics(stage="presentation")
        self.events: List[str] = []

    # ── 组装 ───────────────────────────────────────────────────────────────
    def assemble(self, blocks: List[TextBlock],
                 results: Dict[str, TranslationResult],
                 quality_verdict=None, local_only: bool = False) -> DisplayModel:
        low_conf = set(getattr(quality_verdict, "low_conf_blocks", []) or [])
        parents = [b for b in blocks if not b.is_segment and b.block_type not in NON_READING_TYPES]
        segs_by_parent: Dict[str, List[TextBlock]] = {}
        for b in blocks:
            if b.is_segment:
                segs_by_parent.setdefault(b.parent_id, []).append(b)
        for lst in segs_by_parent.values():
            lst.sort(key=lambda s: int(s.block_id.rsplit("#", 1)[-1]))

        parents.sort(key=lambda b: b.reading_order)
        items: List[DisplayItem] = []
        for b in parents:
            r = results.get(b.block_id) or TranslationResult(block_id=b.block_id,
                                                            status=BlockStatus.FAILED.value)
            kids = segs_by_parent.get(b.block_id, [])
            expected = len(kids) if kids else b.segments
            received = sum(1 for k in kids
                           if results.get(k.block_id) and results[k.block_id].status == BlockStatus.SUCCESS.value)
            status, placeholder, translated = self._classify(b, r, kids, results, low_conf, expected, received)
            if local_only and placeholder == PH_SKIPPED:
                placeholder = PH_LOCAL          # 本地处理模式：未外发、未翻译
            if not kids:
                received = expected if status == BlockStatus.SUCCESS.value else 0
            items.append(DisplayItem(
                block_id=b.block_id,
                reading_order=b.reading_order,
                bbox=b.bbox,
                original=b.text,
                translated=translated,
                status=status,
                fail_reason=r.fail_reason if status in (BlockStatus.FAILED.value, BlockStatus.PARTIAL.value) else None,
                retryable=r.retryable,
                placeholder=placeholder,
                sensitive=b.sensitive,
                block_type=b.block_type,
                segments_expected=expected,
                segments_received=received,
            ))
            if status in (BlockStatus.FAILED.value, BlockStatus.SKIPPED.value):
                if status == BlockStatus.FAILED.value:
                    self.events.append("translate_failed")
                elif b.sensitive:
                    self.events.append("sensitive_blocked")
                else:
                    self.events.append("block_skipped")
        self.metrics.ok += 1
        return DisplayModel(items=items, view="compare")

    def _classify(self, b: TextBlock, r: TranslationResult, kids: List[TextBlock],
                  results: Dict[str, TranslationResult], low_conf: set,
                  expected: int, received: int) -> Tuple[str, str, str]:
        """按母块判定状态与占位（表 5）。"""
        # 敏感阻断：仅本地展示，外发前被拦下
        if r.status == BlockStatus.SKIPPED.value and b.sensitive:
            return BlockStatus.SKIPPED.value, PH_SENSITIVE, ""
        # 水印/目标语种跳过
        if r.status == BlockStatus.SKIPPED.value:
            return BlockStatus.SKIPPED.value, PH_SKIPPED, ""
        # 有子块：逐段看
        if kids and expected > 0:
            if received < expected:
                # 已得片段折叠在占位内可展开（表 5）；整块原文占位
                return BlockStatus.PARTIAL.value, PH_FAILED, r.translated_text
            text = "\n".join(results[k.block_id].translated_text for k in kids)
            return self._finish(b, BlockStatus.SUCCESS.value, text, low_conf)
        if r.status == BlockStatus.PARTIAL.value:
            return BlockStatus.PARTIAL.value, PH_FAILED, r.translated_text
        if r.status == BlockStatus.FAILED.value:
            # 待确认状态下无结果项：按失败占位处理（不隐藏、不跳位）
            return BlockStatus.FAILED.value, PH_FAILED, ""
        return self._finish(b, BlockStatus.SUCCESS.value, r.translated_text, low_conf)

    @staticmethod
    def _finish(b: TextBlock, status: str, text: str, low_conf: set) -> Tuple[str, str, str]:
        if b.block_id in low_conf:
            return status, PH_REVIEW, text
        return status, "", text

    # ── 视图切换（保持定位项与展开状态）────────────────────────────────────
    @staticmethod
    def set_view(model: DisplayModel, view: str) -> DisplayModel:
        if view not in ("compare", "overlay"):
            raise ValueError("unknown view: %r" % view)
        model.view = view
        return model

    @staticmethod
    def locate(model: DisplayModel, block_id: Optional[str]) -> Optional[DisplayItem]:
        """双向定位高亮：任一视图下点条目/点区域都落到同一块 ID。"""
        model.active_block_id = block_id
        return next((it for it in model.items if it.block_id == block_id), None)

    @staticmethod
    def toggle_expand(model: DisplayModel, block_id: str, expanded: Optional[bool] = None) -> bool:
        cur = model.expanded.get(block_id, False)
        model.expanded[block_id] = (not cur) if expanded is None else expanded
        return model.expanded[block_id]

    # ── 复制与导出（表 5：复制只含原文与已得译文，标签按模式决定）──────────
    @staticmethod
    def copy_item(model: DisplayModel, block_id: str) -> str:
        it = next((x for x in model.items if x.block_id == block_id), None)
        if it is None:
            return ""
        if it.status in (BlockStatus.FAILED.value, BlockStatus.SKIPPED.value):
            return it.original                       # 只复制原文，不带状态标签
        if it.status == BlockStatus.PARTIAL.value:
            return ""                                # 不提供"复制整块"
        return it.translated

    @staticmethod
    def export(model: DisplayModel, mode: str = "bilingual_doc") -> str:
        """mode: bilingual_doc（对照文档导出，保留状态标签）| plain_translation（纯译文，不带）"""
        lines: List[str] = []
        for it in model.items:
            if mode == "plain_translation":
                if it.status == BlockStatus.SUCCESS.value and it.translated:
                    lines.append(it.translated)
                elif it.status in (BlockStatus.FAILED.value, BlockStatus.SKIPPED.value,
                                   BlockStatus.PARTIAL.value):
                    lines.append(it.original)
            else:
                if it.placeholder and it.status in (BlockStatus.FAILED.value, BlockStatus.SKIPPED.value,
                                                    BlockStatus.PARTIAL.value):
                    lines.append("%s %s" % (it.original, it.placeholder))
                elif it.placeholder == PH_REVIEW:
                    lines.append("%s %s" % (it.original, PH_REVIEW))
                elif it.translated:
                    lines.append(it.translated)
                else:
                    lines.append(it.original)
        return "\n".join(lines)

    # ── 手动改字（P0-4）：沿用原块 ID，重新扫描敏感，触发该块重译 ──────────
    def edit_original(self, model: DisplayModel, block: TextBlock, new_text: str) -> DisplayItem:
        self.privacy.unblock_after_edit(block, new_text)
        for it in model.items:
            if it.block_id == block.block_id:
                it.original = new_text
                it.sensitive = block.sensitive
                return it
        raise KeyError(block.block_id)