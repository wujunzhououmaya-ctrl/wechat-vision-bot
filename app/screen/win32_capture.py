"""DPI-aware Windows WeChat window locator and real-time screen capture."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil
from PIL import Image, ImageGrab

from app.config import NormalizedBox, ScreenCaptureConfig

try:
    import win32con
    import win32gui
    import win32process
    import win32ui

    HAS_WIN32 = True
except Exception:
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]
    win32process = None  # type: ignore[assignment]
    win32ui = None  # type: ignore[assignment]
    HAS_WIN32 = False


def fast_grab_bbox(bbox: tuple[int, int, int, int]) -> Image.Image:
    """
    Ultra-fast Win32 BitBlt screen grab (~5-12ms for a WeChat window, 3-5x faster than PIL.ImageGrab).
    Falls back automatically to PIL.ImageGrab.grab if BitBlt is unavailable.
    """
    left, top, right, bottom = bbox
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        raise RuntimeError(f"无效截屏区域: {bbox}")

    if HAS_WIN32 and os.name == "nt" and win32ui is not None:
        hdesktop = None
        srcdc = None
        memdc = None
        bmp = None
        try:
            hdesktop = win32gui.GetDesktopWindow()
            srcdc = win32gui.GetWindowDC(hdesktop)
            mfc_dc = win32ui.CreateDCFromHandle(srcdc)
            memdc = mfc_dc.CreateCompatibleDC()
            bmp = win32ui.CreateBitmap()
            bmp.CreateCompatibleBitmap(mfc_dc, width, height)
            memdc.SelectObject(bmp)
            memdc.BitBlt((0, 0), (width, height), mfc_dc, (left, top), win32con.SRCCOPY)
            bmpinfo = bmp.GetInfo()
            bmpstr = bmp.GetBitmapBits(True)
            img = Image.frombuffer(
                "RGB",
                (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                bmpstr,
                "raw",
                "BGRX",
                0,
                1,
            )
            return img.copy()
        except Exception:
            pass
        finally:
            try:
                if bmp is not None:
                    win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
            try:
                if memdc is not None:
                    memdc.DeleteDC()
            except Exception:
                pass
            try:
                if srcdc is not None and hdesktop is not None:
                    win32gui.ReleaseDC(hdesktop, srcdc)
            except Exception:
                pass

    return ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")


_DPI_INITIALIZED = False


def enable_dpi_awareness() -> None:
    """Ensure GetWindowRect, ImageGrab, and SendInput use identical physical pixel coordinates."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or os.name != "nt":
        return
    _DPI_INITIALIZED = True
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


@dataclass
class WindowInfo:
    hwnd: int
    pid: int
    process_name: str
    title: str
    class_name: str
    bbox: tuple[int, int, int, int]  # (left, top, right, bottom)
    is_minimized: bool = False
    display_affinity: int = 0  # 0=WDA_NONE, 1=WDA_MONITOR, 17(0x11)=WDA_EXCLUDEFROMCAPTURE

    @property
    def width(self) -> int:
        return max(0, self.bbox[2] - self.bbox[0])

    @property
    def height(self) -> int:
        return max(0, self.bbox[3] - self.bbox[1])

    @property
    def capture_protected(self) -> bool:
        return self.display_affinity != 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "process_name": self.process_name,
            "title": self.title,
            "class_name": self.class_name,
            "bbox": list(self.bbox),
            "width": self.width,
            "height": self.height,
            "is_minimized": self.is_minimized,
            "display_affinity": self.display_affinity,
            "capture_protected": self.capture_protected,
        }


@dataclass
class CapturedFrame:
    image: Image.Image
    bbox: tuple[int, int, int, int]
    hwnd: int | None
    source_mode: str
    process_name: str
    window_title: str
    captured_at: float


