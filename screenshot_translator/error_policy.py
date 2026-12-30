"""错误与降级模块（设计书第四章（二）3 / 第八章，P0-3 / P1-3）。

职责：统一错误分类、用户话术、事件名与重试阈值；维护外部翻译能力 5 分钟滚动失败率，
超过 30% 置"降级中"并把状态位暴露给健康检查。不替业务模块做业务判断。
"""
from __future__ import annotations

import time
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

from .config import Thresholds
from .models import BlockStatus, EVENTS, FailReason, RETRYABLE_REASONS, StageMetrics, TranslationResult


# 错误码 → (用户话术要点, 事件名)（设计书表 6：话术与事件一一对应，禁止静默失败）
ERROR_CATALOG: Dict[str, Tuple[str, str]] = {
    "input_rejected": ("仅支持 PNG/JPG/WebP/BMP，单图 ≤10MB，像素 ≤4000×4000", EVENTS["input_rejected"]),
    "no_text_found": ("这张图里没检测到可翻译的文字，请换一张图", EVENTS["no_text_found"]),
    "quality_confirm": ("图片清晰度偏低，确认继续 / 重新截图 / 取消", EVENTS["quality_confirm"]),
    "quality_invalid": ("画面文字无法辨认，建议放大或重新截图", EVENTS["quality_invalid"]),
    "block_skipped": ("跳过（已是目标语种）", EVENTS["block_skipped"]),
    "text_split": ("长文本已按块切分，结果按段序回填", EVENTS["text_split"]),
    "text_truncated": ("文本超出上限，已处理前一部分，可分段提交", EVENTS["text_truncated"]),
    "translate_failed": ("部分内容没翻译出来，可单条重试或重试全部", EVENTS["translate_failed"]),
    "degraded_original_only": ("翻译暂不可用，已保留原文，可稍后重试", EVENTS["degraded_original_only"]),
    "sensitive_blocked": ("检测到敏感内容，默认不留存、该块不外发", EVENTS["sensitive_blocked"]),
    "task_superseded": ("已有更新的任务，旧结果已忽略", EVENTS["task_superseded"]),
    "task_cancelled": ("任务已取消", EVENTS["task_cancelled"]),
}


def message_for(error_code: str) -> str:
    """把错误码翻译成用户话术（话术与事件一一对应，禁止静默失败）。"""
    return ERROR_CATALOG.get(error_code, ("发生未知错误", "unknown"))[0]


def event_for(error_code: str) -> str:
    return ERROR_CATALOG.get(error_code, ("", "unknown"))[1]


class RetryPolicy:
    """单块重试阈值（设计书第四章（二）3 / P0-3）。

    超时与限流（及服务不可用）按退避自动重试，单块最多 max_auto_retries 次；
    同块连续 consecutive_fail_degrade 次失败提前降级，不再自动重试。
    内容被拒、块过长两类不重试（重试也不会成功）。
    """

    def __init__(self, thresholds: Thresholds):
        self.t = thresholds
        self._attempts: Dict[str, int] = {}      # 块ID -> 已自动重试次数
        self._consecutive_fail: Dict[str, int] = {}

    def can_auto_retry(self, block_id: str, reason: Optional[FailReason]) -> bool:
        if reason not in RETRYABLE_REASONS:
            return False
        if self._attempts.get(block_id, 0) >= self.t.max_auto_retries:
            return False
        if self._consecutive_fail.get(block_id, 0) >= self.t.consecutive_fail_degrade:
            return False
        return True

    def record_failure(self, block_id: str, reason: Optional[FailReason]) -> None:
        self._attempts[block_id] = self._attempts.get(block_id, 0) + 1
        if reason in RETRYABLE_REASONS:
            self._consecutive_fail[block_id] = self._consecutive_fail.get(block_id, 0) + 1
        else:
            self._consecutive_fail[block_id] = 0

    def record_success(self, block_id: str) -> None:
        self._consecutive_fail[block_id] = 0

    def reset(self, block_id: str) -> None:
        """手动单条/全部重试时重置该块的自动重试计数（用户显式触发的重试不受自动上限约束）。"""
        self._attempts.pop(block_id, None)
        self._consecutive_fail.pop(block_id, None)

    def reset_all(self) -> None:
        """一次翻译调用开始时清空全部计数（块 ID 在任务间会复用）。"""
        self._attempts.clear()
        self._consecutive_fail.clear()

    def backoff_seconds(self, attempt: int) -> float:
        """退避策略：0.5s、1s、2s……（示意实现，可配）。"""
        return 0.5 * (2 ** max(0, attempt))


class DegradationPolicy:
    """降级触发条件集中定义（设计书第八章 / P0-3）。"""

    def __init__(self, thresholds: Thresholds):
        self.t = thresholds
        self._events: Deque[Tuple[float, bool]] = deque()   # (ts, ok)

    # -- 外部能力健康：5 分钟滚动失败率 > 30% → 降级中 -----------------------
    def record_call(self, ok: bool, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self._events.append((now, ok))
        cutoff = now - self.t.degr_window_seconds
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    def rolling_failure_rate(self, now: Optional[float] = None) -> float:
        now = time.time() if now is None else now
        cutoff = now - self.t.degr_window_seconds
        recent = [ok for ts, ok in self._events if ts >= cutoff]
        if not recent:
            return 0.0
        return sum(1 for ok in recent if not ok) / len(recent)

    def is_degrading(self, now: Optional[float] = None) -> bool:
        return self.rolling_failure_rate(now) > self.t.degr_failure_rate

    # -- 整图级判定 ----------------------------------------------------------
    def image_level(self, results: List[TranslationResult]) -> str:
        """整图全块失败、或识别结果为空 → 'original_only' 降级态；否则 'ok'。"""
        if not results:
            return "original_only"
        if all(r.status == BlockStatus.FAILED.value for r in results):
            return "original_only"
        return "ok"

    @staticmethod
    def block_degraded(result: TranslationResult) -> bool:
        """同块自动重试耗尽或连续失败 → 该块标降级（不再自动重试，仍可手动重试）。"""
        return result.status == BlockStatus.FAILED.value and not result.retryable


class ErrorReporter:
    """可观测性（设计书 P1-3）：阶段耗时、成功/失败计数、失败原因分桶、敏感拦截计数。"""

    def __init__(self) -> None:
        self.stages: Dict[str, StageMetrics] = {}

    def stage(self, name: str) -> StageMetrics:
        if name not in self.stages:
            self.stages[name] = StageMetrics(stage=name)
        return self.stages[name]

    def snapshot(self) -> Dict[str, dict]:
        return {
            name: {
                "elapsed_ms": round(m.elapsed_ms, 2),
                "ok": m.ok,
                "failed": m.failed,
                "reason_buckets": dict(m.reason_buckets),
                "sensitive_blocked": m.sensitive_blocked,
                "sensitive_types": dict(m.sensitive_types),
            }
            for name, m in self.stages.items()
        }