"""接入层：输入校验清单（P1-1）与任务序号/取消/幂等（P1-4）。"""
from __future__ import annotations

import io
import unittest

from PIL import Image

from screenshot_translator.access import AccessLayer, InputValidator
from screenshot_translator.config import AppConfig, InputPolicy
from tests.helpers import png_bytes


class InputValidationTest(unittest.TestCase):
    def setUp(self):
        self.cfg = AppConfig()
        self.v = InputValidator(self.cfg.input_policy, self.cfg)

    def test_empty_rejected(self):
        r = self.v.validate(b"")
        self.assertFalse(r.ok)
        self.assertEqual(r.error_code, "input_rejected")

    def test_oversize_bytes_rejected(self):
        r = self.v.validate(b"\x89PNG" + b"0" * (10 * 1024 * 1024 + 1))
        self.assertFalse(r.ok)
        self.assertIn("10MB", r.message)

    def test_svg_rejected_by_content_not_extension(self):
        svg = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>'
        r = self.v.validate(svg, filename="shot.png")       # 扩展名骗人，按内容嗅探
        self.assertFalse(r.ok)
        self.assertIn("SVG", r.message)

    def test_non_image_bytes_rejected(self):
        r = self.v.validate(b"this is not an image at all", filename="x.png")
        self.assertFalse(r.ok)

    def test_png_ok(self):
        r = self.v.validate(png_bytes())
        self.assertTrue(r.ok)
        self.assertEqual(r.fmt, "PNG")
        self.assertEqual((r.width, r.height), (120, 120))

    def test_jpeg_webp_bmp_ok(self):
        for fmt in ("JPEG", "WEBP", "BMP"):
            with self.subTest(fmt=fmt):
                r = self.v.validate(png_bytes(fmt=fmt))
                self.assertTrue(r.ok, r.message)

    def test_unsupported_format_rejected(self):
        # 构造一个白名单外的合法图片（ICO）
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), (1, 2, 3)).save(buf, format="ICO")
        r = self.v.validate(buf.getvalue())
        self.assertFalse(r.ok)
        self.assertIn("PNG", r.message)

    def test_animated_gif_requires_declared_first_frame(self):
        frames = [Image.new("RGB", (40, 40), c) for c in ((255, 0, 0), (0, 255, 0))]
        buf = io.BytesIO()
        frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
        data = buf.getvalue()
        r = self.v.validate(data)
        self.assertFalse(r.ok)
        self.assertIn("动图", r.message)
        r2 = self.v.validate(data, allow_first_frame=True)
        self.assertTrue(r2.ok, r2.message)
        self.assertIn("animated_first_frame_only", r2.events)

    def test_pixel_bomb_rejected(self):
        # 超过硬上限 4 倍：> 4000*4000*4 像素且体积很小（合成 1bit 图）
        big = Image.new("L", (9000, 9000), 0)
        buf = io.BytesIO()
        big.save(buf, format="PNG", optimize=True)
        r = self.v.validate(buf.getvalue())
        self.assertFalse(r.ok)
        self.assertIn("像素", r.message)

    def test_overside_scaled_down(self):
        # 4500x10 = 45000 像素，超过 max_side 4000 但未超像素上限 → 等比缩到 4000 宽
        img = Image.new("RGB", (4500, 10), (255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        r = self.v.validate(buf.getvalue())
        self.assertTrue(r.ok, r.message)
        self.assertTrue(r.scaled)
        self.assertLessEqual(max(r.width, r.height), 4000)
        self.assertIn("image_downscaled", r.events)

    def test_filename_never_used_for_paths(self):
        # 校验层只回传 message/字段，不接触文件名；恶意文件名不应影响结果
        r = self.v.validate(png_bytes(), filename="../../etc/passwd")
        self.assertTrue(r.ok)


class AccessLayerTest(unittest.TestCase):
    def setUp(self):
        cfg = AppConfig()
        self.access = AccessLayer(InputValidator(InputPolicy(), cfg), cfg)

    def test_task_seq_monotonic_and_only_latest_accepted(self):
        t1 = self.access.submit_task("zh")
        t2 = self.access.submit_task("zh", "ja")
        self.assertEqual((t1.task_seq, t2.task_seq), (1, 2))
        self.assertEqual(t1.target_lang, "en")            # 中文界面默认目标英文
        self.assertEqual(t2.target_lang, "ja")
        self.assertFalse(self.access.accept_result(t1.task_seq))   # 旧序号丢弃
        self.assertTrue(self.access.accept_result(t2.task_seq))
        self.assertIn("task_superseded", self.access.events)
        self.assertTrue(self.access.is_current(2))
        self.assertFalse(self.access.is_current(1))

    def test_cancel(self):
        t = self.access.submit_task()
        self.access.cancel(t.task_seq)
        self.assertTrue(self.access.is_cancelled(t.task_seq))
        self.assertFalse(self.access.accept_result(t.task_seq))
        self.assertFalse(self.access.is_current(t.task_seq))
        self.assertIn("task_cancelled", self.access.events)

    def test_retry_idempotency(self):
        t = self.access.submit_task()
        self.assertTrue(self.access.try_begin_retry(t.task_seq, "b-001"))
        self.assertFalse(self.access.try_begin_retry(t.task_seq, "b-001"))  # 进行中同键拒绝
        self.assertTrue(self.access.try_begin_retry(t.task_seq, "b-002"))
        self.access.end_retry(t.task_seq, "b-001")
        self.assertTrue(self.access.try_begin_retry(t.task_seq, "b-001"))

    def test_validate_input_metrics_and_event(self):
        r = self.access.validate_input(b"")
        self.assertFalse(r.ok)
        m = self.access.metrics["access"]
        self.assertEqual(m.failed, 1)
        self.assertEqual(m.reason_buckets.get("input_rejected"), 1)
        self.assertIn("input_rejected", self.access.events)
        r2 = self.access.validate_input(png_bytes())
        self.assertTrue(r2.ok)
        self.assertEqual(self.access.metrics["access"].ok, 1)


if __name__ == "__main__":
    unittest.main()