"""CLI diagnostic tool: checks WeChat PC window detection, DPI, and BitBlt capture latency."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import ScreenCaptureConfig
from app.screen.visual_detector import detect_unread_red_dots
from app.screen.win32_capture import capture_wechat_screen, detect_wechat_environment


def main() -> None:
    env = detect_wechat_environment()
    print("=== 本机微信实时截屏环境检测 ===")
    print(json.dumps(env, ensure_ascii=False, indent=2))

    if env["window_found"] and not env["primary_window"]["is_minimized"]:
        cfg = ScreenCaptureConfig(source_mode="wechat_window")
        t0 = time.perf_counter()
        frame = capture_wechat_screen(cfg)
        cap_ms = (time.perf_counter() - t0) * 1000
        dots = detect_unread_red_dots(frame.image, cfg.roi.session_list)
        print(f"\n[OK] 截屏成功！尺寸={frame.image.size}, BitBlt 耗时={cap_ms:.1f}ms, 检测到未读红点数={len(dots)}")
        for i, d in enumerate(dots, 1):
            print(f"  未读红点 #{i}: badge=({d.badge_x},{d.badge_y}), click=({d.click_x},{d.click_y}), pixels={d.pixel_count}")
    else:
        print("\n[提示] 当前未打开微信桌面主窗口，启动后可直接在网页里使用「内置仿真微信」体验，或登录微信后点击「检测微信窗口」。")


if __name__ == "__main__":
    main()
