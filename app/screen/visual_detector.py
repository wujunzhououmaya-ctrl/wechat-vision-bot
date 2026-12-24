"""Fast pure-NumPy visual detectors: pixel change diff, WeChat unread red-badge detection, and preview overlay."""

from __future__ import annotations

import io
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from app.config import NormalizedBox, ScreenROIConfig
from app.screen.win32_capture import crop_normalized_roi


@dataclass
class UnreadDot:
    """Detected unread red notification dot inside the left WeChat session list."""

    # Coordinates relative to the full WeChat window
    badge_x: int
    badge_y: int
    # Safe click point to select this session row (relative to full WeChat window)
    click_x: int
    click_y: int
    # Normalized click coordinates (0.0 - 1.0)
    norm_click_x: float
    norm_click_y: float
    pixel_count: int
    box: tuple[int, int, int, int]  # (x1, y1, x2, y2) relative to full WeChat window

    def to_dict(self) -> dict[str, Any]:
        return {
            "badge_x": self.badge_x,
            "badge_y": self.badge_y,
            "click_x": self.click_x,
            "click_y": self.click_y,
            "norm_click_x": round(self.norm_click_x, 4),
            "norm_click_y": round(self.norm_click_y, 4),
            "pixel_count": self.pixel_count,
            "box": list(self.box),
        }


def compute_image_diff(img_a: Image.Image | None, img_b: Image.Image) -> float:
    """
    Fast perceptual change score (0.0 - 100.0) on a downsampled grayscale pair.
    Uses significant-pixel change ratio (|delta| >= 10) so even a single short 2-char WeChat
    bubble on a light gray background reliably produces a clear score (>= 2.0), while a static
    screen stays 0.0. Zero LLM cost; typically < 4ms.
    """
    if img_a is None:
        return 100.0
    target_size = (320, 220)
    arr_a = np.asarray(img_a.convert("L").resize(target_size, Image.Resampling.BILINEAR), dtype=np.float32)
    arr_b = np.asarray(img_b.convert("L").resize(target_size, Image.Resampling.BILINEAR), dtype=np.float32)
    abs_diff = np.abs(arr_a - arr_b)
    # Count pixels that changed meaningfully (filters out tiny subpixel/theme jitter)
    changed_pct = float(np.mean(abs_diff >= 10.0)) * 100.0
    mean_diff = float(np.mean(abs_diff))
    score = max(changed_pct * 4.5, mean_diff * 3.0)
    return min(100.0, score)


