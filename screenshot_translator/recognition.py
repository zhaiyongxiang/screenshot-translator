"""文本识别与版面分析（设计书第四章（一）3 / P0-2）。

产出扩展后的文本块序列：块ID / 母块ID / 块类型 / 坐标框 / 原文 / 行结构 / 语种 /
置信度 / 阅读序 / 敏感标记 / 切分段数。它只回答"文字在哪、是什么"，不翻译、
不决定展示样式；敏感标记由隐私模块回填（识别层不判归属）。
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Tuple

from PIL import Image

from .access import ValidationResult
from .models import NON_READING_TYPES, BlockType, StageMetrics, TextBlock, new_block_id
from .preprocess import PreprocessedImage


class Recognizer:
    """识别器接口。实现方（OCR 引擎/桩）只需实现 recognize(img) -> 原始块列表。

    原始块格式：{"bbox": (x,y,w,h), "text": str, "lines": [...], "lang": str,
                "confidence": float, "block_type": str}
    """

    def recognize(self, img: Image.Image) -> List[dict]:  # pragma: no cover - 接口
        raise NotImplementedError


class DefaultRecognizer(Recognizer):
    """无 OCR 依赖时的默认实现（占位识别器）。

    真实部署可注入任意 OCR 识别器（见 README「接入真实 OCR」）；本实现保证契约字段
    与阅读序、行结构、块类型、切分标记的行为可测，便于在没有 OCR 环境时跑通链路。
    """

    def recognize(self, img: Image.Image) -> List[dict]:
        return []


class JsonRecognizer(Recognizer):
    """从 JSON 文件读取 OCR 结果（离线演示、复用已有识别产物、测试桩）。

    JSON 结构：[{"bbox":[x,y,w,h], "text":"...", "lines":["..."], "lang":"en",
                "confidence":0.93, "block_type":"paragraph"}, ...]
    """

    def __init__(self, path: str):
        self.path = path

    def recognize(self, img: Image.Image) -> List[dict]:
        import json
        with open(self.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            data = data.get("blocks", [])
        return [_normalize_raw_block(item) for item in data]


class CommandRecognizer(Recognizer):
    """外部 OCR 命令适配器（tesseract、PaddleOCR 包装脚本等，任意语言实现均可）。

    约定：命令模板含 {image} 占位符（替换为临时 PNG 路径）；命令向 stdout 输出 JSON
    块数组（字段同 JsonRecognizer）。识别失败/非零退出 → 返回空列表（由上层判"无文字"）；
    命令自身崩溃不会绕开质量门与隐私扫描。
    """

    def __init__(self, command: str, timeout: float = 60.0):
        self.command = command
        self.timeout = timeout

    def recognize(self, img: Image.Image) -> List[dict]:
        import json
        import os
        import shlex
        import subprocess
        import sys
        import tempfile

        if "{image}" not in self.command:
            raise ValueError("OCR 命令必须包含 {image} 占位符")
        fd, tmp = tempfile.mkstemp(suffix=".png", prefix="st_ocr_")
        os.close(fd)
        try:
            img.save(tmp, format="PNG")
            argv = [arg.replace("{image}", tmp) for arg in shlex.split(self.command, posix=(os.name != "nt"))]
            proc = subprocess.run(argv, capture_output=True, timeout=self.timeout, check=False)
            if proc.returncode != 0:
                sys.stderr.write("[ocr] 命令退出码 %s，按无文字处理\n" % proc.returncode)
                return []
            data = json.loads(proc.stdout.decode("utf-8", errors="replace") or "[]")
        except Exception as exc:                      # 命令缺失、超时、输出非法 JSON
            sys.stderr.write("[ocr] 调用失败：%s\n" % type(exc).__name__)
            return []
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if isinstance(data, dict):
            data = data.get("blocks", [])
        return [_normalize_raw_block(item) for item in data]


def _normalize_raw_block(item: dict) -> dict:
    """把 OCR 原始输出规整为 Recognizer 约定的块字典（容错字段别名）。"""
    bbox = item.get("bbox") or item.get("box")
    if isinstance(bbox, dict):
        bbox = (bbox.get("x", 0), bbox.get("y", 0), bbox.get("w", 0), bbox.get("h", 0))
    elif isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        bbox = tuple(int(v) for v in bbox)
    else:
        bbox = (0, 0, 0, 0)
    text = item.get("text") or item.get("content") or ""
    lines = item.get("lines") or ([text] if text else [])
    conf = item.get("confidence", item.get("conf", 0.0))
    try:
        conf = float(conf)
    except (TypeError, ValueError):
        conf = 0.0
    return {
        "bbox": bbox,
        "text": text,
        "lines": list(lines),
        "lang": item.get("lang", "unknown"),
        "confidence": conf,
        "block_type": item.get("block_type", "paragraph"),
    }


class RecognitionModule:
    def __init__(self, config, recognizer: Optional[Recognizer] = None):
        self.t = config.thresholds
        self.recognizer = recognizer or DefaultRecognizer()
        self.metrics = StageMetrics(stage="recognition")
        self.events: List[str] = []

    def recognize(self, src: PreprocessedImage) -> List[TextBlock]:
        start = time.time()
        raw = self.recognizer.recognize(src.image) or []
        blocks = self._structure(raw)
        self.metrics.elapsed_ms += (time.time() - start) * 1000
        if blocks:
            self.metrics.ok += len([b for b in blocks if not b.is_segment])
            if any(b.segments > 1 for b in blocks if not b.is_segment):
                self.events.append("text_split")
        else:
            self.metrics.failed += 1
            self.metrics.reason_buckets["no_text"] = self.metrics.reason_buckets.get("no_text", 0) + 1
        return blocks

    # ── 版面分析：块 ID、阅读序、长块切分 ──────────────────────────────────
    def _structure(self, raw: List[dict]) -> List[TextBlock]:
        blocks: List[TextBlock] = []
        # 1) 阅读序：非水印块按坐标排序（多栏按栏、横向按行）
        indexed = []
        for item in raw:
            bbox = tuple(item.get("bbox", (0, 0, 0, 0)))
            btype = item.get("block_type", BlockType.PARAGRAPH.value)
            indexed.append((bbox, btype, item))
        ordered = self._reading_order(indexed)

        order_counter = 0
        for i, (bbox, btype, item) in enumerate(ordered, start=1):
            block_id = new_block_id(i)
            text = (item.get("text") or "").rstrip("\n")
            lines = item.get("lines") or ([text] if text else [])
            if text and not lines:
                lines = text.split("\n")
            non_reading = btype in NON_READING_TYPES
            block = TextBlock(
                block_id=block_id,
                parent_id=None,
                block_type=btype,
                bbox=bbox,
                text=text,
                lines=list(lines),
                lang=item.get("lang", "unknown"),
                confidence=float(item.get("confidence", 0.0)),
                reading_order=0 if non_reading else order_counter,
                sensitive=False,          # 由隐私模块回填
                segments=1,
            )
            if not non_reading:
                order_counter += 1
            blocks.append(block)

        # 2) 长块切分：超过单块上限按母块切分，子块 ID = 母块 ID + 段序号
        blocks = self._split_long_blocks(blocks)
        return blocks

    def _reading_order(self, indexed: List[Tuple[Tuple[int, int, int, int], str, dict]]):
        """阅读序不是简单坐标排序：多栏按栏、横向按行；水印不参与排名。

        启发式：按栏（先按 x 聚类），栏内按 y，行内按 x。无坐标信息时保持输入顺序。
        """
        with_coords = [it for it in indexed if it[0] and (it[0][2] or it[0][3])]
        if len(with_coords) < len(indexed) or not with_coords:
            return indexed
        # 按 x 聚类成栏：x 起点接近（容差为平均宽度的 1/4）的归为一栏
        avg_w = max(1, sum(b[2] for b, _, _ in with_coords) // len(with_coords))
        tol = max(8, avg_w // 4)
        cols: List[List] = []
        for it in sorted(with_coords, key=lambda t: (t[0][0], t[0][1])):
            if cols and abs(it[0][0] - cols[-1][0][0][0]) <= tol:
                cols[-1].append(it)
            else:
                cols.append([it])
        ordered = []
        for col in cols:
            col.sort(key=lambda t: (t[0][1], t[0][0]))
            ordered.extend(col)
        return ordered

    def _split_long_blocks(self, blocks: List[TextBlock]) -> List[TextBlock]:
        """长文本按母块切分（子块 ID = 母块 ID + 段序号 #2、#3...）。"""
        out: List[TextBlock] = []
        for b in blocks:
            text = b.text
            if len(text) <= self.t.max_block_chars:
                out.append(b)
                continue
            # 按行优先切分，行仍超长再按字符切
            chunks: List[str] = []
            buf: List[str] = []
            cur = 0
            for line in (b.lines or [text]):
                while len(line) > self.t.max_block_chars:
                    if buf:
                        chunks.append("\n".join(buf)); buf = []; cur = 0
                    part = line[: self.t.max_block_chars]
                    chunks.append(part)
                    line = line[self.t.max_block_chars:]
                add = len(line) + (1 if buf else 0)
                if cur + add > self.t.max_block_chars and buf:
                    chunks.append("\n".join(buf)); buf = []; cur = 0
                    add = len(line)
                buf.append(line); cur += add
            if buf:
                chunks.append("\n".join(buf))
            if len(chunks) <= 1:
                out.append(b)
                continue
            b.segments = len(chunks)
            out.append(b)  # 母块本身保留（原文/位置/阅读序），译文由子块拼装
            for idx, chunk in enumerate(chunks, start=1):
                seg = TextBlock(
                    block_id="%s#%d" % (b.block_id, idx),
                    parent_id=b.block_id,
                    block_type=b.block_type,
                    bbox=b.bbox,
                    text=chunk,
                    lines=chunk.split("\n"),
                    lang=b.lang,
                    confidence=b.confidence,
                    reading_order=b.reading_order,
                    sensitive=False,
                    segments=1,
                )
                out.append(seg)
        return out