def _get_window_display_affinity(hwnd: int) -> int:
    """Read-only check for WDA_MONITOR (1) or WDA_EXCLUDEFROMCAPTURE (17 / 0x11)."""
    if os.name != "nt":
        return 0
    try:
        aff = ctypes.wintypes.DWORD(0)
        if ctypes.windll.user32.GetWindowDisplayAffinity(ctypes.wintypes.HWND(hwnd), ctypes.byref(aff)):
            return int(aff.value)
    except Exception:
        pass
    return 0


def _get_dwm_extended_frame_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
    """Get exact visible window bounds without Windows invisible shadow margins."""
    if os.name != "nt":
        return None
    try:
        rect = ctypes.wintypes.RECT()
        dwmwa_extended_frame_bounds = 9
        hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.wintypes.HWND(hwnd),
            ctypes.wintypes.DWORD(dwmwa_extended_frame_bounds),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    return None


def find_wechat_windows(target_processes: list[str] | None = None) -> list[WindowInfo]:
    """Locate visible WeChat desktop main windows (supports Weixin.exe 4.x and WeChat.exe 3.9.x)."""
    enable_dpi_awareness()
    if not HAS_WIN32 or os.name != "nt":
        return []

    wanted = {p.lower() for p in (target_processes or ["Weixin.exe", "WeChat.exe"])}
    pid_name_cache: dict[int, str] = {}
    results: list[WindowInfo] = []

    def _callback(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            pname = pid_name_cache.get(pid)
            if pname is None:
                try:
                    pname = psutil.Process(pid).name()
                except Exception:
                    pname = ""
                pid_name_cache[pid] = pname
            if pname.lower() not in wanted:
                return True

            is_min = bool(win32gui.IsIconic(hwnd))
            bbox = _get_dwm_extended_frame_bounds(hwnd)
            if bbox is None:
                bbox = tuple(win32gui.GetWindowRect(hwnd))  # type: ignore[assignment]

            width = bbox[2] - bbox[0]
            height = bbox[3] - bbox[1]
            # Filter out tiny floating trays, shadow helpers, and toolbars
            if not is_min and (width < 420 or height < 360):
                return True

            title = win32gui.GetWindowText(hwnd) or ""
            class_name = win32gui.GetClassName(hwnd) or ""
            affinity = _get_window_display_affinity(hwnd)
            results.append(
                WindowInfo(
                    hwnd=hwnd,
                    pid=pid,
                    process_name=pname,
                    title=title,
                    class_name=class_name,
                    bbox=bbox,
                    is_minimized=is_min,
                    display_affinity=affinity,
                )
            )
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_callback, None)
    except Exception:
        return []

    # Sort priority:
    # 1. Non-minimized
    # 2. Capture-able (not WDA_EXCLUDEFROMCAPTURE) — auto-prefers WeChat 3.9 over protected 4.2!
    # 3. Main chat window class (WeChatMainWndForPC for 3.9 / title '微信') — ignores popped-out image/browser windows
    # 4. Largest window area
    results.sort(
        key=lambda w: (
            not w.is_minimized,
            not w.capture_protected,
            w.class_name == "WeChatMainWndForPC" or w.title == "微信",
            w.width * w.height,
        ),
        reverse=True,
    )
    return results


def find_primary_wechat_window(target_processes: list[str] | None = None) -> WindowInfo | None:
    wins = find_wechat_windows(target_processes)
    return wins[0] if wins else None