def detect_unread_red_dots(
    image: Image.Image,
    session_list_box: NormalizedBox,
    min_pixels: int = 18,
) -> list[UnreadDot]:
    """
    Detect WeChat's bright red unread notification badges (#FA5151 / #FF3B30) in the session list ROI.
    Uses 4-connected component clustering in pure NumPy/Python with geometric size filters to ignore red avatars.
    """
    full_w, full_h = image.size
    rx1, ry1, rx2, ry2 = session_list_box.to_pixels(full_w, full_h)
    roi_img = image.crop((rx1, ry1, rx2, ry2)).convert("RGB")
    roi_w, roi_h = roi_img.size
    if roi_w < 10 or roi_h < 10:
        return []

    arr = np.asarray(roi_img, dtype=np.int16)
    r = arr[:, :, 0]
    g = arr[:, :, 1]
    b = arr[:, :, 2]

    # WeChat unread badge signature (works in both Light and Dark themes)
    mask = (r >= 200) & (g <= 95) & (b <= 95) & ((r - g) >= 115) & ((r - b) >= 115)

    ys, xs = np.nonzero(mask)
    if len(xs) < min_pixels:
        return []

    # Connected component BFS on sparse red pixel set
    visited = np.zeros(mask.shape, dtype=np.bool_)
    dots: list[UnreadDot] = []

    for start_y, start_x in zip(ys.tolist(), xs.tolist()):
        if visited[start_y, start_x]:
            continue
        q: deque[tuple[int, int]] = deque([(start_y, start_x)])
        visited[start_y, start_x] = True
        count = 0
        min_x = max_x = start_x
        min_y = max_y = start_y
        sum_x = 0
        sum_y = 0

        while q:
            cy, cx = q.popleft()
            count += 1
            sum_x += cx
            sum_y += cy
            if cx < min_x:
                min_x = cx
            if cx > max_x:
                max_x = cx
            if cy < min_y:
                min_y = cy
            if cy > max_y:
                max_y = cy

            # Allow 2px gap bridging (handles white numbers like "1", "2", "99" inside the red pill!)
            for ny in range(max(0, cy - 2), min(roi_h, cy + 3)):
                for nx in range(max(0, cx - 2), min(roi_w, cx + 3)):
                    if mask[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        q.append((ny, nx))

        bw = max_x - min_x + 1
        bh = max_y - min_y + 1
        # Filter out noise specks and large red avatar photos
        if count < min_pixels:
            continue
        if bw > 56 or bh > 36 or bw < 5 or bh < 5:
            continue
        aspect = bw / float(bh)
        if aspect < 0.45 or aspect > 3.2:
            continue

        # In WeChat session rows, unread dots sit on the top-right corner of the avatar (left 36% of session column).
        # Keeping rel_x_in_roi <= 0.36 avoids false hits on red preview text like "[2条通知]" or "[有人@我]".
        rel_x_in_roi = (sum_x / count) / float(roi_w)
        if rel_x_in_roi > 0.36:
            continue

        badge_x = rx1 + int(round(sum_x / count))
        badge_y = ry1 + int(round(sum_y / count))
        # Click slightly right & below the badge (right in the middle of the contact name/row)
        click_x = min(rx2 - 14, max(rx1 + 14, rx1 + int(round(roi_w * 0.55))))
        click_y = min(ry2 - 10, max(ry1 + 10, badge_y + 14))

        dots.append(
            UnreadDot(
                badge_x=badge_x,
                badge_y=badge_y,
                click_x=click_x,
                click_y=click_y,
                norm_click_x=click_x / float(full_w),
                norm_click_y=click_y / float(full_h),
                pixel_count=count,
                box=(rx1 + min_x, ry1 + min_y, rx1 + max_x, ry1 + max_y),
            )
        )

    # Deduplicate dots that sit on almost the same row (within 22px vertically)
    dots.sort(key=lambda d: d.badge_y)
    merged: list[UnreadDot] = []
    for d in dots:
        if merged and abs(d.badge_y - merged[-1].badge_y) < 22:
            if d.pixel_count > merged[-1].pixel_count:
                merged[-1] = d
        else:
            merged.append(d)
    return merged


def detect_bottom_bubble_side_hint(image: Image.Image, chat_messages_box: NormalizedBox) -> str:
    """
    Fast, high-precision detector locating the lowest message band in chat_messages and determining
    whether it belongs to SELF ('right_green') or FRIEND ('left_or_other').
    Combines TWO cues so it works for text bubbles, images, stickers, voice, and tiny 2-char bubbles:
      1. Avatar edge check: self messages ALWAYS have the avatar in the far-right strip (x >= 90%)
         and empty far-left strip (x <= 10%); friend messages have the opposite!
      2. Signature WeChat right-side green bubble check (#95EC69 light / #3EB575 dark).
    Returns 'right_green' | 'left_or_other' | 'empty'.
    """
    roi = crop_normalized_roi(image, chat_messages_box).convert("RGB")
    arr_full = np.asarray(roi, dtype=np.int16)
    fh, fw, _ = arr_full.shape
    if fh < 50 or fw < 50:
        return "empty"

    # Trim outer top/bottom border margins so a 1-2px window divider line at the ROI edge is never mistaken for a bubble
    arr = arr_full[4 : fh - 8, :, :]
    h, w, _ = arr.shape

    # Estimate chat background color from median pixel
    bg = np.median(arr.reshape(-1, 3), axis=0)
    fg_mask = np.max(np.abs(arr - bg), axis=2) >= 14
    row_fg_counts = np.sum(fg_mask, axis=1)
    # Ignore full-width 1px horizontal divider lines (> 92% of width)
    row_has_fg = (row_fg_counts >= max(8, int(w * 0.015))) & (row_fg_counts <= int(w * 0.92))
    fg_rows = np.nonzero(row_has_fg)[0]
    if len(fg_rows) == 0:
        return "empty"

    # Locate the contiguous vertical span of the BOTTOM-MOST message block (handles tall stickers too!)
    last_y = int(fg_rows[-1])
    top_y = last_y
    gap = 0
    while top_y > 0 and (last_y - top_y) < 180:
        if row_has_fg[top_y - 1]:
            top_y -= 1
            gap = 0
        else:
            gap += 1
            if gap >= 12:
                break
            top_y -= 1

    band_fg = fg_mask[top_y : last_y + 1, :]
    left_edge_px = int(np.count_nonzero(band_fg[:, : max(12, int(w * 0.11))]))
    right_edge_px = int(np.count_nonzero(band_fg[:, min(w - 12, int(w * 0.89)) :]))

    # Strong avatar-edge signal (handles stickers, photos, voice, and 1-char messages!)
    if right_edge_px >= 120 and right_edge_px > left_edge_px * 3:
        return "right_green"
    if left_edge_px >= 120 and left_edge_px > right_edge_px * 3:
        return "left_or_other"

    # Secondary check: green bubble pixels in the right half of the bottom block
    sub = arr[top_y : last_y + 1, int(w * 0.45) :, :]
    r, g, b = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
    light_green = (r >= 115) & (r <= 185) & (g >= 205) & (g <= 252) & (b >= 75) & (b <= 145) & ((g - r) >= 45)
    dark_green = (r >= 35) & (r <= 95) & (g >= 150) & (g <= 215) & (b >= 85) & (b <= 145) & ((g - r) >= 75)
    green_pixels = int(np.count_nonzero(light_green | dark_green))
    if green_pixels >= 80:
        return "right_green"
    return "left_or_other"


def _load_label_font(size: int = 14) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_annotated_preview(
    image: Image.Image,
    roi: ScreenROIConfig,
    unread_dots: list[UnreadDot] | None = None,
    *,
    show_overlay: bool = True,
    max_width: int = 960,
    jpeg_quality: int = 82,
) -> bytes:
    """Render live preview JPEG with optional ROI boxes and detected red-dot markers."""
    preview = image.copy().convert("RGB")
    orig_w, orig_h = preview.size
    scale = 1.0
    if orig_w > max_width:
        scale = max_width / float(orig_w)
        preview = preview.resize((max_width, max(1, int(round(orig_h * scale)))), Image.Resampling.BILINEAR)

    if show_overlay:
        draw = ImageDraw.Draw(preview, "RGBA")
        font = _load_label_font(13)
        pw, ph = preview.size

        def _draw_box(box: NormalizedBox, color: tuple[int, int, int], label: str) -> None:
            x1, y1, x2, y2 = box.to_pixels(pw, ph)
            draw.rectangle([x1, y1, x2, y2], outline=color + (235,), fill=color + (24,), width=2)
            tw = len(label) * 11 + 12
            draw.rectangle([x1, max(0, y1), min(pw, x1 + tw), min(ph, y1 + 20)], fill=color + (210,))
            draw.text((x1 + 5, max(1, y1 + 2)), label, fill=(255, 255, 255, 255), font=font)

        _draw_box(roi.session_list, (14, 165, 233), "会话列表 ROI")
        _draw_box(roi.chat_header, (245, 158, 11), "标题栏 ROI")
        _draw_box(roi.chat_messages, (16, 185, 129), "消息记录 ROI")

        # Draw input_box and search_box click crosshairs
        for pt, color, label in (
            (roi.input_box, (236, 72, 153), "输入框点击点"),
            (roi.search_box, (99, 102, 241), "搜索框点击点"),
        ):
            px, py = pt.to_pixels(pw, ph)
            r = 10
            draw.ellipse([px - r, py - r, px + r, py + r], outline=color + (245,), fill=color + (60,), width=2)
            draw.line([px - 15, py, px + 15, py], fill=color + (245,), width=2)
            draw.line([px, py - 15, px, py + 15], fill=color + (245,), width=2)
            draw.text((px + 13, py - 9), label, fill=color + (255,), font=font)

        # Highlight detected unread red badges
        for idx, dot in enumerate(unread_dots or [], start=1):
            bx = int(round(dot.badge_x * scale))
            by = int(round(dot.badge_y * scale))
            cx = int(round(dot.click_x * scale))
            cy = int(round(dot.click_y * scale))
            draw.ellipse([bx - 12, by - 12, bx + 12, by + 12], outline=(255, 59, 48, 255), width=3)
            draw.line([bx, by, cx, cy], fill=(255, 59, 48, 200), width=2)
            draw.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], fill=(255, 59, 48, 235))
            draw.text((bx + 14, max(0, by - 8)), f"未读#{idx}", fill=(255, 80, 80, 255), font=font)

    buf = io.BytesIO()
    preview.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue()
