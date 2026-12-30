"""测试公共夹具：合成图片字节、桩识别器、桩翻译 Provider。"""
from __future__ import annotations

import io
from typing import Dict, List, Optional

from PIL import Image

from screenshot_translator.models import FailReason
from screenshot_translator.orchestrator import TranslationError


def png_bytes(size=(120, 120), color=(250, 250, 250), fmt="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


def raw_block(text: str, lang: str = "en", confidence: float = 0.95,
              block_type: str = "paragraph", bbox=(0, 0, 200, 24)) -> dict:
    return {"bbox": list(bbox), "text": text, "lang": lang, "confidence": confidence,
            "block_type": block_type}


class StubRecognizer:
    """识别器桩：返回固定原始块列表，不读取图像内容。"""

    def __init__(self, items: Optional[List[dict]] = None):
        self.items = list(items or [])
        self.calls = 0

    def recognize(self, img):
        self.calls += 1
        return [dict(x) for x in self.items]


class RecordingProvider:
    """翻译 Provider 桩：记录每次外发载荷，按 {block_id: text} 或前缀规则返回。"""

    def __init__(self, prefix: str = "T:", fail: Optional[Dict[str, FailReason]] = None,
                 mapping: Optional[Dict[str, str]] = None):
        self.prefix = prefix
        self.fail = dict(fail or {})
        self.mapping = dict(mapping or {})
        self.calls: List[dict] = []

    def translate(self, items, target_lang):
        self.calls.append({"items": [dict(it) for it in items], "target": target_lang})
        out = {}
        for it in items:
            bid = it["block_id"]
            if bid in self.fail:
                raise TranslationError(self.fail[bid])
            if bid in self.mapping:
                out[bid] = self.mapping[bid]
            else:
                out[bid] = "%s%s" % (self.prefix, it["text"])
        return out

    @property
    def all_keys(self):
        return {k for c in self.calls for it in c["items"] for k in it}

    @property
    def sent_ids(self):
        return [it["block_id"] for c in self.calls for it in c["items"]]

    @property
    def sent_texts(self):
        return [it["text"] for c in self.calls for it in c["items"]]


class SequenceProvider:
    """按调用次序返回结果的 Provider 桩：用于验证重试次数与乱序返回。

    script: 列表，每项为 "ok" 或 FailReason（某次调用的整体结果）。
    """

    def __init__(self, script: List[object], mapping: Optional[Dict[str, str]] = None):
        self.script = list(script)
        self.mapping = dict(mapping or {})
        self.calls = 0

    def translate(self, items, target_lang):
        idx = min(self.calls, len(self.script) - 1)
        step = self.script[idx]
        self.calls += 1
        if isinstance(step, FailReason):
            raise TranslationError(step)
        return {it["block_id"]: self.mapping.get(it["block_id"], "OK:" + it["block_id"])
                for it in items}