"""Win32 safe GUI input executor: focus window, click, Unicode clipboard paste, send hotkey, idle guard & failsafe."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import time
from typing import Literal

from app.config import ScreenROIConfig
from app.screen.win32_capture import enable_dpi_awareness

try:
    import win32clipboard
    import win32con
    import win32gui

    HAS_WIN32 = True
except Exception:
    win32clipboard = None  # type: ignore[assignment]
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]
    HAS_WIN32 = False


# Win32 SendInput structures
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_V = 0x56
VK_A = 0x41
VK_BACK = 0x08

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.wintypes.LONG),
        ("dy", ctypes.wintypes.LONG),
        ("mouseData", ctypes.wintypes.DWORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.wintypes.WORD),
        ("wScan", ctypes.wintypes.WORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.wintypes.DWORD),
        ("wParamL", ctypes.wintypes.WORD),
        ("wParamH", ctypes.wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.wintypes.DWORD), ("u", _INPUT_UNION)]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.wintypes.UINT), ("dwTime", ctypes.wintypes.DWORD)]


class FailsafeTriggeredError(RuntimeError):
    """Raised when the user moves the mouse to top-left corner (0, 0) to abort automation."""


def get_cursor_pos() -> tuple[int, int]:
    if os.name != "nt":
        return (500, 500)
    pt = ctypes.wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return (int(pt.x), int(pt.y))


def check_corner_failsafe(enabled: bool = True) -> None:
    if not enabled or os.name != "nt":
        return
    x, y = get_cursor_pos()
    if x <= 8 and y <= 8:
        raise FailsafeTriggeredError("检测到鼠标移至屏幕左上角，已触发紧急安全熔断！")


def get_user_idle_seconds() -> float:
    """Return seconds elapsed since the user last moved the mouse or pressed a key."""
    if os.name != "nt":
        return 999.0
    try:
        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 999.0
        tick = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (tick - info.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        return 999.0


def _send_inputs(*inputs: INPUT) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(INPUT))


def _key_event(vk: int, key_up: bool = False) -> INPUT:
    flags = KEYEVENTF_KEYUP if key_up else 0
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0))


def _press_key(vk: int) -> None:
    _send_inputs(_key_event(vk, False), _key_event(vk, True))


def _press_combo(mod_vk: int, key_vk: int) -> None:
    _send_inputs(
        _key_event(mod_vk, False),
        _key_event(key_vk, False),
        _key_event(key_vk, True),
        _key_event(mod_vk, True),
    )


def focus_window(hwnd: int | None) -> bool:
    """Bring the WeChat window to foreground cleanly."""
    if not HAS_WIN32 or not hwnd or os.name != "nt":
        return False
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.08)
        if win32gui.GetForegroundWindow() == hwnd:
            return True
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            # Windows foreground lock workaround: briefly touch Alt key then retry
            _press_key(0x12)  # VK_MENU
            time.sleep(0.03)
            win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.06)
        return True
    except Exception:
        return False


def click_absolute(x: int, y: int, *, corner_failsafe: bool = True) -> None:
    """Move cursor to physical pixel (x, y) and perform a single left click."""
    enable_dpi_awareness()
    check_corner_failsafe(corner_failsafe)
    if os.name != "nt":
        return
    ctypes.windll.user32.SetCursorPos(int(x), int(y))
    time.sleep(0.02)
    check_corner_failsafe(corner_failsafe)
    _send_inputs(
        INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_LEFTDOWN, time=0, dwExtraInfo=0)),
        INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=0, dy=0, mouseData=0, dwFlags=MOUSEEVENTF_LEFTUP, time=0, dwExtraInfo=0)),
    )
    time.sleep(0.04)


def _get_clipboard_text() -> str | None:
    if not HAS_WIN32:
        return None
    for _ in range(3):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
                return None
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.05)
    return None


def _set_clipboard_text(text: str) -> None:
    if not HAS_WIN32:
        raise RuntimeError("pywin32 未就绪，无法写入 Windows 剪贴板")
    last_err: Exception | None = None
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception as e:
            last_err = e
            time.sleep(0.06)
    raise RuntimeError(f"写入剪贴板失败: {last_err}")


def send_text_to_active_wechat(
    window_bbox: tuple[int, int, int, int],
    roi: ScreenROIConfig,
    text: str,
    *,
    hwnd: int | None = None,
    send_hotkey: Literal["enter", "ctrl_enter"] = "enter",
    focus_before_send: bool = True,
    corner_failsafe: bool = True,
) -> None:
    """Focus WeChat, click input box, paste UTF-8 text via clipboard (IME-safe), and press send."""
    enable_dpi_awareness()
    check_corner_failsafe(corner_failsafe)

    if focus_before_send and hwnd:
        focus_window(hwnd)

    left, top, right, bottom = window_bbox
    win_w = right - left
    win_h = bottom - top
    ix, iy = roi.input_box.to_pixels(win_w, win_h)
    click_absolute(left + ix, top + iy, corner_failsafe=corner_failsafe)

    old_clip = _get_clipboard_text()
    try:
        _set_clipboard_text(text)
        time.sleep(0.03)
        check_corner_failsafe(corner_failsafe)
        _press_combo(VK_CONTROL, VK_V)
        time.sleep(0.07)
        check_corner_failsafe(corner_failsafe)
        if send_hotkey == "ctrl_enter":
            _press_combo(VK_CONTROL, VK_RETURN)
        else:
            _press_key(VK_RETURN)
        time.sleep(0.06)
    finally:
        if old_clip is not None:
            try:
                _set_clipboard_text(old_clip)
            except Exception:
                pass


def click_window_point(
    window_bbox: tuple[int, int, int, int],
    rel_x: int,
    rel_y: int,
    *,
    hwnd: int | None = None,
    focus_before_click: bool = True,
    corner_failsafe: bool = True,
) -> None:
    """Click a point relative to the WeChat window's top-left corner."""
    enable_dpi_awareness()
    check_corner_failsafe(corner_failsafe)
    if focus_before_click and hwnd:
        focus_window(hwnd)
    left, top, _, _ = window_bbox
    click_absolute(left + rel_x, top + rel_y, corner_failsafe=corner_failsafe)


def search_and_open_chat(
    window_bbox: tuple[int, int, int, int],
    roi: ScreenROIConfig,
    chat_name: str,
    *,
    hwnd: int | None = None,
    focus_before_send: bool = True,
    corner_failsafe: bool = True,
) -> None:
    """Click WeChat top-left search box, paste contact/group name, and press Enter to open it."""
    enable_dpi_awareness()
    check_corner_failsafe(corner_failsafe)
    if focus_before_send and hwnd:
        focus_window(hwnd)

    left, top, right, bottom = window_bbox
    win_w = right - left
    win_h = bottom - top
    sx, sy = roi.search_box.to_pixels(win_w, win_h)
    click_absolute(left + sx, top + sy, corner_failsafe=corner_failsafe)

    old_clip = _get_clipboard_text()
    try:
        _press_combo(VK_CONTROL, VK_A)
        time.sleep(0.04)
        _press_key(VK_BACK)
        time.sleep(0.04)
        _set_clipboard_text(chat_name)
        time.sleep(0.05)
        _press_combo(VK_CONTROL, VK_V)
        time.sleep(0.65)
        _press_key(VK_RETURN)
        time.sleep(0.4)
    finally:
        if old_clip is not None:
            try:
                _set_clipboard_text(old_clip)
            except Exception:
                pass