def resplit_text(parent: TextBlock, new_text: str, max_chars: int) -> List[TextBlock]:
    """手动改字后重新切分：返回 [母块] 或 [母块, 子块#1, 子块#2 ...]（沿用原母块 ID + 段序号）。

    切分规则与 RecognitionModule._split_long_blocks 一致：按行优先，行仍超长再按字符切。
    母块对象本身被就地更新（text/lines/segments），保证块 ID 不变。
    """
    parent.text = new_text
    parent.lines = new_text.split("\n") if new_text else []
    parent.segments = 1
    if len(new_text) <= max_chars:
        return [parent]
    chunks: List[str] = []
    buf: List[str] = []
    cur = 0
    for line in parent.lines:
        while len(line) > max_chars:
            if buf:
                chunks.append("\n".join(buf)); buf = []; cur = 0
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        add = len(line) + (1 if buf else 0)
        if cur + add > max_chars and buf:
            chunks.append("\n".join(buf)); buf = []; cur = 0
            add = len(line)
        buf.append(line); cur += add
    if buf:
        chunks.append("\n".join(buf))
    if len(chunks) <= 1:
        return [parent]
    parent.segments = len(chunks)
    out: List[TextBlock] = [parent]
    for idx, chunk in enumerate(chunks, start=1):
        out.append(TextBlock(
            block_id="%s#%d" % (parent.block_id, idx),
            parent_id=parent.block_id,
            block_type=parent.block_type,
            bbox=parent.bbox,
            text=chunk,
            lines=chunk.split("\n"),
            lang=parent.lang,
            confidence=parent.confidence,
            reading_order=parent.reading_order,
            sensitive=False,
            segments=1,
        ))
    return out
