"""接入与交互层（设计书第四章（一）1 / P1-1 / P1-4）。

职责：接收截图并过输入校验清单、读取目标语言、维护任务序号（序号/取消/幂等）、
对外转交与承接后续动作。不解析图像内容，不做敏感内容判定。
"""
from __future__ import annotations

import io
import math
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from PIL import Image

from .config import AppConfig, InputPolicy
from .models import StageMetrics


@dataclass
class ValidationResult:
    ok: bool
    error_code: Optional[str] = None
    message: str = ""
    width: int = 0
    height: int = 0
    fmt: str = ""
    scaled: bool = False
    image: Optional[Image.Image] = None
    events: List[str] = field(default_factory=list)


class InputValidator:
    """输入校验清单（设计书第四章（一）1）：
    格式白名单 PNG/JPG/WebP/BMP；拒绝 SVG/动图（首帧须声明）；单图 <= 10MB；
    像素 <= 4000x4000（超限等比缩放，缩后仍超则拒绝）；文件名不参与路径拼接，
    不写入日志正文；粘贴内容按未知字节流对待。
    """

    ANIMATED_FORMATS = {"GIF", "APNG", "TIFF"}

    def __init__(self, policy: InputPolicy, config: AppConfig):
        self.policy = policy
        self.t = config.thresholds

    def validate(self, data: bytes, filename: Optional[str] = None,
                 allow_first_frame: bool = False) -> ValidationResult:
        events: List[str] = []
        # 1) 字节流校验：空、超体积
        if not data:
            return ValidationResult(ok=False, error_code="input_rejected",
                                    message="文件为空，无法识别")
        if len(data) > self.t.max_file_bytes:
            return ValidationResult(ok=False, error_code="input_rejected",
                                    message="单图需 ≤10MB")

        # 2) SVG / 文本类直接拒绝（按内容嗅探，不信任扩展名与文件名）
        head = data[:512].lstrip()
        low = head.lower()
        if low.startswith(b"<svg") or low.startswith(b"<?xml") or b"<svg" in low[:200]:
            return ValidationResult(ok=False, error_code="input_rejected",
                                    message="不支持 SVG/矢量图，请转换为 PNG/JPG 后再试")

        # 3) 解码并识别真实格式（不信任文件名）
        try:
            img = Image.open(io.BytesIO(data))
            fmt = (img.format or "").upper()
            img.load()
        except Exception:
            return ValidationResult(ok=False, error_code="input_rejected",
                                    message="无法解析该文件，请确认是图片")

        animated = fmt in ("GIF", "TIFF") or getattr(img, "n_frames", 1) > 1
        if animated:
            if not allow_first_frame:
                return ValidationResult(
                    ok=False, error_code="input_rejected",
                    message="不支持动图，如确需处理请显式声明取静态首帧")
            events.append("animated_first_frame_only")
            # 声明取首帧：只保留首帧（Image.open 默认定位在第 0 帧），转交预处理统一转 RGB

        if fmt not in self.policy.allowed_formats and not (animated and allow_first_frame):
            return ValidationResult(ok=False, error_code="input_rejected",
                                    message="仅支持 PNG/JPG/WebP/BMP")

        # 4) 像素上限：超限等比缩放，缩后仍超则拒绝
        w, h = img.size
        pixels = w * h
        if pixels > self.t.max_pixels or max(w, h) > self.t.max_side:
            # 解压炸弹保护：超过硬上限直接拒绝，不尝试缩放
            if pixels > self.t.max_pixels * 4:
                return ValidationResult(ok=False, error_code="input_rejected",
                                        message="图片像素过大（超过上限 4 倍），已拒绝")
            scale = min(self.t.max_side / max(w, h), math.sqrt(self.t.max_pixels / pixels))
            new_w, new_h = max(1, int(w * scale)), max(1, int(h * scale))
            img = img.resize((new_w, new_h))
            w, h = img.size
            events.append("image_downscaled")
            if w * h > self.t.max_pixels or max(w, h) > self.t.max_side:
                return ValidationResult(ok=False, error_code="input_rejected",
                                        message="图片像素超限，缩放后仍超出上限")

        return ValidationResult(ok=True, width=w, height=h, fmt=fmt,
                                scaled=events != [], image=img, events=events)


@dataclass
class Task:
    task_seq: int
    target_lang: str
    ui_lang: str = "zh"
    created_at: float = field(default_factory=time.time)


class AccessLayer:
    """任务序号与操作语义（设计书第五章表 4 / P1-4）：
    每次提交分配单调递增任务序号；结果只接受最新序号，旧序号返回丢弃；
    取消不回填；重译/重试按"任务序号 + 块 ID"幂等去重。
    """

    def __init__(self, validator: InputValidator, config: AppConfig):
        self.validator = validator
        self.config = config
        self._seq = 0
        self._latest_seq = 0
        self._cancelled: Set[int] = set()
        self._inflight: Set[Tuple[int, str]] = set()
        self.events: List[str] = []
        self.metrics: Dict[str, StageMetrics] = {}

    # ── 提交与任务序号 ──────────────────────────────────────────────────────
    def submit_task(self, ui_lang: str = "zh", target_lang: Optional[str] = None) -> Task:
        self._seq += 1
        self._latest_seq = self._seq
        return Task(task_seq=self._seq, target_lang=target_lang or self.config.default_target(ui_lang),
                    ui_lang=ui_lang)

    def is_current(self, task_seq: int) -> bool:
        return task_seq == self._latest_seq and task_seq not in self._cancelled

    def accept_result(self, task_seq: int) -> bool:
        """结果只接受最新序号；旧序号返回丢弃。"""
        if task_seq != self._latest_seq:
            self._record("task_superseded")
            return False
        if task_seq in self._cancelled:
            return False
        return True

    def cancel(self, task_seq: int) -> None:
        self._cancelled.add(task_seq)
        self._record("task_cancelled")

    def is_cancelled(self, task_seq: int) -> bool:
        return task_seq in self._cancelled

    # ── 幂等去重：任务序号 + 块 ID ─────────────────────────────────────────
    def try_begin_retry(self, task_seq: int, block_id: str) -> bool:
        """幂等去重：进行中的同键请求不重复发起；返回 False 表示应跳过本次请求。"""
        key = (task_seq, block_id)
        if key in self._inflight:
            return False
        self._inflight.add(key)
        return True

    def end_retry(self, task_seq: int, block_id: str) -> None:
        self._inflight.discard((task_seq, block_id))

    # ── 输入校验转交 ───────────────────────────────────────────────────────
    def validate_input(self, data: bytes, filename: Optional[str] = None,
                       allow_first_frame: bool = False) -> ValidationResult:
        start = time.time()
        res = self.validator.validate(data, filename, allow_first_frame)
        m = self.metrics.setdefault("access", StageMetrics(stage="access"))
        m.elapsed_ms += (time.time() - start) * 1000
        if res.ok:
            m.ok += 1
        else:
            m.failed += 1
            m.reason_buckets["input_rejected"] = m.reason_buckets.get("input_rejected", 0) + 1
            self._record("input_rejected")
        return res

    def _record(self, event: str) -> None:
        self.events.append(event)