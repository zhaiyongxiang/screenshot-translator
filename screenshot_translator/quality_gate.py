"""质量门（设计书第四章（一）2 / P0-4 / P1-5）。

判定发生在识别之后、编排之前：依据块级置信度均值分流 continue / confirm / invalid；
"需确认"进入 待确认 状态机，60 秒无操作按取消处理，不默认放行。
低置信度块（单块 < T2）标"需复核"，保留原文，支持手动改字后重翻。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from .config import AppConfig
from .models import NON_READING_TYPES, QualityVerdict, StageMetrics, TextBlock


class QualityGate:
    def __init__(self, config: AppConfig):
        self.t = config.thresholds
        self.metrics = StageMetrics(stage="quality_gate")

    def judge(self, blocks: List[TextBlock]) -> QualityVerdict:
        """口径：整图所有文本块置信度的算术平均。>=T1 continue；T2<=均值<T1 confirm；<T2 invalid。"""
        start = time.time()
        # 只统计参与阅读序的母块（水印不计入；切分子块与母块同置信度，不重复计入均值）
        scorable = [b for b in blocks
                    if not b.is_segment and b.block_type not in NON_READING_TYPES and b.text.strip()]
        if not scorable:
            self.metrics.failed += 1
            self.metrics.reason_buckets["no_text"] = self.metrics.reason_buckets.get("no_text", 0) + 1
            self.metrics.elapsed_ms += (time.time() - start) * 1000
            return QualityVerdict(decision="invalid", avg_confidence=0.0, reason="no_text")

        avg = sum(b.confidence for b in scorable) / len(scorable)
        low = [b.block_id for b in scorable if b.confidence < self.t.quality_t2]
        if avg >= self.t.quality_t1:
            decision, reason = "continue", "ok"
        elif avg >= self.t.quality_t2:
            decision, reason = "confirm", "low_quality"
        else:
            decision, reason = "invalid", "low_quality"
        self.metrics.elapsed_ms += (time.time() - start) * 1000
        self.metrics.ok += 1
        return QualityVerdict(decision=decision, avg_confidence=avg, reason=reason,
                              low_conf_blocks=low)

    # ── "需确认"状态机 ────────────────────────────────────────────────────
    def confirm_state(self, verdict: QualityVerdict) -> "ConfirmSession":
        return ConfirmSession(verdict, timeout_seconds=self.t.confirm_timeout_seconds)


@dataclass
class ConfirmSession:
    """待确认 → 用户三选一：确认继续（进编排）/ 重截（回接入层）/ 取消（回入口）。
    超时（默认 60 秒）按取消处理，不默认放行。
    """

    verdict: QualityVerdict
    timeout_seconds: int = 60
    created_at: float = field(default_factory=time.time)
    state: str = "pending"          # pending / continue / retake / cancelled

    def decide(self, action: str, now: Optional[float] = None) -> str:
        if self.state != "pending":
            return self.state
        if action == "continue":
            self.state = "continue"
        elif action == "retake":
            self.state = "retake"
        elif action == "cancel":
            self.state = "cancelled"
        else:
            raise ValueError("unknown action: %r" % action)
        return self.state

    def check_timeout(self, now: Optional[float] = None) -> str:
        now = time.time() if now is None else now
        if self.state == "pending" and (now - self.created_at) >= self.timeout_seconds:
            self.state = "cancelled"
            return "cancelled"
        return self.state