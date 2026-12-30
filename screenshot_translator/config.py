"""配置与阈值口径（设计书 C6：口径写死、数值可配、默认值见附录 B）。

所有阈值集中在这里定义，业务模块只允许引用这些字段，不得自行发明口径。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Tuple


@dataclass
class Thresholds:
    """设计书附录 B 的待确认数值，默认值即 B-1 ~ B-5 的默认口径。"""

    # B-1 质量门阈值（块级置信度均值口径）
    quality_t1: float = 0.85          # >= T1 直接继续
    quality_t2: float = 0.60          # T2 <= 均值 < T1 需确认；< T2 无效

    # B-2 输入上限
    max_file_bytes: int = 10 * 1024 * 1024      # 单图 <= 10MB
    max_pixels: int = 4000 * 4000               # 像素 <= 4000x4000
    max_side: int = 4000                        # 超限等比缩放，缩后仍超则拒绝

    # B-3 重试与降级
    max_auto_retries: int = 3                   # 单块自动重试上限
    consecutive_fail_degrade: int = 2           # 同块连续 2 次失败提前降级
    degr_failure_rate: float = 0.30             # 外部能力 5 分钟滚动失败率 > 30% 置"降级中"
    degr_window_seconds: int = 300

    # 质量门待确认超时（设计书第四章（二）2 / 表 4）
    confirm_timeout_seconds: int = 60

    # 长文本上限（C3，具体数值以实施配置为准）
    max_block_chars: int = 2000                 # 单块超过该长度按母块切分
    max_total_chars: int = 50000                # 单图总长度上限

    # 缓存版本号（B：缓存键含版本号）
    cache_version: str = "v2.0"


@dataclass
class InputPolicy:
    """接入层输入校验清单（设计书第四章（一）1 / P1-1）。"""

    allowed_formats: Tuple[str, ...] = ("PNG", "JPEG", "WEBP", "BMP")
    reject_formats: Tuple[str, ...] = ("SVG",)          # SVG 一律拒绝
    animated_policy: str = "first_frame"                # 动图只允许取静态首帧（须声明）


@dataclass
class PrivacyPolicy:
    """对外发送字段白名单（设计书第五章 / P0-1）。"""

    allowed_outbound_fields: Tuple[str, ...] = ("text", "lang", "block_id")
    # 敏感内容扫描规则：命中即标 sensitive 并阻断该块外发
    sensitive_patterns: Tuple[Tuple[str, str], ...] = (
        ("id_card", r"(?<!\d)\d{17}[\dXx](?!\d)"),               # 18 位身份证号
        ("mobile", r"(?<!\d)1[3-9]\d{9}(?!\d)"),                  # 手机号
        ("email", r"[\w.+-]+@[\w-]+\.[\w.-]+"),                   # 邮箱
        ("api_key", r"(?i)(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+"),
    )


@dataclass
class AppConfig:
    thresholds: Thresholds = field(default_factory=Thresholds)
    input_policy: InputPolicy = field(default_factory=InputPolicy)
    privacy: PrivacyPolicy = field(default_factory=PrivacyPolicy)

    # 目标语种清单与默认目标（设计书第四章（二）1）
    target_languages: List[str] = field(default_factory=lambda: ["zh", "en", "ja", "ko", "fr", "de"])
    default_target_by_ui_lang: Dict[str, str] = field(
        default_factory=lambda: {"zh": "en", "en": "zh", "ja": "zh"}
    )

    def default_target(self, ui_lang: str) -> str:
        return self.default_target_by_ui_lang.get(ui_lang, "en")

    @classmethod
    def from_dict(cls, data: dict) -> "AppConfig":
        """从 dict 覆盖阈值（配置化，不改契约）。"""
        cfg = cls()
        for key, value in (data or {}).items():
            if hasattr(cfg.thresholds, key):
                setattr(cfg.thresholds, key, value)
        return cfg