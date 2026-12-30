"""数据契约（严格对应设计书表 3 / 表 4 / 第五章 / P0-2 / P0-3）。

字段名一经冻结不得改动；新增字段须走变更评审（ADR-006）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple


# ── 译文状态与失败原因（设计书 P0-3）────────────────────────────────────────
class BlockStatus(str, Enum):
    SUCCESS = "success"            # 成功
    SKIPPED = "skipped"            # 跳过（已是目标语种）
    FAILED = "failed"              # 失败
    PARTIAL = "partial"            # 部分成功


class FailReason(str, Enum):
    TIMEOUT = "timeout"                    # 超时
    RATE_LIMIT = "rate_limit"              # 限流
    SERVICE_UNAVAILABLE = "unavailable"    # 服务不可用
    CONTENT_REJECTED = "rejected"          # 内容被拒
    BLOCK_TOO_LONG = "too_long"            # 块过长


# 可重试的失败原因（设计书第四章（二）3：超时/限流按退避自动重试）
RETRYABLE_REASONS = {FailReason.TIMEOUT, FailReason.RATE_LIMIT, FailReason.SERVICE_UNAVAILABLE}


class BlockType(str, Enum):
    TITLE = "title"
    PARAGRAPH = "paragraph"
    BUTTON = "button"
    TABLE_CELL = "table_cell"
    WATERMARK = "watermark"


# 不参与阅读序排名的块类型（设计书第四章 3：按钮、水印不参与阅读序排名）
NON_READING_TYPES = frozenset({BlockType.WATERMARK.value})


@dataclass
class TextBlock:
    """扩展后的文本块序列（设计书表 3，P0-2 的 11 个字段）。"""

    block_id: str                       # 块ID：识别阶段生成，此后不变
    parent_id: Optional[str] = None     # 母块ID：子块才有，指向所属母块
    block_type: str = BlockType.PARAGRAPH.value
    bbox: Optional[Tuple[int, int, int, int]] = None   # 坐标框 (x, y, w, h)
    text: str = ""                      # 原文
    lines: List[str] = field(default_factory=list)     # 行结构：块内多行文本的行级边界
    lang: str = "unknown"               # 语种
    confidence: float = 0.0             # 置信度
    reading_order: int = 0              # 阅读序
    sensitive: bool = False             # 敏感标记：由隐私模块回填
    segments: int = 1                   # 切分段数

    @property
    def is_segment(self) -> bool:
        return self.parent_id is not None

    def to_dict(self) -> dict:
        return {
            "block_id": self.block_id,
            "parent_id": self.parent_id,
            "block_type": self.block_type,
            "bbox": list(self.bbox) if self.bbox else None,
            "text": self.text,
            "lines": list(self.lines),
            "lang": self.lang,
            "confidence": self.confidence,
            "reading_order": self.reading_order,
            "sensitive": self.sensitive,
            "segments": self.segments,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TextBlock":
        bbox = data.get("bbox")
        return cls(
            block_id=data["block_id"],
            parent_id=data.get("parent_id"),
            block_type=data.get("block_type", BlockType.PARAGRAPH.value),
            bbox=tuple(bbox) if bbox else None,
            text=data.get("text", ""),
            lines=list(data.get("lines") or []),
            lang=data.get("lang", "unknown"),
            confidence=float(data.get("confidence", 0.0)),
            reading_order=int(data.get("reading_order", 0)),
            sensitive=bool(data.get("sensitive", False)),
            segments=int(data.get("segments", 1)),
        )


@dataclass
class TranslationResult:
    """逐块译文（设计书表 3，P0-3）：状态四值 + 失败原因五类 + 可重试标记。"""

    block_id: str
    translated_text: str = ""
    status: str = BlockStatus.FAILED.value
    fail_reason: Optional[str] = None
    retryable: bool = False

    def to_dict(self) -> dict:
        return {
            "block_id": self.block_id,
            "translated_text": self.translated_text,
            "status": self.status,
            "fail_reason": self.fail_reason,
            "retryable": self.retryable,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "TranslationResult":
        return cls(
            block_id=data["block_id"],
            translated_text=data.get("translated_text", ""),
            status=data.get("status", BlockStatus.FAILED.value),
            fail_reason=data.get("fail_reason"),
            retryable=bool(data.get("retryable", False)),
        )


@dataclass
class QualityVerdict:
    """质量门判定结论（设计书第四章 2 / P0-4）。"""

    decision: str                  # continue / confirm / invalid
    avg_confidence: float = 0.0
    reason: str = ""               # no_text / low_quality / ok
    low_conf_blocks: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "decision": self.decision,
            "avg_confidence": round(self.avg_confidence, 4),
            "reason": self.reason,
            "low_conf_blocks": list(self.low_conf_blocks),
        }


@dataclass
class DisplayItem:
    """展示模型：原文 ↔ 译文 ↔ 位置 ↔ 阅读序 ↔ 状态 ↔ 占位标记。"""

    block_id: str
    reading_order: int
    bbox: Optional[Tuple[int, int, int, int]]
    original: str
    translated: str
    status: str
    fail_reason: Optional[str]
    retryable: bool
    placeholder: str = ""          # [原文·未翻译] / [跳过·已是目标语种] / [需复核] / [敏感·未外发]
    sensitive: bool = False
    block_type: str = BlockType.PARAGRAPH.value
    segments_expected: int = 1
    segments_received: int = 0

    def to_dict(self) -> dict:
        return {
            "block_id": self.block_id,
            "reading_order": self.reading_order,
            "bbox": list(self.bbox) if self.bbox else None,
            "original": self.original,
            "translated": self.translated,
            "status": self.status,
            "fail_reason": self.fail_reason,
            "retryable": self.retryable,
            "placeholder": self.placeholder,
            "sensitive": self.sensitive,
            "block_type": self.block_type,
            "segments_expected": self.segments_expected,
            "segments_received": self.segments_received,
        }


@dataclass
class StageMetrics:
    """最小可观测指标集（设计书 P1-3）：每阶段耗时、成功/失败计数、失败原因分桶。"""

    stage: str
    elapsed_ms: float = 0.0
    ok: int = 0
    failed: int = 0
    reason_buckets: Dict[str, int] = field(default_factory=dict)
    sensitive_blocked: int = 0
    sensitive_types: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "stage": self.stage,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "ok": self.ok,
            "failed": self.failed,
            "reason_buckets": dict(self.reason_buckets),
            "sensitive_blocked": self.sensitive_blocked,
            "sensitive_types": dict(self.sensitive_types),
        }


# 事件名（设计书表 6，与用户话术一一对应；话术与事件禁止静默失败）
EVENTS = {
    "input_rejected": "input_rejected",
    "no_text_found": "no_text_found",
    "quality_confirm": "quality_confirm",
    "quality_invalid": "quality_invalid",
    "block_skipped": "block_skipped",
    "text_split": "text_split",
    "text_truncated": "text_truncated",
    "translate_failed": "translate_failed",
    "degraded_original_only": "degraded_original_only",
    "sensitive_blocked": "sensitive_blocked",
    "task_superseded": "task_superseded",
    "task_cancelled": "task_cancelled",
}


def new_block_id(index: int) -> str:
    return "b-%03d" % index