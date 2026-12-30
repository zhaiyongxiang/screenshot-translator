"""原生截图采集（Windows）：先冻结整屏，再框选区域，产出 PNG 字节流。

与既有链路的关系：本模块只负责"产出截图字节流"，产出的 PNG 与粘贴 / 拖入 / 选择文件
完全等价，交给 TranslationEngine.submit() 走同一条「校验 → 识别 → 敏感扫描 → 质量门 →
编排 → 展示」链路，本模块不做任何内容判定或翻译。

实现要点（纯 ctypes + Pillow，零额外依赖，不依赖 tkinter）：
- 抓屏用 Pillow.ImageGrab；先整屏抓取"冻结画面"，再把画面画进置顶无边框全屏窗口供用户拖拽，
  覆盖窗口本身不参与抓取，不会把自己截进去；
- 选区按虚拟屏坐标（多显示器）归一化，支持跨显示器拖选；Esc / 右键 / 单击（未拖拽）取消；
- 进程声明 DPI 感知（Per-Monitor），保证鼠标坐标与抓取像素 1:1（否则高缩放屏下选区偏移）。
"""
from __future__ import annotations

import io
import os
import time
from dataclasses import dataclass
from typing import Optional, Tuple

from PIL import Image, ImageGrab


class CaptureUnavailable(RuntimeError):
    """当前平台 / 环境不支持原生框选截图。"""


class CaptureCancelled(Exception):
    """用户取消（Esc / 右键 / 单击未拖拽 / 超时）。"""


@dataclass
class CaptureResult:
    """一次框选截图的产出：PNG 字节 + 像素尺寸 + 区域（虚拟屏坐标，x/y/w/h）。"""

    data: bytes
    width: int
    height: int
    region: Tuple[int, int, int, int] = (0, 0, 0, 0)


UNAVAILABLE_MESSAGE = "当前环境不支持原生框选截图（仅 Windows 桌面提供）；请改用粘贴、拖入或选择文件"


def supported() -> bool:
    """仅 Windows 桌面会话提供原生框选截图。"""
    return os.name == "nt" and hasattr(ImageGrab, "grab")


_dpi_ready = False


def _ensure_dpi_aware() -> None:
    """声明 Per-Monitor DPI 感知：让 GetSystemMetrics / 鼠标消息坐标 = 物理像素。"""
    global _dpi_ready
    if _dpi_ready or os.name != "nt":
        return
    try:
        ctypes_windll = __import__("ctypes").windll
        ctypes_windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            __import__("ctypes").windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    _dpi_ready = True


def virtual_screen_bounds() -> Tuple[int, int, int, int]:
    """虚拟屏矩形 (left, top, width, height)，覆盖所有显示器（物理像素）。"""
    if os.name != "nt":
        return 0, 0, 0, 0
    _ensure_dpi_aware()                  # 先声明 DPI 感知，否则拿到的是缩放后的逻辑像素
    import ctypes

    u = ctypes.windll.user32
    u.GetSystemMetrics.restype = ctypes.c_int
    left = int(u.GetSystemMetrics(76))   # SM_XVIRTUALSCREEN
    top = int(u.GetSystemMetrics(77))    # SM_YVIRTUALSCREEN
    width = int(u.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    height = int(u.GetSystemMetrics(79)) # SM_CYVIRTUALSCREEN
    if width <= 0 or height <= 0:
        return 0, 0, int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))
    return left, top, width, height


def grab_virtual_screen() -> Image.Image:
    """抓取整个虚拟屏（冻结画面），返回 RGB 图。"""
    try:
        img = ImageGrab.grab(all_screens=True)
    except TypeError:                      # 老版本 Pillow 无 all_screens 参数
        img = ImageGrab.grab()
    return img.convert("RGB")


