"""本地 Web 演示服务（仅标准库 http.server，零额外依赖）。

启动：
    python -m screenshot_translator.webui --port 8765
然后浏览器打开 http://127.0.0.1:8765

演示界面提供设计书要求的入口：粘贴 / 拖入 / 选择文件 / 截图按键提交、目标语种选择、
本地处理开关、隐私提示确认、分阶段状态、对照 / 覆盖视图切换、双向定位、单块重试、
重试全部、手动改字、复制、导出（对照文档 / 纯译文）、取消。接口全部直接调用
TranslationEngine，不在界面层重写任何业务规则。

截图按键（/api/capture）：本机服务弹全屏框选窗（screencapture 模块），截到的区域与
粘贴 / 拖入 / 选择文件完全同路，交给 TranslationEngine.submit()。

注意：这是本机演示服务，默认只监听 127.0.0.1；OCR 结果来自 --ocr-json / --ocr-cmd，
不传则识别为空（界面会提示"无文字"）。翻译默认用离线 EchoProvider。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from . import screencapture
from .config import AppConfig
from .pipeline import TranslationEngine
from .recognition import CommandRecognizer, DefaultRecognizer, JsonRecognizer

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_HTML = os.path.join(HERE, "webui_static.html")


class _EngineHolder:
    """一个演示会话持有一个引擎（单用户本地会话，不跨用户共享）。"""

    def __init__(self, engine: TranslationEngine):
        self.engine = engine
        self.lock = threading.Lock()


def _make_handler(holder: _EngineHolder):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ScreenshotTranslatorDemo/2.0"

        def log_message(self, fmt, *args):          # 静音默认访问日志，避免刷屏
            return

        # ── 基础响应 ──────────────────────────────────────────────────────
        def _send(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict, code: int = 200) -> None:
            self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except Exception:
                return {}

        # ── 路由 ──────────────────────────────────────────────────────────
        def do_GET(self):
            if self.path in ("/", "/index.html"):
                with open(STATIC_HTML, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
                return
            self._send(404, b"not found", "text/plain; charset=utf-8")

        def do_POST(self):
            route = self.path.split("?", 1)[0]
            try:
                body = self._body()
                if route == "/api/capture":
                    # 框选期间可能在等用户操作（最长 120 秒），不占引擎锁，避免卡住其它动作；
                    # 截到图后再持锁提交，保证与会话状态串行。
                    payload = self._capture(holder, body)
                else:
                    with holder.lock:
                        payload = self._dispatch(route, body)
                self._json(payload)
            except Exception as exc:                 # 演示服务：异常转为可读消息，不中断会话
                self._json({"status": "error", "message": "服务端异常：%s: %s"
                            % (type(exc).__name__, exc)}, code=200)

        def _dispatch(self, route: str, body: dict) -> dict:
            eng = holder.engine
            if route == "/api/init":
                return {"targets": eng.languages.targets(),
                        "default_target": eng.languages.default_target("zh"),
                        "privacy_prompt": __import__("screenshot_translator.privacy", fromlist=["PrivacyBoundary"])
                        .PrivacyBoundary.access_prompt(),
                        "capture_supported": screencapture.supported()}
            if route == "/api/capture":
                # 由本机服务弹出全屏框选窗；该路由在 do_POST 里已单独处理，这里不可达
                return {"status": "error", "message": "capture 路由应走 do_POST"}
            if route == "/api/submit":
                try:
                    data = base64.b64decode(body.get("image_base64") or "", validate=False)
                except Exception:
                    data = b""
                res = eng.submit(data, filename=body.get("filename"),
                                 ui_lang=body.get("ui_lang", "zh"),
                                 target_lang=body.get("target_lang"),
                                 allow_first_frame=bool(body.get("allow_first_frame", False)),
                                 local_only=bool(body.get("local_only", False)),
                                 privacy_ack=bool(body.get("privacy_ack", True)))
                out = res.to_dict()
                out["snapshot"] = eng.snapshot()
                return out
            if route == "/api/confirm":
                res = eng.confirm(int(body.get("task_seq") or (eng._state.seq if eng._state else 0)),
                                  body.get("action", "continue"))
                out = res.to_dict()
                out["snapshot"] = eng.snapshot()
                return out
            if route == "/api/cancel":
                seq = int(body.get("task_seq") or (eng._state.seq if eng._state else 0))
                res = eng.cancel(seq)
                out = res.to_dict()
                out["snapshot"] = eng.snapshot()
                return out
            if route == "/api/retry":
                seq = int(body.get("task_seq") or (eng._state.seq if eng._state else 0))
                return self._with_snapshot(eng, eng.retry_block(seq, body.get("block_id", "")))
            if route == "/api/retry_all":
                seq = int(body.get("task_seq") or (eng._state.seq if eng._state else 0))
                return self._with_snapshot(eng, eng.retry_all(seq))
            if route == "/api/edit":
                seq = int(body.get("task_seq") or (eng._state.seq if eng._state else 0))
                return self._with_snapshot(eng, eng.edit_original(seq, body.get("block_id", ""),
                                                                  body.get("new_text", "")))
            if route == "/api/view":
                return eng.set_view(int(body.get("task_seq") or (eng._state.seq if eng._state else 0)),
                                    body.get("view", "compare"))
            if route == "/api/locate":
                return eng.locate(int(body.get("task_seq") or (eng._state.seq if eng._state else 0)),
                                  body.get("block_id"))
            if route == "/api/expand":
                return eng.toggle_expand(int(body.get("task_seq") or (eng._state.seq if eng._state else 0)),
                                         body.get("block_id", ""))
            if route == "/api/export":
                seq = int(body.get("task_seq") or (eng._state.seq if eng._state else 0))
                return {"text": eng.export_text(seq, mode=body.get("mode", "bilingual_doc"))}
            if route == "/api/snapshot":
                return eng.snapshot()
            if route == "/api/health":
                return eng.health()
            return {"status": "error", "message": "未知接口：%s" % route}

        @staticmethod
        def _with_snapshot(eng: TranslationEngine, res) -> dict:
            out = res.to_dict()
            out["snapshot"] = eng.snapshot()
            return out

        @staticmethod
        def _capture(holder: _EngineHolder, body: dict) -> dict:
            """截图按键的服务端部分：弹原生框选窗 → 把截到的区域当一张新截图提交。

            截到的图与粘贴 / 拖入 / 选择文件完全同路：过同一套输入校验、敏感扫描、
            质量门与编排；本处不做任何内容判定。
            框选等待用户操作时不吃引擎锁（其它动作不受影响），截到图后再持锁提交。
            """
            if not screencapture.supported():
                return {"status": "capture_unavailable",
                        "message": screencapture.UNAVAILABLE_MESSAGE}
            try:
                cap = screencapture.capture_interactive(timeout=float(body.get("timeout") or 120.0))
            except screencapture.CaptureCancelled:
                return {"status": "capture_cancelled", "message": "已取消截图，未提交任何内容"}
            except screencapture.CaptureUnavailable as exc:
                return {"status": "capture_unavailable", "message": str(exc)}
            with holder.lock:
                eng = holder.engine
                res = eng.submit(cap.data, filename="screenshot.png",
                                 ui_lang=body.get("ui_lang", "zh"),
                                 target_lang=body.get("target_lang"),
                                 local_only=bool(body.get("local_only", False)),
                                 privacy_ack=bool(body.get("privacy_ack", True)))
                out = res.to_dict()
                out["snapshot"] = eng.snapshot()
            out["capture"] = {"width": cap.width, "height": cap.height,
                              "region": list(cap.region),
                              "image_base64": base64.b64encode(cap.data).decode("ascii")}
            return out

    return Handler


def serve(port: int = 8765, host: str = "127.0.0.1", ocr_json: Optional[str] = None,
          ocr_cmd: Optional[str] = None) -> None:
    config = AppConfig()
    if ocr_json:
        recognizer = JsonRecognizer(ocr_json)
    elif ocr_cmd:
        recognizer = CommandRecognizer(ocr_cmd)
    else:
        recognizer = DefaultRecognizer()
    engine = TranslationEngine(config=config, recognizer=recognizer)
    holder = _EngineHolder(engine)
    httpd = ThreadingHTTPServer((host, port), _make_handler(holder))
    print("截图翻译工具本地演示已启动：http://%s:%d" % (host, port))
    print("  OCR：%s ｜ 翻译：离线 Echo（演示）" % (ocr_json or ocr_cmd or "未配置（识别为空）"))
    print("  按 Ctrl+C 退出")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        httpd.server_close()


def main() -> None:
    p = argparse.ArgumentParser(description="截图翻译工具本地 Web 演示服务")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--ocr-json", default=None)
    p.add_argument("--ocr-cmd", default=None)
    args = p.parse_args()
    serve(args.port, args.host, args.ocr_json, args.ocr_cmd)


if __name__ == "__main__":
    main()