"""截图按键（框选截图）相关测试：选区归一化、裁剪映射、Web 接口分流。

原生框选窗口需要真实桌面交互，测试里用「桩 capture」替代窗口交互，只验证：
- 选区归一化（方向、边界裁剪、误触判定）；
- 冻结图裁剪映射（DPI 缩放不一致时的比例映射）；
- /api/capture 路由：取消 / 不可用 / 成功提交三条路径与事件、序号、任务状态；
- 截图提交与文件提交走同一条链路（同一套校验、敏感扫描、质量门、编排）。
"""
from __future__ import annotations

import base64
import json
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

from PIL import Image

from screenshot_translator import screencapture
from screenshot_translator.config import AppConfig
from screenshot_translator.pipeline import STATUS_DONE, TranslationEngine
from tests.helpers import RecordingProvider, StubRecognizer, png_bytes, raw_block


class _CaptureStub:
    """按设定行为返回 CaptureResult / 抛异常，模拟用户完成框选、取消或环境不可用。"""

    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = 0

    def __call__(self, timeout=120.0):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.result


class RegionNormalizeTest(unittest.TestCase):
    def test_forward_drag(self):
        self.assertEqual(screencapture.normalize_rect(10, 20, 110, 120), (10, 20, 100, 100))

    def test_reverse_drag(self):
        self.assertEqual(screencapture.normalize_rect(110, 120, 10, 20), (10, 20, 100, 100))

    def test_click_without_drag_is_cancelled(self):
        self.assertIsNone(screencapture.normalize_rect(10, 20, 12, 22))
        self.assertIsNone(screencapture.normalize_rect(10, 20, 10, 20))

    def test_clipped_to_virtual_screen(self):
        bounds = (0, 0, 80, 80)
        self.assertEqual(screencapture.normalize_rect(-50, -50, 100, 100, bounds=bounds),
                         (0, 0, 80, 80))
        # 全部落在屏幕外 -> None
        self.assertIsNone(screencapture.normalize_rect(500, 500, 600, 600, bounds=bounds))

    def test_partially_offscreen(self):
        bounds = (100, 100, 200, 200)
        self.assertEqual(screencapture.normalize_rect(150, 150, 400, 400, bounds=bounds),
                         (150, 150, 150, 150))


class CropMappingTest(unittest.TestCase):
    def test_same_scale_identity(self):
        frozen = Image.new("RGB", (1000, 500), (10, 20, 30))
        crop = screencapture.crop_region(frozen, 0, 0, 1000, 500, (100, 50, 200, 150))
        self.assertEqual(crop.size, (200, 150))
        self.assertEqual(crop.getpixel((0, 0)), (10, 20, 30))

    def test_scaled_frozen_ratio(self):
        # 冻结图是虚拟屏的 2 倍（DPI 缩放不一致场景）：选区坐标按比例映射
        frozen = Image.new("RGB", (2000, 1000), (1, 2, 3))
        crop = screencapture.crop_region(frozen, 0, 0, 1000, 500, (100, 50, 200, 150))
        self.assertEqual(crop.size, (400, 300))

    def test_negative_origin_virtual_screen(self):
        # 多显示器时虚拟屏原点可以是负坐标（主屏上方还有副屏）
        frozen = Image.new("RGB", (640, 320), (9, 9, 9))
        crop = screencapture.crop_region(frozen, 0, -100, 640, 320, (50, -60, 100, 40))
        self.assertEqual(crop.size, (100, 40))

    def test_encode_png(self):
        data = screencapture.encode_png(Image.new("RGB", (8, 6), (255, 255, 255)))
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual(Image.open(__import__("io").BytesIO(data)).size, (8, 6))


