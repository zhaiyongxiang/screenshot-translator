"""隐私边界模块（设计书第四章（二）2 / 表 2-1 / P0-1）。

只做两件事：
1. 基于识别文本做敏感内容扫描并打敏感标记（识别完成后、外发前）；
2. 按分跳清单与字段白名单约束对外发送。默认不留存。

横切规则：每一跳独立生效，任何模块不得假设上游已检查。
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

from .config import PrivacyPolicy
from .models import TextBlock


class PrivacyBoundary:
    def __init__(self, policy: PrivacyPolicy):
        self.policy = policy
        self._compiled = [(name, re.compile(pat)) for name, pat in policy.sensitive_patterns]

    # ── 识别完成后、外发前的敏感扫描（P0-1 的口径修正）──────────────────────
    def scan_blocks(self, blocks: List[TextBlock]) -> Tuple[List[TextBlock], Dict[str, int]]:
        """对识别产出的文本块做敏感字段扫描，命中即标 sensitive；返回 (blocks, 命中类型计数)。

        子块（长文本切分）单独扫描自己那一段；母块命中或是任一子块命中，则母块与
        其全部子块一并阻断外发——敏感判定以"将外发的块"为单位，宁严勿漏。
        """
        hits: Dict[str, int] = {}
        for block in blocks:
            text = block.text or ""
            for name, rx in self._compiled:
                if rx.search(text):
                    block.sensitive = True
                    hits[name] = hits.get(name, 0) + 1
                    break                      # 同一块命中多类只记首个类型，避免重复计数
        # 母块 <-> 子块 的敏感标记双向传播
        by_parent = {b.block_id: b for b in blocks if not b.is_segment}
        for block in blocks:
            if block.is_segment and block.sensitive:
                parent = by_parent.get(block.parent_id)
                if parent is not None:
                    parent.sensitive = True
        for block in blocks:
            if block.is_segment:
                parent = by_parent.get(block.parent_id)
                if parent is not None and parent.sensitive:
                    block.sensitive = True
        return blocks, hits

    # ── 对外发送载荷字段白名单（只允许原文文本、语种、块 ID）────────────────
    def filter_outbound(self, payload: dict) -> dict:
        """白名单是"允许清单"而非"禁止清单"：清单外字段默认不发。"""
        allowed = set(self.policy.allowed_outbound_fields)
        return {k: v for k, v in payload.items() if k in allowed}

    def build_outbound_payload(self, block: TextBlock) -> dict:
        """单块对外发送载荷：只发原文文本、语种、块 ID。"""
        return self.filter_outbound(
            {"text": block.text, "lang": block.lang, "block_id": block.block_id}
        )

    def is_outbound_allowed(self, block: TextBlock) -> bool:
        """命中敏感标记的块阻断外发（仅本地展示，用户改字/遮蔽后重新扫描放行）。"""
        return not block.sensitive

    def unblock_after_edit(self, block: TextBlock, new_text: str) -> TextBlock:
        """用户改字/遮蔽后重新扫描：不再命中则解除敏感标记。"""
        block.text = new_text
        block.sensitive = any(rx.search(new_text) for _, rx in self._compiled)
        return block

    # ── 接入层只提示风险，不做内容级判定 ───────────────────────────────────
    @staticmethod
    def access_prompt() -> str:
        return "本图将送去识别与翻译，敏感信息请先打码；如勾选本地处理则默认不外发"