def normalize_rect(x0: int, y0: int, x1: int, y1: int,
                   bounds: Optional[Tuple[int, int, int, int]] = None,
                   min_size: int = 3) -> Optional[Tuple[int, int, int, int]]:
    """把拖拽起点 / 终点整理为 (x, y, w, h)；支持反向拖拽、裁剪到屏幕边界。

    选区小于 min_size（视为单击 / 误触）或完全在屏幕外时返回 None。
    """
    left, right = (x0, x1) if x0 <= x1 else (x1, x0)
    top, bottom = (y0, y1) if y0 <= y1 else (y1, y0)
    if bounds is not None:
        bx, by, bw, bh = bounds
        left = max(left, bx)
        top = max(top, by)
        right = min(right, bx + bw)
        bottom = min(bottom, by + bh)
    w = right - left
    h = bottom - top
    if w < min_size or h < min_size:
        return None
    return int(left), int(top), int(w), int(h)


# ── Win32 覆盖窗口（框选）────────────────────────────────────────────────────
_CLASS_NAME = "ScreenshotTranslatorRegionOverlay"
_WM_DESTROY = 0x0002
_WM_PAINT = 0x000F
_WM_ERASEBKGND = 0x0014
_WM_KEYDOWN = 0x0100
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONDOWN = 0x0204
_WM_QUIT = 0x0012
_VK_ESCAPE = 0x1B
_WS_POPUP = 0x80000000
_WS_VISIBLE = 0x10000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
_SW_SHOW = 5
_IDC_CROSS = 32515