class CaptureDispatchTest(unittest.TestCase):
    def _make_server(self):
        from screenshot_translator import webui

        cfg = AppConfig()
        engine = TranslationEngine(config=cfg, recognizer=StubRecognizer([
            raw_block("Rendered text", lang="en", confidence=0.97),
            raw_block("Email a@b.com", lang="en", confidence=0.96),
        ]), provider=RecordingProvider())
        holder = webui._EngineHolder(engine)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), webui._make_handler(holder))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # addCleanup 后注册先执行：先 shutdown 再 server_close，否则会报非套接字错误
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd, engine

    def _post(self, httpd, path, body):
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (httpd.server_address[1], path),
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _patch(self, fake):
        orig = screencapture.capture_interactive
        screencapture.capture_interactive = fake
        self.addCleanup(lambda: setattr(screencapture, "capture_interactive", orig))

    def test_init_reports_capture_supported(self):
        httpd, _ = self._make_server()
        res = self._post(httpd, "/api/init", {})
        self.assertEqual(res["capture_supported"], screencapture.supported())

    def test_capture_success_submits_and_returns_preview(self):
        httpd, engine = self._make_server()
        img = screencapture.CaptureResult(data=png_bytes(), width=120, height=120,
                                         region=(10, 20, 120, 120))
        self._patch(_CaptureStub(result=img))
        res = self._post(httpd, "/api/capture", {"target_lang": "zh", "privacy_ack": True})
        self.assertEqual(res["status"], STATUS_DONE)
        self.assertEqual(res["task_seq"], 1)
        self.assertEqual(res["capture"]["width"], 120)
        self.assertEqual(res["capture"]["region"], [10, 20, 120, 120])
        self.assertTrue(base64.b64decode(res["capture"]["image_base64"]).startswith(b"\x89PNG"))
        self.assertEqual(res["snapshot"]["task_seq"], 1)
        # 与文件提交同链路：敏感块被标敏感、不外发
        sens = [it for it in res["model"]["items"] if it["sensitive"]]
        self.assertEqual(len(sens), 1)
        self.assertEqual(sens[0]["placeholder"], "[敏感·未外发]")

    def test_capture_cancelled_does_not_touch_state(self):
        httpd, engine = self._make_server()
        self._patch(_CaptureStub(exc=screencapture.CaptureCancelled()))
        res = self._post(httpd, "/api/capture", {"target_lang": "zh"})
        self.assertEqual(res["status"], "capture_cancelled")
        self.assertEqual(engine.snapshot().get("task_seq"), 0)

    def test_capture_unavailable_reports_message(self):
        httpd, engine = self._make_server()
        self._patch(_CaptureStub(exc=screencapture.CaptureUnavailable("无桌面")))
        res = self._post(httpd, "/api/capture", {"target_lang": "zh"})
        self.assertEqual(res["status"], "capture_unavailable")
        self.assertEqual(res["message"], "无桌面")

    def test_capture_requires_privacy_ack(self):
        httpd, engine = self._make_server()
        cap = screencapture.CaptureResult(data=png_bytes(), width=120, height=120,
                                         region=(0, 0, 120, 120))
        self._patch(_CaptureStub(result=cap))
        res = self._post(httpd, "/api/capture", {"target_lang": "zh", "privacy_ack": False})
        self.assertEqual(res["status"], "privacy_pending")
        self.assertEqual(res["task_seq"], 0)          # 未确认不分配序号

    def test_capture_local_only_does_not_call_provider(self):
        httpd, engine = self._make_server()
        cap = screencapture.CaptureResult(data=png_bytes(), width=120, height=120,
                                         region=(0, 0, 120, 120))
        self._patch(_CaptureStub(result=cap))
        res = self._post(httpd, "/api/capture", {"target_lang": "zh", "local_only": True})
        self.assertEqual(res["status"], STATUS_DONE)
        self.assertEqual(engine.orchestrator.provider.calls, [])
        plain = [it for it in res["model"]["items"] if not it["sensitive"]]
        self.assertEqual(len(plain), 1)
        self.assertEqual(plain[0]["placeholder"], "[本地处理·未翻译]")
        # 敏感块即使勾了本地处理，占位仍优先显示敏感阻断
        sens = [it for it in res["model"]["items"] if it["sensitive"]]
        self.assertEqual(sens[0]["placeholder"], "[敏感·未外发]")


class CliShotGuardTest(unittest.TestCase):
    def test_shot_without_image_reaches_capture(self):
        """--shot 不需要位置参数：解析通过（不会因为缺 image 报错）。"""
        from screenshot_translator.cli import build_parser
        args = build_parser().parse_args(["--shot", "--target", "zh"])
        self.assertTrue(args.shot)
        self.assertIsNone(args.image)

    def test_missing_image_and_no_shot_errors(self):
        """不传 image 且不传 --shot：解析阶段不报错，在 main() 里按用法错误退出（退出码 2）。"""
        from screenshot_translator.cli import build_parser, main
        args = build_parser().parse_args([])
        self.assertIsNone(args.image)
        self.assertFalse(args.shot)
        with self.assertRaises(SystemExit) as cm:
            main([])
        self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()