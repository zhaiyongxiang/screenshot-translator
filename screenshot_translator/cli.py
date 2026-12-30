"""命令行入口：对单张截图执行「提交 → 校验 → 识别 → 质量门 → 编排 → 展示」并输出结果。

用法示例：
    python -m screenshot_translator shot.png --target en
    python -m screenshot_translator shot.png --target zh --ocr-json ocr.json --view overlay
    python -m screenshot_translator shot.png --target zh --ocr-cmd "python my_ocr.py {image}"
    python -m screenshot_translator shot.png --target zh --mode plain_translation --out result.txt
    python -m screenshot_translator shot.png --target zh --confirm continue   # 需确认时自动选择继续
    python -m screenshot_translator shot.png --target zh --json                # 输出完整 JSON
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .config import AppConfig
from .pipeline import (STATUS_CANCELLED, STATUS_NO_TEXT, STATUS_PENDING_CONFIRM, STATUS_REJECTED,
                       STATUS_RETAKE, STATUS_QUALITY_INVALID, PipelineResult, TranslationEngine)
from .recognition import CommandRecognizer, DefaultRecognizer, JsonRecognizer
from .session_cache import SessionCache


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="screenshot_translator",
        description="截图翻译工具（v2.0 设计实现）：识别截图中的文字并翻译为指定目标语种。")
    p.add_argument("image", nargs="?", default=None,
                   help="截图文件路径（PNG / JPG / WebP / BMP）；用 --shot 时可省略")
    p.add_argument("--shot", action="store_true",
                   help="截图按键：先弹全屏框选，把选中区域当作截图提交（仅 Windows 桌面）")
    p.add_argument("--target", "-t", default=None, help="目标语种代码，默认按界面语种取配置默认值")
    p.add_argument("--ui-lang", default="zh", help="界面语种，决定默认目标语种（默认 zh → en）")
    p.add_argument("--ocr-json", default=None, help="离线 OCR 结果 JSON（无外部 OCR 时使用）")
    p.add_argument("--ocr-cmd", default=None,
                   help="外部 OCR 命令模板，含 {image} 占位符，stdout 输出 JSON 块数组")
    p.add_argument("--view", choices=("compare", "overlay"), default="compare", help="展示视图")
    p.add_argument("--mode", choices=("bilingual_doc", "plain_translation"), default="bilingual_doc",
                   help="导出模式：对照文档（带占位标签）/ 纯译文（不带标签）")
    p.add_argument("--confirm", choices=("continue", "retake", "cancel"), default=None,
                   help="质量门判“需确认”时的选择；不传则停在待确认并返回退出码 2")
    p.add_argument("--retake", action="store_true",
                   help="配合 --confirm retake：立即重新提交同一张图（演示重截流程）")
    p.add_argument("--local-only", action="store_true", help="本地处理模式：不对外发送，仅保留原文")
    p.add_argument("--no-privacy-ack", action="store_true", help="不确认隐私风险提示（应被拒绝进入链路）")
    p.add_argument("--allow-first-frame", action="store_true", help="动图显式声明取静态首帧")
    p.add_argument("--out", "-o", default=None, help="把导出文本写入文件")
    p.add_argument("--json", action="store_true", help="输出完整结构化结果（JSON）")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="覆盖阈值配置，如 --set quality_t1=0.9 --set max_block_chars=500")
    p.add_argument("--no-color", action="store_true", help="不输出 ANSI 颜色")
    return p


def _config_from_args(args) -> AppConfig:
    overrides = {}
    for pair in args.set:
        if "=" not in pair:
            raise SystemExit("--set 参数格式应为 KEY=VALUE：%s" % pair)
        key, value = pair.split("=", 1)
        cur = getattr(AppConfig().thresholds, key, None)
        if cur is None:
            raise SystemExit("未知配置项：%s" % key)
        if isinstance(cur, float):
            value = float(value)
        elif isinstance(cur, int):
            value = int(value)
        overrides[key] = value
    return AppConfig.from_dict(overrides)


def _engine_from_args(args) -> TranslationEngine:
    config = _config_from_args(args)
    if args.ocr_json:
        recognizer = JsonRecognizer(args.ocr_json)
    elif args.ocr_cmd:
        recognizer = CommandRecognizer(args.ocr_cmd)
    else:
        recognizer = DefaultRecognizer()        # 无 OCR：识别结果为空，走"无文字"路径
    return TranslationEngine(config=config, recognizer=recognizer,
                             cache=SessionCache(config.thresholds))


def _print_report(result: PipelineResult, args, color: bool) -> None:
    bold = "\033[1m" if color else ""
    dim = "\033[2m" if color else ""
    reset = "\033[0m" if color else ""
    print("%s【任务 %s】状态：%s%s" % (bold, result.task_seq, result.status, reset))
    if result.verdict:
        v = "均值 %.2f / 判定 %s" % (result.verdict["avg_confidence"], result.verdict["decision"])
        print("  质量门：%s%s%s" % (dim, v, reset))
    if result.message:
        print("  提示：%s" % result.message)
    for note in result.notes:
        print("  说明：%s" % note)
    if result.events:
        print("  事件：%s" % ", ".join(result.events))
    if result.status == STATUS_PENDING_CONFIRM and result.confirm_timeout_seconds:
        print("  待确认：%d 秒内无操作按取消处理（--confirm continue/retake/cancel）"
              % result.confirm_timeout_seconds)
    if result.model:
        items = result.model["items"]
        print("  视图：%s ｜ 整图级：%s ｜ 命中缓存：%s"
              % (result.model["view"], result.image_level, "是" if result.cached else "否"))
        print("  %-4s %-7s %-9s %-14s %s" % ("序", "块ID", "状态", "占位", "原文 → 译文"))
        for it in items:
            status = it["status"]
            tag = {"success": "成功", "skipped": "跳过", "failed": "失败", "partial": "部分"}.get(status, status)
            flag = ""
            if it["retryable"]:
                flag += " 可重试"
            if it["sensitive"]:
                flag += " 敏感"
            print("  %-4s %-7s %-9s %-14s %s → %s%s"
                  % (it["reading_order"] + 1, it["block_id"], tag, it["placeholder"] or "-",
                     it["original"].replace("\n", " ") [:40],
                     (it["translated"] or "").replace("\n", " ")[:40], flag))


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    color = (not args.no_color) and sys.stdout.isatty()

    if args.shot:
        # 截图按键：先框选截图，产出 PNG 字节后走与文件提交完全相同的链路
        from . import screencapture
        if not screencapture.supported():
            print(screencapture.UNAVAILABLE_MESSAGE)
            return 1
        try:
            cap = screencapture.capture_interactive()
        except screencapture.CaptureCancelled:
            print("已取消截图，未提交任何内容")
            return 1
        except screencapture.CaptureUnavailable as exc:
            print(str(exc))
            return 1
        data, source_name = cap.data, "screenshot.png"
        # 用 stderr，避免污染 --json 的结构化输出
        print("已截取 %dx%d 区域，开始识别与翻译…" % (cap.width, cap.height), file=sys.stderr)
    else:
        if not args.image:
            build_parser().error("缺少 IMAGE 参数（或用 --shot 现场截图）")
        with open(args.image, "rb") as f:
            data = f.read()
        source_name = args.image

    engine = _engine_from_args(args)
    kwargs = dict(ui_lang=args.ui_lang, target_lang=args.target,
                  allow_first_frame=args.allow_first_frame, local_only=args.local_only,
                  privacy_ack=not args.no_privacy_ack)
    result = engine.submit(data, filename=source_name, **kwargs)

    if result.status == STATUS_PENDING_CONFIRM and args.confirm:
        result = engine.confirm(result.task_seq, args.confirm)
        if args.retake and result.status == STATUS_RETAKE:
            result = engine.submit(data, filename=source_name, **kwargs)

    if result.status == "done":
        if args.view != "compare":
            engine.set_view(result.task_seq, args.view)
            if result.model:
                result.model["view"] = args.view
        text = engine.export_text(result.task_seq, mode=args.mode)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(text + "\n")
    if args.json:
        payload = result.to_dict()
        payload["export"] = engine.export_text(result.task_seq, mode=args.mode) if result.status == "done" else None
        payload["health"] = engine.health()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_report(result, args, color)
        if result.status == "done" and not args.out and not args.json:
            print()
            print("—— 导出（%s）——" % args.mode)
            print(engine.export_text(result.task_seq, mode=args.mode))

    if result.status in (STATUS_REJECTED, STATUS_QUALITY_INVALID, STATUS_NO_TEXT, STATUS_CANCELLED,
                         "superseded", "privacy_pending"):
        return 1
    if result.status == STATUS_PENDING_CONFIRM:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())