def _select_rect(vx: int, vy: int, vw: int, vh: int, frozen: Image.Image,
                 timeout: float) -> Optional[Tuple[int, int, int, int]]:
    """显示冻结画面的全屏窗口，阻塞到用户完成拖选或取消；返回虚拟屏坐标 (x, y, w, h)。"""
    import ctypes
    from ctypes import wintypes as wt
    from PIL import ImageWin

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    lresult = ctypes.c_longlong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_long
    wndproc_t = ctypes.WINFUNCTYPE(lresult, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", wndproc_t),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
                    ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                    ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON)]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [("hdc", wt.HDC), ("fErase", wt.BOOL), ("rcPaint", wt.RECT),
                    ("fRestore", wt.BOOL), ("fIncUpdate", wt.BOOL),
                    ("rgbReserved", ctypes.c_byte * 32)]

    # 函数原型（64 位下必须声明 restype/argtypes，否则句柄被截成 32 位）
    k32.GetModuleHandleW.restype = wt.HMODULE
    k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    user32.DefWindowProcW.restype = lresult
    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.RegisterClassExW.restype = wt.ATOM
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.UnregisterClassW.restype = wt.BOOL
    user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
    user32.CreateWindowExW.restype = wt.HWND
    user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wt.HWND, wt.HMENU, wt.HINSTANCE, wt.HANDLE]
    user32.LoadCursorW.restype = wt.HANDLE
    user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.UpdateWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetFocus.argtypes = [wt.HWND]
    user32.DestroyWindow.argtypes = [wt.HWND]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.BeginPaint.restype = wt.HDC
    user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
    user32.InvalidateRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT), wt.BOOL]
    user32.PeekMessageW.restype = wt.BOOL
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.DispatchMessageW.restype = lresult
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user32.SetCapture.argtypes = [wt.HWND]
    user32.ReleaseCapture.restype = wt.BOOL
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    gdi32.CreatePen.restype = wt.HANDLE
    gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi32.SelectObject.restype = wt.HANDLE
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
    gdi32.DeleteObject.argtypes = [wt.HANDLE]
    gdi32.GetStockObject.restype = wt.HANDLE
    gdi32.GetStockObject.argtypes = [ctypes.c_int]
    gdi32.Rectangle.restype = wt.BOOL
    gdi32.Rectangle.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]

    img_w, img_h = frozen.size
    dib = ImageWin.Dib(frozen)
    state = {"dragging": False, "x0": 0, "y0": 0, "x1": 0, "y1": 0,
             "rect": None, "finished": False}

    def _clip_box(x0: int, y0: int, x1: int, y1: int):
        bx0, bx1 = (x0, x1) if x0 <= x1 else (x1, x0)
        by0, by1 = (y0, y1) if y0 <= y1 else (y1, y0)
        bx0 = max(0, min(bx0, img_w)); bx1 = max(0, min(bx1, img_w))
        by0 = max(0, min(by0, img_h)); by1 = max(0, min(by1, img_h))
        return bx0, by0, bx1, by1

    def _draw_border(hdc, x0: int, y0: int, x1: int, y1: int) -> None:
        # 白底 + 品牌蓝内框，亮暗背景都能看清
        for width, color in ((3, 0x00FFFFFF), (1, 0x009C4E1C)):
            pen = gdi32.CreatePen(0, width, color)
            old_pen = gdi32.SelectObject(hdc, pen)
            old_brush = gdi32.SelectObject(hdc, gdi32.GetStockObject(5))  # NULL_BRUSH
            gdi32.Rectangle(hdc, min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            gdi32.SelectObject(hdc, old_pen)
            gdi32.SelectObject(hdc, old_brush)
            gdi32.DeleteObject(pen)

    def _invalidate_box(x0: int, y0: int, x1: int, y1: int) -> None:
        bx0, by0, bx1, by1 = _clip_box(x0 - 6, y0 - 6, x1 + 6, y1 + 6)
        rc = wt.RECT(bx0, by0, bx1, by1)
        user32.InvalidateRect(hwnd, ctypes.byref(rc), False)

    def _coord(lparam: int):
        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
        return int(x), int(y)

    def _close(hwnd_):
        user32.DestroyWindow(hwnd_)

    def wndproc(hwnd, msg, wp, lp):
        try:
            if msg == _WM_ERASEBKGND:
                return 1
            if msg == _WM_PAINT:
                ps = PAINTSTRUCT()
                hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                rc = ps.rcPaint
                sx0 = max(0, rc.left); sy0 = max(0, rc.top)
                sx1 = min(img_w, rc.right); sy1 = min(img_h, rc.bottom)
                if sx1 > sx0 and sy1 > sy0:
                    dib.draw(hdc, (sx0, sy0, sx1, sy1), (sx0, sy0, sx1, sy1))
                if state["dragging"]:
                    _draw_border(hdc, state["x0"], state["y0"], state["x1"], state["y1"])
                user32.EndPaint(hwnd, ctypes.byref(ps))
                return 0
            if msg == _WM_LBUTTONDOWN:
                state["dragging"] = True
                state["x0"], state["y0"] = _coord(lp)
                state["x1"], state["y1"] = state["x0"], state["y0"]
                user32.SetCapture(hwnd)
                _invalidate_box(state["x0"], state["y0"], state["x1"], state["y1"])
                return 0
            if msg == _WM_MOUSEMOVE:
                if state["dragging"]:
                    nx, ny = _coord(lp)
                    _invalidate_box(state["x0"], state["y0"], state["x1"], state["y1"])
                    state["x1"], state["y1"] = nx, ny
                    _invalidate_box(state["x0"], state["y0"], nx, ny)
                return 0
            if msg == _WM_LBUTTONUP:
                if state["dragging"]:
                    state["dragging"] = False
                    user32.ReleaseCapture()
                    nx, ny = _coord(lp)
                    state["rect"] = normalize_rect(vx + state["x0"], vy + state["y0"],
                                                   vx + nx, vy + ny,
                                                   bounds=(vx, vy, vw, vh))
                    state["finished"] = True
                    _close(hwnd)
                return 0
            if msg == _WM_RBUTTONDOWN or (msg == _WM_KEYDOWN and wp == _VK_ESCAPE):
                state["rect"] = None
                state["finished"] = True
                _close(hwnd)
                return 0
            if msg == _WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wp, lp)
        except Exception:
            return user32.DefWindowProcW(hwnd, msg, wp, lp)

    wnd_proc_ref = wndproc_t(wndproc)
    hinst = k32.GetModuleHandleW(None)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.style = 0
    wc.lpfnWndProc = wnd_proc_ref
    wc.hInstance = hinst
    wc.hCursor = user32.LoadCursorW(None, _IDC_CROSS)
    wc.lpszClassName = _CLASS_NAME
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        raise CaptureUnavailable("无法创建截图覆盖窗口（错误码 %d）"
                                 % ctypes.get_last_error())
    hwnd = None
    try:
        hwnd = user32.CreateWindowExW(_WS_EX_TOPMOST | _WS_EX_TOOLWINDOW, _CLASS_NAME, "截图选区",
                                      _WS_POPUP | _WS_VISIBLE, vx, vy, vw, vh, None, None, hinst, None)
        if not hwnd:
            raise CaptureUnavailable("无法创建截图覆盖窗口（错误码 %d）"
                                     % ctypes.get_last_error())
        user32.ShowWindow(hwnd, _SW_SHOW)
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
        user32.UpdateWindow(hwnd)

        msg = wt.MSG()
        deadline = time.monotonic() + max(1.0, float(timeout))
        while not state["finished"]:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == _WM_QUIT:
                    state["finished"] = True
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if state["finished"]:
                break
            if user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000:   # 焦点拿不到时兜底
                state["rect"] = None
                user32.DestroyWindow(hwnd)
                break
            if time.monotonic() > deadline:
                state["rect"] = None
                user32.DestroyWindow(hwnd)
                break
            time.sleep(0.004)
        if not state["finished"]:
            state["finished"] = True
        return state["rect"]
    finally:
        try:
            if hwnd:
                user32.UnregisterClassW(_CLASS_NAME, hinst)
        except Exception:
            pass


