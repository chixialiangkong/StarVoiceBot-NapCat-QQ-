#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build crisp rounded-square (squircle) .ico files for Star Voice Bot.

Why this exists
---------------
The old icon was a circular photo on a white canvas. Downscaled to the
16/24/32 px frames that Windows uses on the taskbar it turned into an almost
blank white square. This script draws every size *separately* as vector-like
geometry (4x supersampled, then LANCZOS down) and stores every frame as a
32-bit DIB with an alpha channel -- the most compatible format for Explorer
and the taskbar (no PNG-frame decoding surprises).

Two designs are produced:
  * geometric   - squircle + 4-point star + voice waveform  (default, crispest)
  * photo       - squircle-clipped version of the original picture, with a
                  tighter face crop for the tiny sizes (fallback / keeps photo)

Run:  python make_icon.py
"""
from __future__ import annotations

import math
import struct
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

BASE = Path(__file__).resolve().parent
SIZES = [16, 24, 32, 48, 64, 128, 256]
SS = 4  # supersample factor (a 16px frame is drawn on a 64px canvas)

# deep "starry night" indigo gradient, matches the panel's dark theme
C_TOP = (86, 96, 230)     # top-left highlight  #5660E6
C_BOT = (17, 19, 56)      # bottom-right shade  #111338
C_GLOW = (150, 175, 255)  # soft blue glow
C_STAR = (255, 255, 255, 255)
C_BARS = (196, 216, 255, 255)


# --------------------------------------------------------------------------
# squircle mask + gradient background
# --------------------------------------------------------------------------
def squircle_mask(n: int, exponent: float = 4.2, fill: float = 0.94) -> np.ndarray:
    """Superellipse |x|^p + |y|^p <= 1, feathered by ~half a physical pixel.

    A hard binary mask on the 4x canvas plus a small Gaussian blur, followed
    by the final LANCZOS downscale, gives a clean 1px antialiased rim. Trying
    to compute the edge alpha analytically makes the ramp width vary with the
    local superellipse gradient and produces speckled semi-transparent pixels.
    """
    yy, xx = np.mgrid[0:n, 0:n]
    x = (xx + 0.5 - n / 2) / (n * fill / 2)
    y = (yy + 0.5 - n / 2) / (n * fill / 2)
    r = (np.abs(x) ** exponent + np.abs(y) ** exponent) ** (1.0 / exponent)
    hard = Image.fromarray(((r <= 1.0).astype(np.uint8) * 255), "L")
    hard = hard.filter(ImageFilter.GaussianBlur(SS * 0.55))
    return np.array(hard, np.float32) / 255.0


def gradient(n: int) -> np.ndarray:
    yy, xx = np.mgrid[0:n, 0:n]
    t = ((xx + yy) / (2.0 * (n - 1))).astype(np.float32)[..., None]
    top = np.array(C_TOP, np.float32)
    bot = np.array(C_BOT, np.float32)
    arr = top * (1 - t) + bot * t
    # soft radial highlight in the upper-left quadrant
    dx = (xx - n * 0.27) / (n * 0.85)
    dy = (yy - n * 0.20) / (n * 0.85)
    g = np.exp(-(dx * dx + dy * dy) * 2.4).astype(np.float32)[..., None]
    arr = arr * (1 - 0.34 * g) + np.array(C_GLOW, np.float32) * (0.34 * g)
    return np.clip(arr, 0, 255).astype(np.uint8)


# --------------------------------------------------------------------------
# foreground symbols
# --------------------------------------------------------------------------
def star_points(cx: float, cy: float, radius: float, inner: float = 0.26) -> list[tuple[float, float]]:
    """A 4-point sparkle: alternating long/short vertices, first point up."""
    pts = []
    for i in range(8):
        a = -math.pi / 2 + i * math.pi / 4
        r = radius if i % 2 == 0 else radius * inner
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def draw_symbol(layer: Image.Image, n: int, detail: int) -> None:
    d = ImageDraw.Draw(layer)

    # main star -- slightly larger on tiny frames so it survives 16px
    cx, cy = n * 0.5, n * 0.365
    radius = n * (0.275 if detail == 1 else (0.255 if detail == 2 else 0.240))
    d.polygon(star_points(cx, cy, radius), fill=C_STAR)

    # companion sparkles only where there is room for them
    if detail >= 2:
        r2 = n * (0.055 if detail == 2 else 0.048)
        d.polygon(star_points(n * 0.225, n * 0.245, r2), fill=(255, 255, 255, 210))
        d.polygon(star_points(n * 0.790, n * 0.285, r2 * 0.8), fill=(255, 255, 255, 185))
    if detail >= 3:
        d.polygon(star_points(n * 0.810, n * 0.505, r2 * 0.6), fill=(255, 255, 255, 150))

    # voice waveform: rounded vertical bars, count/detail scaled by size
    if detail == 1:
        heights = [0.105, 0.175, 0.105]
        w, gap = n * 0.105, n * 0.055
    elif detail == 2:
        heights = [0.085, 0.155, 0.215, 0.145, 0.085]
        w, gap = n * 0.087, n * 0.045
    else:
        heights = [0.075, 0.135, 0.205, 0.140, 0.075]
        w, gap = n * 0.072, n * 0.040
    count = len(heights)
    total = count * w + (count - 1) * gap
    x0 = (n - total) / 2
    yc = n * (0.775 if detail == 1 else 0.755)
    for i, h in enumerate(heights):
        x = x0 + i * (w + gap)
        hh = n * h
        d.rounded_rectangle(
            [x, yc - hh / 2, x + w, yc + hh / 2],
            radius=w / 2,
            fill=C_BARS,
        )


def _clean_alpha(img: Image.Image) -> Image.Image:
    """Kill the sub-24 alpha speckles LANCZOS leaves outside a hard edge.

    Those hairs are invisible at 1:1 on a mid-gray taskbar but show up as a
    dotted halo on light/dark backgrounds, so clamp them to fully transparent
    (and near-opaque pixels to fully opaque).
    """
    arr = np.array(img)
    a = arr[..., 3]
    arr[..., 3] = np.where(a < 24, 0, np.where(a > 232, 255, a)).astype(np.uint8)
    return Image.fromarray(arr, "RGBA")


def render_geometric(size: int) -> Image.Image:
    n = size * SS
    detail = 3 if size >= 64 else (2 if size >= 32 else 1)
    mask = squircle_mask(n)

    rgba = np.dstack([gradient(n), (mask * 255).astype(np.uint8)])
    img = Image.fromarray(rgba, "RGBA")

    symbol = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    draw_symbol(symbol, n, detail)
    img = Image.alpha_composite(img, symbol)

    # 1 physical pixel inner rim -> keeps the shape readable on light taskbars
    if detail >= 2:
        inner = squircle_mask(n, fill=0.94 - 2.0 * SS / n)
        ring = np.clip(mask - inner, 0.0, 1.0) * 0.30
        arr = np.array(img).astype(np.float32)
        arr[..., :3] = arr[..., :3] * (1 - ring[..., None]) + 255.0 * ring[..., None]
        img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGBA")

    # final alpha is the squircle (symbols are strictly inside it)
    img.putalpha(Image.fromarray((mask * 255).astype(np.uint8)))
    return _clean_alpha(img.resize((size, size), Image.LANCZOS))


# --------------------------------------------------------------------------
# portrait variant (APPLIED): use the original photo, crop away the white
# corners, fill a rounded square, and focus on the face at tiny sizes
# --------------------------------------------------------------------------
def round_rect_mask(n: int, radius: float = 0.205) -> np.ndarray:
    """Rounded-square mask whose corners sit INSIDE the photo (no white corners)."""
    img = Image.new("L", (n, n), 0)
    ImageDraw.Draw(img).rounded_rectangle(
        [0, 0, n - 1, n - 1], radius=int(n * radius), fill=255
    )
    img = img.filter(ImageFilter.GaussianBlur(SS * 0.55))
    return np.array(img, np.float32) / 255.0


def _portrait_crop(source: Image.Image, size: int) -> Image.Image:
    """Keep the whole photo on large frames, tighten onto the face on small ones.

    The face centre in star_source.jpg is around (0.49, 0.40).
    """
    w, h = source.size
    if size <= 32:
        cx, cy, half = 0.49, 0.395, 0.215   # face only -> readable at 16px
    elif size <= 64:
        cx, cy, half = 0.49, 0.410, 0.310   # head + shoulders
    else:
        cx, cy, half = 0.50, 0.500, 0.500   # full original composition
    box = (
        int((cx - half) * w), int((cy - half) * h),
        int((cx + half) * w), int((cy + half) * h),
    )
    return source.crop(box)


def render_portrait(size: int, source: Image.Image) -> Image.Image:
    n = size * SS
    crop = _portrait_crop(source, size)
    rs = crop.resize((n, n), Image.LANCZOS)
    if size <= 64:
        rs = ImageEnhance.Contrast(rs).enhance(1.08)
        rs = rs.filter(ImageFilter.UnsharpMask(
            radius=SS * 1.2, percent=115, threshold=2
        ))
    img = rs.convert("RGBA")
    img.putalpha(Image.fromarray((round_rect_mask(n) * 255).astype(np.uint8)))
    return _clean_alpha(img.resize((size, size), Image.LANCZOS))


# --------------------------------------------------------------------------
# legacy photo variant: squircle-clipped version of the original picture
# --------------------------------------------------------------------------
def _photo_crop(source: Image.Image, size: int) -> Image.Image:
    w, h = source.size
    if size <= 32:
        # tiny frames: tight crop on the face, otherwise it is just noise
        box = (int(w * 0.295), int(h * 0.205), int(w * 0.705), int(h * 0.615))
    elif size <= 64:
        box = (int(w * 0.205), int(h * 0.125), int(w * 0.795), int(h * 0.715))
    else:
        # square crop that removes the white corners of the circular original
        box = (int(w * 0.105), int(h * 0.055), int(w * 0.895), int(h * 0.845))
    crop = source.crop(box)
    side = min(crop.size)
    crop = crop.resize((side * 2, side * 2), Image.LANCZOS) if side < 128 else crop
    return crop


def render_photo(size: int, source: Image.Image) -> Image.Image:
    n = size * SS
    crop = _photo_crop(source, size)
    # cover the canvas, centred
    scale = max(n / crop.width, n / crop.height)
    rs = crop.resize(
        (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
        Image.LANCZOS,
    )
    left = (rs.width - n) // 2
    top = (rs.height - n) // 2
    rs = rs.crop((left, top, left + n, top + n))

    if size <= 48:
        rs = ImageEnhance.Contrast(rs).enhance(1.10)
        rs = ImageEnhance.Sharpness(rs).enhance(1.35)

    mask = squircle_mask(n)
    img = rs.convert("RGBA")
    img.putalpha(Image.fromarray((mask * 255).astype(np.uint8)))

    # thin white rim separates the photo from a dark taskbar
    inner = squircle_mask(n, fill=0.94 - 2.0 * SS / n)
    ring = np.clip(mask - inner, 0.0, 1.0) * 0.55
    arr = np.array(img).astype(np.float32)
    arr[..., :3] = arr[..., :3] * (1 - ring[..., None]) + 255.0 * ring[..., None]
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGBA")
    return _clean_alpha(img.resize((size, size), Image.LANCZOS))


# --------------------------------------------------------------------------
# ICO writer: every frame as a 32-bit DIB (BGRA, bottom-up) + AND mask
# --------------------------------------------------------------------------
def build_ico(frames: list[tuple[int, Image.Image]]) -> bytes:
    header = struct.pack("<HHH", 0, 1, len(frames))
    entries = bytearray()
    blobs = bytearray()
    offset = 6 + 16 * len(frames)

    for size, im in frames:
        px = np.array(im.convert("RGBA"))
        bgra = np.dstack([px[..., 2], px[..., 1], px[..., 0], px[..., 3]])
        xor = bgra[::-1, :, :].tobytes()  # DIB rows are bottom-up
        and_stride = ((size + 31) // 32) * 4
        and_mask = bytes(and_stride * size)
        dib = struct.pack(
            "<IiiHHIIiiII",
            40, size, size * 2, 1, 32, 0,
            len(xor) + len(and_mask), 0, 0, 0, 0,
        ) + xor + and_mask
        w = 0 if size == 256 else size
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(dib), offset)
        blobs += dib
        offset += len(dib)

    return header + bytes(entries) + bytes(blobs)


def make_preview(geo: list[tuple[int, Image.Image]], photo: list[tuple[int, Image.Image]], out: Path) -> None:
    canvas = Image.new("RGB", (900, 620), "#eef0f6")
    d = ImageDraw.Draw(canvas)
    d.text((24, 16), "A  PORTRAIT (applied)  -  original photo, white corners cropped", fill="#151a35")
    d.text((24, 310), "B  geometric (optional)  -  squircle + star + voice", fill="#151a35")
    for row, frames in ((0, geo), (1, photo)):
        y_base = 62 + row * 294
        x = 24
        for size, im in frames:
            tile = Image.new("RGBA", (size, size), "#ffffff00")
            tile.alpha_composite(im)
            # show at 2x for the tiny sizes so the detail is visible
            show = max(size, min(size * 2, 160))
            big = tile.resize((show, show), Image.NEAREST if size <= 32 else Image.LANCZOS)
            checker = Image.new("RGBA", (show, show), "#dfe3eeff")
            checker.alpha_composite(big)
            canvas.paste(checker.convert("RGB"), (x, y_base))
            d.text((x, y_base + show + 8), "%dpx" % size, fill="#3a4166")
            x += show + 22
    canvas.save(out)


def main() -> None:
    src_path = BASE / "star_source.jpg"
    if not src_path.is_file():
        print("star_source.jpg missing - cannot build the portrait icon")
        return
    source = Image.open(src_path).convert("RGB")

    # portrait: exe icon + desktop shortcut icon
    portrait = [(s, render_portrait(s, source)) for s in SIZES]
    portrait_bytes = build_ico(portrait)
    (BASE / "star_portrait.ico").write_bytes(portrait_bytes)
    print("portrait ico: %d bytes -> star_portrait.ico (exe + shortcut)" % len(portrait_bytes))

    # geometric: taskbar / panel window / favicon
    geo = [(s, render_geometric(s)) for s in SIZES]
    geo_bytes = build_ico(geo)
    (BASE / "star_geometric.ico").write_bytes(geo_bytes)
    (BASE / "webui_static" / "favicon.ico").write_bytes(geo_bytes)
    print("geometric ico: %d bytes -> star_geometric.ico + webui_static/favicon.ico (taskbar)"
          % len(geo_bytes))

    make_preview(portrait, geo, BASE / "icon_preview.png")
    print("preview: icon_preview.png")


if __name__ == "__main__":
    main()
