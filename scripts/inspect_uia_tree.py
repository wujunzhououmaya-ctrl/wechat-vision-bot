"""Read-only diagnostic script to inspect the Windows UI Automation control tree of WeChat 4.x / 3.9.x."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uiautomation as auto

from app.screen.win32_capture import find_primary_wechat_window


def dump_tree(ctrl: auto.Control, depth: int = 0, max_depth: int = 6, max_nodes: list[int] | None = None) -> None:
    if max_nodes is None:
        max_nodes = [140]
    if depth > max_depth or max_nodes[0] <= 0:
        return
    max_nodes[0] -= 1

    try:
        rect = ctrl.BoundingRectangle
        r_str = f"({rect.left},{rect.top},{rect.right},{rect.bottom})"
    except Exception:
        r_str = "()"

    name = (ctrl.Name or "").replace("\r", " ").replace("\n", " ")
    if len(name) > 26:
        name = name[:26] + "..."
    cls = ctrl.ClassName or ""
    aid = ctrl.AutomationId or ""
    ctype = ctrl.ControlTypeName or ""
    indent = "  " * depth
    print(f"{indent}- {ctype} cls={cls!r} aid={aid!r} name={name!r} rect={r_str}")

    try:
        children = ctrl.GetChildren()
    except Exception:
        children = []
    for child in children[:25]:
        dump_tree(child, depth + 1, max_depth, max_nodes)


def main() -> None:
    import psutil
    import win32gui
    import win32process

    pids = {
        p.info["pid"]
        for p in psutil.process_iter(["pid", "name"])
        if (p.info["name"] or "").lower() in ("weixin.exe", "wechat.exe")
    }
    print(f"WECHAT_PIDS: {sorted(pids)}")
    found_any = False

    def _cb(hwnd: int, _extra) -> bool:
        nonlocal found_any
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid not in pids or not win32gui.IsWindowVisible(hwnd):
            return True
        rect = win32gui.GetWindowRect(hwnd)
        w, h = rect[2] - rect[0], rect[3] - rect[1]
        if w < 100 or h < 100:
            return True
        found_any = True
        print(
            f"FOUND: hwnd={hwnd} pid={pid} cls={win32gui.GetClassName(hwnd)!r} "
            f"title={win32gui.GetWindowText(hwnd)!r} size={w}x{h} rect={rect}"
        )
        ctrl = auto.ControlFromHandle(hwnd)
        if not ctrl:
            print("  UIA_CONTROL_FROM_HANDLE_FAILED")
            return True
        children = ctrl.GetChildren()
        print(f"  TOP_LEVEL_UIA_CHILDREN_COUNT: {len(children)}")
        dump_tree(ctrl, depth=1, max_depth=8, max_nodes=[160])
        return True

    win32gui.EnumWindows(_cb, None)
    if not found_any:
        print("NO_VISIBLE_WECHAT_WINDOW_FOUND")


if __name__ == "__main__":
    main()
