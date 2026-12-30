"""语言配置管理（设计书第四章（二）1）：目标语种清单、默认值、快捷切换。

不判断截图里是什么语种（那是识别模块的事），只回答"可选什么、默认什么"。
"""
from __future__ import annotations

from typing import List

from .config import AppConfig


class LanguageConfig:
    def __init__(self, config: AppConfig):
        self.config = config

    def targets(self) -> List[str]:
        return list(self.config.target_languages)

    def default_target(self, ui_lang: str) -> str:
        return self.config.default_target(ui_lang)

    def is_target(self, lang: str, target: str) -> bool:
        """识别出的语种与目标一致 → 提示"无需翻译"。"""
        return (lang or "").lower() == (target or "").lower()