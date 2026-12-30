"""图像预处理（设计书第四章（一）2，P1-5 后职责只有一个：归一化）。

归一化：缩放、方向、格式；不做可读性判定（可读性判定在识别之后由质量门执行）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import List

from PIL import Image, ImageOps

from .access import ValidationResult
from .config import AppConfig
from .models import StageMetrics


@dataclass
class PreprocessedImage:
    image: Image.Image
    width: int
    height: int
    fmt: str
    events: List[str] = field(default_factory=list)


class Preprocessor:
    def __init__(self, config: AppConfig):
        self.t = config.thresholds
        self.metrics = StageMetrics(stage="preprocess")

    def normalize(self, validated: ValidationResult) -> PreprocessedImage:
        """输入：接入层已校验的图像；输出：归一化图像（含方向修正、RGBA→RGB）。"""
        start = time.time()
        img = validated.image
        if img is None:  # pragma: no cover - 校验层已保证
            raise ValueError("validated.image is None")
        events: List[str] = []
        # 方向修正（EXIF 旋转）
        try:
            img = ImageOps.exif_transpose(img)
            events.append("exif_transposed")
        except Exception:
            pass
        # 统一转 RGB（去 alpha，避免后续识别/叠加颜色异常）
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
            events.append("converted_rgb")
        # 兜底尺寸检查（校验层已做，这里只保证不变量）
        if max(img.size) > self.t.max_side or img.size[0] * img.size[1] > self.t.max_pixels:
            img.thumbnail((self.t.max_side, self.t.max_side))
            events.append("thumbnailed")
        self.metrics.elapsed_ms += (time.time() - start) * 1000
        self.metrics.ok += 1
        return PreprocessedImage(image=img, width=img.size[0], height=img.size[1],
                                 fmt=validated.fmt, events=events)