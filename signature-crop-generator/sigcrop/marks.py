"""Marks other than the signature: the company stamp, the meterai, and the lines an empty signing space shows.

The stamp follows the contract generator's `make_stamp` (round with lettering round the ring, or rectangular), plus an
oval one; the meterai follows its `make_meterai`.
"""

from __future__ import annotations

import math
import random

import numpy as np
from PIL import Image, ImageDraw

from sigcrop import fonts
from sigcrop.ink import smooth_noise, stamp_texture

STAMP_PX = 600  # a stamp is drawn this size before it is scaled onto the page


def _bold(pair, size: float):
    return fonts.font(pair, size, bold=True)


def _ring_text(img: Image.Image, text: str, cx: float, cy: float, rx: float, ry: float, size: int, pair) -> None:
    """Letters round an ellipse, each turned to face out."""
    font = _bold(pair, size)
    for i, ch in enumerate(text):
        angle = 360 * i / len(text)
        rad = math.radians(angle - 90)
        x, y = cx + rx * math.cos(rad), cy + ry * math.sin(rad)
        glyph = Image.new("L", (size * 2, size * 2), 0)
        ImageDraw.Draw(glyph).text((size, size), ch, font=font, fill=255, anchor="mm")
        glyph = glyph.rotate(-angle, resample=Image.Resampling.BICUBIC)
        img.paste(255, (int(x - size), int(y - size), int(x - size) + glyph.width, int(y - size) + glyph.height), glyph)


def make_stamp(rng: random.Random, shape: str, name: str, acronym: str, city: str) -> np.ndarray:
    """A company stamp's alpha (float32), `shape` round, oval or rect, turned at random."""
    pair = rng.choice(fonts.body_fonts()) if fonts.body_fonts() else None
    size = STAMP_PX
    img = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(img)
    c = size / 2
    unit = rng.choice(["HRD", "HR DEPT", "PERSONALIA", "KEUANGAN", ""])
    if shape in ("round", "oval"):
        r1 = size * 0.47
        rx, ry = (r1, r1) if shape == "round" else (r1, r1 * rng.uniform(0.6, 0.75))
        inner = rng.uniform(0.6, 0.72)
        draw.ellipse([c - rx, c - ry, c + rx, c + ry], outline=255, width=rng.randint(6, 12))
        if rng.random() < 0.5:  # a second outer ring
            draw.ellipse([c - rx + 18, c - ry + 18, c + rx - 18, c + ry - 18], outline=255, width=3)
        draw.ellipse([c - rx * inner, c - ry * inner, c + rx * inner, c + ry * inner], outline=255, width=rng.randint(3, 6))
        text = f"{name.upper()} * {city.upper()} * "
        mid = (1 + inner) / 2
        letter = int(min(52, 2 * math.pi * rx * mid / len(text) * 1.3))
        _ring_text(img, text, c, c, rx * mid + 4, ry * mid + 4, letter, pair)
        draw.text((c, c - ry * inner * 0.15), acronym, font=_bold(pair, ry * inner * 0.55), fill=255, anchor="mm")
        if unit:
            draw.text((c, c + ry * inner * 0.45), unit, font=_bold(pair, ry * inner * 0.22), fill=255, anchor="mm")
        angle = rng.uniform(0, 360) if shape == "round" else rng.uniform(-25, 25)
    else:
        x0, y0, x1, y1 = size * 0.05, size * rng.uniform(0.25, 0.33), size * 0.95, size * rng.uniform(0.67, 0.75)
        draw.rounded_rectangle([x0, y0, x1, y1], radius=rng.randint(0, 24), outline=255, width=rng.randint(6, 11))
        if rng.random() < 0.6:
            draw.rounded_rectangle([x0 + 16, y0 + 16, x1 - 16, y1 - 16], radius=12, outline=255, width=3)
        letter = int(min(48, (x1 - x0 - 60) / max(len(name), 1) * 1.8))
        draw.text((c, c - 22), name.upper(), font=_bold(pair, letter), fill=255, anchor="mm")
        draw.text((c, c + 34), (unit or city).upper(), font=_bold(pair, 30), fill=255, anchor="mm")
        angle = rng.uniform(-15, 15)
    img = img.rotate(angle, resample=Image.Resampling.BICUBIC)
    return stamp_texture(np.asarray(img, np.float32) / 255.0, rng)


def make_meterai(rng: random.Random) -> np.ndarray:
    """A meterai sticker as RGBA uint8: pink-violet paper with a guilloche pattern, the value and a serial."""
    pair = rng.choice(fonts.body_fonts()) if fonts.body_fonts() else None
    w, h = 420, 250
    nrng = np.random.default_rng(rng.getrandbits(32))
    base = np.array([rng.uniform(220, 245), rng.uniform(165, 205), rng.uniform(185, 220)], np.float32)
    arr = np.ones((h, w, 3), np.float32) * base
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    for k in range(6):
        wave = np.sin(xx / rng.uniform(8, 20) + np.sin(yy / rng.uniform(10, 30)) * 3 + k)
        arr -= (wave > 0.96)[..., None] * np.array([40, 70, 40], np.float32)
    arr *= (0.92 + 0.12 * smooth_noise(nrng, h, w, 6))[..., None]
    arr += nrng.normal(0, 4, arr.shape)
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")
    draw = ImageDraw.Draw(img)
    ink = (120, 30, 70)
    draw.rectangle([4, 4, w - 5, h - 5], outline=ink, width=4)
    draw.text((w * 0.3, h * 0.22), "METERAI", font=_bold(pair, 40), fill=ink, anchor="mm")
    draw.text((w * 0.3, h * 0.4), "TEMPEL", font=_bold(pair, 26), fill=ink, anchor="mm")
    draw.text((w * 0.72, h * 0.55), rng.choice(["10000", "10.000"]), font=_bold(pair, 64), fill=ink, anchor="mm")
    serial = "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789") for _ in range(16))
    draw.text((w * 0.5, h * 0.85), serial, font=fonts.font(pair, 20), fill=ink, anchor="mm")
    turned = img.convert("RGBA").rotate(rng.uniform(-6, 6), resample=Image.Resampling.BICUBIC, expand=True)
    return np.asarray(turned)
