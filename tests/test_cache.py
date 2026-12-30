"""会话与缓存（P1-2）：缓存键、会话内复用、留存确认、清除缓存。"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from screenshot_translator.config import AppConfig
from screenshot_translator.session_cache import SessionCache


class CacheKeyTest(unittest.TestCase):
    def setUp(self):
        self.t = AppConfig().thresholds
        self.cache = SessionCache(self.t)

    def test_key_depends_on_image_langs_target_version(self):
        k = self.cache.make_key(b"img", "en", "zh")
        self.assertNotEqual(k, self.cache.make_key(b"img2", "en", "zh"))      # 图片内容
        self.assertNotEqual(k, self.cache.make_key(b"img", "ja", "zh"))       # 源语种对
        self.assertNotEqual(k, self.cache.make_key(b"img", "en", "ja"))       # 目标语种
        old_version = self.t.cache_version
        try:
            self.t.cache_version = "v9.9"
            self.assertNotEqual(k, self.cache.make_key(b"img", "en", "zh"))   # 版本号
        finally:
            self.t.cache_version = old_version
        self.assertEqual(k, self.cache.make_key(b"img", "en", "zh"))          # 稳定可复现

    def test_memory_only_by_default_no_disk(self):
        self.cache.put("k", {"a": 1})
        self.assertEqual(self.cache.get("k"), {"a": 1})
        self.assertFalse(self.cache.retention_enabled)

    def test_retention_requires_explicit_confirmation_and_writes_disk(self):
        d = tempfile.mkdtemp(prefix="st_cache_")
        try:
            cache = SessionCache(self.t, persist_dir=d)
            self.assertFalse(cache.enable_retention())               # 未确认 → 不开启
            self.assertFalse(cache.retention_enabled)
            self.assertTrue(cache.enable_retention(confirm=True))    # 显式确认
            self.assertTrue(cache.retention_enabled)
            self.assertIn("retention_enabled", cache.retention_events)
            cache.put("key1", {"x": 1})
            self.assertTrue(os.path.isfile(os.path.join(d, "key1.json")))
            # 清除缓存：同步清理磁盘
            cache.clear()
            self.assertIsNone(cache.get("key1"))
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".json")], [])
            # 关闭留存：也清干净
            cache.put("key2", {"x": 2})
            cache.disable_retention()
            self.assertFalse(cache.retention_enabled)
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".json")], [])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_clear_without_persist_dir_is_safe(self):
        self.cache.put("k", 1)
        self.cache.clear()
        self.assertIsNone(self.cache.get("k"))


if __name__ == "__main__":
    unittest.main()