def detect_wechat_environment(target_processes: list[str] | None = None) -> dict[str, Any]:
    """Inspect installed WeChat PC binaries, running processes, and live window geometry."""
    enable_dpi_awareness()
    target_set = {p.lower() for p in (target_processes or ["Weixin.exe", "WeChat.exe"])}

    # Check standard install paths
    install_candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tencent" / "Weixin" / "Weixin.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tencent" / "Weixin" / "Weixin.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tencent" / "WeChat" / "WeChat.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tencent" / "WeChat" / "WeChat.exe",
    ]
    installed: list[dict[str, str]] = []
    for p in install_candidates:
        if p.exists():
            installed.append(
                {
                    "path": str(p),
                    "edition": "微信 4.x (Weixin)" if p.name.lower() == "weixin.exe" else "微信 3.9.x (WeChat)",
                }
            )

    running_procs: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = proc.info.get("name") or ""
            if name.lower() in target_set:
                running_procs.append({"pid": proc.info["pid"], "name": name})
        except Exception:
            continue

    windows = find_wechat_windows(target_processes)
    primary = windows[0].to_dict() if windows else None

    screen_size = [0, 0]
    try:
        user32 = ctypes.windll.user32
        screen_size = [int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))]
    except Exception:
        pass

    return {
        "has_win32": HAS_WIN32,
        "installed": installed,
        "running_processes": running_procs,
        "wechat_running": len(running_procs) > 0,
        "window_found": primary is not None,
        "primary_window": primary,
        "all_windows": [w.to_dict() for w in windows],
        "screen_size": screen_size,
    }


def capture_wechat_screen(
    cfg: ScreenCaptureConfig,
    mock_screen: Any | None = None,
) -> CapturedFrame:
    """Capture a live frame from WeChat PC window, custom screen region, or simulator."""
    enable_dpi_awareness()
    now = time.time()

    if cfg.source_mode == "simulator":
        if mock_screen is None:
            raise RuntimeError("仿真微信屏幕实例未初始化")
        img = mock_screen.render()
        w, h = img.size
        return CapturedFrame(
            image=img,
            bbox=(0, 0, w, h),
            hwnd=None,
            source_mode="simulator",
            process_name="Simulator",
            window_title=f"仿真微信 ({mock_screen.active_chat})",
            captured_at=now,
        )

    if cfg.source_mode == "custom_region":
        if len(cfg.custom_region) != 4:
            raise RuntimeError("自定义截屏区域格式错误，应为 [left, top, right, bottom]")
        left, top, right, bottom = [int(v) for v in cfg.custom_region]
        if right <= left + 50 or bottom <= top + 50:
            raise RuntimeError("自定义截屏区域宽高过小")
        img = fast_grab_bbox((left, top, right, bottom))
        return CapturedFrame(
            image=img,
            bbox=(left, top, right, bottom),
            hwnd=None,
            source_mode="custom_region",
            process_name="CustomRegion",
            window_title=f"自定义区域 {left},{top}-{right},{bottom}",
            captured_at=now,
        )

    # Default: wechat_window
    win = find_primary_wechat_window(cfg.target_processes)
    if win is None:
        raise RuntimeError(
            "未检测到已打开的微信 PC 窗口（Weixin.exe / WeChat.exe）。请先登录电脑版微信并保持主窗口打开不要最小化。"
        )
    if win.is_minimized:
        raise RuntimeError(
            "检测到微信窗口当前处于最小化状态，请先将微信主窗口恢复到桌面上（不可最小化）。"
        )

    img = fast_grab_bbox(win.bbox)
    return CapturedFrame(
        image=img,
        bbox=win.bbox,
        hwnd=win.hwnd,
        source_mode="wechat_window",
        process_name=win.process_name,
        window_title=win.title or win.process_name,
        captured_at=now,
    )


def crop_normalized_roi(image: Image.Image, box: NormalizedBox) -> Image.Image:
    """Crop a normalized ROI box from a full WeChat screenshot."""
    w, h = image.size
    x1, y1, x2, y2 = box.to_pixels(w, h)
    return image.crop((x1, y1, x2, y2))


def resize_for_vision(image: Image.Image, max_width: int = 1120) -> Image.Image:
    """Downscale image while preserving crisp Chinese font legibility."""
    w, h = image.size
    if w <= max_width:
        return image
    scale = max_width / float(w)
    new_h = max(1, int(round(h * scale)))
    return image.resize((max_width, new_h), Image.Resampling.LANCZOS)