def crop_region(frozen: Image.Image, vx: int, vy: int, vw: int, vh: int,
                selection: Tuple[int, int, int, int]) -> Image.Image:
    """从冻结的全屏图里裁出选区（选区为虚拟屏坐标 x/y/w/h）。

    冻结图与虚拟屏分辨率不一致时（DPI 缩放等）按比例映射到冻结图坐标。
    """
    fw, fh = frozen.size
    x, y, w, h = selection
    sx = fw / float(vw) if vw else 1.0
    sy = fh / float(vh) if vh else 1.0
    bx0 = int(round((x - vx) * sx)); by0 = int(round((y - vy) * sy))
    bx1 = int(round((x - vx + w) * sx)); by1 = int(round((y - vy + h) * sy))
    bx0 = max(0, min(bx0, fw - 1)); by0 = max(0, min(by0, fh - 1))
    bx1 = max(bx0 + 1, min(bx1, fw)); by1 = max(by0 + 1, min(by1, fh))
    return frozen.crop((bx0, by0, bx1, by1))


def encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def capture_interactive(timeout: float = 120.0) -> CaptureResult:
    """冻结整个虚拟屏 → 显示全屏选区 → 用户拖拽 → 返回选中区域的 PNG 字节。

    取消（Esc / 右键 / 单击未拖拽 / 超时）抛 CaptureCancelled；平台不支持抛 CaptureUnavailable。
    """
    if not supported():
        raise CaptureUnavailable("当前平台不支持原生框选截图（仅 Windows 提供）；请改用粘贴、拖入或选择文件")
    _ensure_dpi_aware()
    vx, vy, vw, vh = virtual_screen_bounds()
    if vw <= 0 or vh <= 0:
        raise CaptureUnavailable("无法读取屏幕尺寸，不能截屏")
    frozen = grab_virtual_screen()
    fw, fh = frozen.size
    if fw <= 0 or fh <= 0:
        raise CaptureUnavailable("无法抓取屏幕画面（当前会话可能没有可捕获的桌面）")
    sel = _select_rect(vx, vy, vw, vh, frozen, timeout)
    if sel is None:
        raise CaptureCancelled()
    crop = crop_region(frozen, vx, vy, vw, vh, sel)
    return CaptureResult(data=encode_png(crop), width=crop.width, height=crop.height,
                         region=sel)