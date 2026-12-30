"""会话与缓存（设计书第四章（二）4 / P1-2）。

缓存键 = 图片内容哈希 + 源语种对 + 目标语种 + 版本号；作用域仅当前会话、仅本用户，不跨用户共享。
默认缓存只在本会话内存有效、会话结束即清；开启"留存"需显式确认后才写入本地磁盘。
任何"清除缓存"入口必须同步清理识别结果、译文、术语表。
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, Optional

from .config import Thresholds


class SessionCache:
    def __init__(self, thresholds: Thresholds, persist_dir: Optional[str] = None):
        self.t = thresholds
        self.persist_dir = persist_dir
        self._mem: Dict[str, Any] = {}
        self.retention_enabled = False           # 默认不留存（A4）
        self.retention_events: list = []

    # ── 缓存键 ───────────────────────────────────────────────────────────────
    def make_key(self, image_bytes: bytes, source_langs: str, target_lang: str) -> str:
        h = hashlib.sha256(image_bytes).hexdigest()
        raw = "|".join([h, source_langs, target_lang, self.t.cache_version])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    # ── 会话内读写（默认）───────────────────────────────────────────────────
    def get(self, key: str) -> Optional[Any]:
        return self._mem.get(key)

    def put(self, key: str, value: Any) -> None:
        self._mem[key] = value
        if self.retention_enabled and self.persist_dir:
            os.makedirs(self.persist_dir, exist_ok=True)
            path = os.path.join(self.persist_dir, key + ".json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(value, f, ensure_ascii=False)
                f.write("\n")

    # ── 留存开关（开启需显式确认并记日志事件）──────────────────────────────
    def enable_retention(self, confirm: bool = False) -> bool:
        if not confirm:
            return False
        self.retention_enabled = True
        self.retention_events.append("retention_enabled")
        return True

    def disable_retention(self) -> None:
        self.retention_enabled = False
        self._mem.clear()
        self.retention_events.append("retention_disabled")
        self.clear_disk()

    # ── 清除缓存：同步清理识别结果、译文、术语表 ───────────────────────────
    def clear(self) -> None:
        self._mem.clear()
        self.clear_disk()

    def clear_disk(self) -> None:
        if not self.persist_dir or not os.path.isdir(self.persist_dir):
            return
        for name in os.listdir(self.persist_dir):
            if name.endswith(".json"):
                try:
                    os.remove(os.path.join(self.persist_dir, name))
                except OSError:
                    pass