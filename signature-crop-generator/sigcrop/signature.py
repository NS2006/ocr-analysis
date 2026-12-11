"""Handwritten signatures as alpha maps (float32, 0 paper to 1 ink), tight around the ink.

`cursive` and `script_font` follow the contract generator's `procedural_strokes` and `script_alpha`, with wider
ranges; `scrawl`, `loops` and `initials` are new: a fast zigzag, the big looping signatures common in Indonesia, and
one to three large letters. `esign` is an even, clean line, as an e-signature tool places it.
"""

from __future__ import annotations

import math
import random

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from sigcrop import fonts
from sigcrop.ink import pen_texture
from sigcrop.text import signature_text

BASE_WIDTH = 1000  # pixels a signature is drawn at before it is scaled onto the page


def catmull_rom(points, n: int = 16) -> np.ndarray:
    p = np.asarray(points, float)
    p = np.vstack([p[0], p, p[-1]])
    t = np.linspace(0, 1, n, endpoint=False)[:, None]
    out = [
        0.5 * (2 * p1 + (-p0 + p2) * t + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t**2 + (-p0 + 3 * p1 - 3 * p2 + p3) * t**3)
        for p0, p1, p2, p3 in zip(p[:-3], p[1:-2], p[2:-1], p[3:])
    ]
    return np.vstack(out + [p[-2][None]])


def _slant(strokes: list[np.ndarray], amount: float) -> list[np.ndarray]:
    return [np.column_stack([s[:, 0] + amount * s[:, 1], s[:, 1]]) for s in strokes]


def cursive_strokes(rng: random.Random, letters: int, flourish: bool = True) -> list[np.ndarray]:
    """Loops of a running hand with a capital and maybe a flourish, in unit coordinates (y up)."""
    loops = max(1, letters)
    t = np.linspace(0, 2 * np.pi * loops, 60 * loops)
    knots = np.linspace(t[0], t[-1], loops + 2)
    heights = [rng.uniform(0.06, 0.36) for _ in knots]
    for _ in range(rng.choice([0, 1, 1, 2])):
        heights[rng.randrange(1, len(heights))] = rng.uniform(0.45, 0.8)  # ascenders
    ay = np.interp(t, knots, heights)
    v, ax = rng.uniform(0.022, 0.045), rng.uniform(0.02, 0.08)
    main = np.column_stack([v * t - ax * np.sin(t), ay * np.cos(t) + rng.uniform(-0.12, 0.12) * t / t[-1]])
    if rng.random() < 0.8:
        h = rng.uniform(0.45, 1.0)
        cap = np.array([[-0.02, -0.1], [0.0, h * 0.6], [0.06, h], [0.13, h * 0.75], [0.05, h * 0.25], [-0.04, 0.0],
                        main[0]])  # fmt: skip
        cap[:-1] += np.array([[rng.uniform(-0.03, 0.03), rng.uniform(-0.05, 0.05)] for _ in cap[:-1]])
        main = np.vstack([catmull_rom(cap, 14), main])
    strokes = [main]
    if rng.random() < 0.35 and len(main) > 100:  # the pen lifted once
        k = rng.randrange(40, len(main) - 40)
        strokes = [main[:k], main[k + rng.randrange(3, 8) :]]
    end = strokes[-1][-1]
    if flourish and rng.random() < 0.65:
        kind = rng.choice(["under", "through", "tail", "back"])
        if kind == "under":
            pts = [end, (end[0] + rng.uniform(0.02, 0.1), -0.25), (end[0] * 0.5, -rng.uniform(0.3, 0.55)),
                   (-rng.uniform(0, 0.15), -rng.uniform(0.15, 0.35))]  # fmt: skip
            strokes[-1] = np.vstack([strokes[-1], catmull_rom(pts, 24)])
        elif kind == "through":
            pts = [(-0.05, rng.uniform(-0.1, 0.1)), (end[0] * 0.5, rng.uniform(-0.05, 0.15)),
                   (end[0] + 0.1, rng.uniform(0, 0.2))]  # fmt: skip
            strokes.append(catmull_rom(pts, 24))
        elif kind == "tail":
            pts = [end, (end[0] + rng.uniform(0.05, 0.15), end[1] + rng.uniform(0.1, 0.3)),
                   (end[0] + rng.uniform(0.15, 0.35), end[1] + rng.uniform(-0.1, 0.4))]  # fmt: skip
            strokes[-1] = np.vstack([strokes[-1], catmull_rom(pts, 16)])
        else:  # a long stroke back under the whole name
            pts = [end, (end[0] * 0.6, -rng.uniform(0.15, 0.35)), (-rng.uniform(0.05, 0.2), -rng.uniform(0.05, 0.3))]
            strokes[-1] = np.vstack([strokes[-1], catmull_rom(pts, 20)])
    if rng.random() < 0.35:  # a dot
        px, py = rng.uniform(0.2, 0.8) * end[0], rng.uniform(0.35, 0.65)
        strokes.append(np.array([[px, py], [px + 0.012, py + 0.006]]))
    return _slant(strokes, rng.uniform(-0.15, 0.55))


def scrawl_strokes(rng: random.Random) -> list[np.ndarray]:
    """A fast, uneven zigzag with rounded turns and maybe a closing line: the signature of someone who signs a lot."""
    n = rng.randint(4, 12)
    steps = np.array([rng.uniform(0.4, 1.6) for _ in range(n)])
    xs = np.cumsum(steps) / steps.sum()
    amp = rng.uniform(0.12, 0.45)
    drift = rng.uniform(-0.15, 0.15)
    ys = np.array([(1 if i % 2 else -1) * amp * rng.uniform(0.3, 1.0) + drift * xs[i] for i in range(n)])
    if rng.random() < 0.5:  # the first peak is a tall capital
        ys[1 if n > 1 else 0] = amp * rng.uniform(1.3, 2.0)
    strokes = [catmull_rom(np.column_stack([xs, ys]), rng.randint(6, 16))]
    if rng.random() < 0.6:
        y = rng.uniform(-amp, amp * 0.3)
        strokes.append(catmull_rom([(rng.uniform(-0.1, 0.2), y), (0.5, y + rng.uniform(-0.1, 0.1)),
                                    (rng.uniform(0.9, 1.2), y + rng.uniform(-0.15, 0.15))], 20))  # fmt: skip
    return _slant(strokes, rng.uniform(-0.1, 0.6))


def loop_strokes(rng: random.Random) -> list[np.ndarray]:
    """Two to four big overlapping loops in one movement, often with a long stroke through or under them."""
    points = []
    x = 0.0
    for _ in range(rng.randint(2, 4)):
        rx, ry, turn = rng.uniform(0.12, 0.3), rng.uniform(0.2, 0.5), rng.uniform(-0.6, 0.6)
        t = np.linspace(0, 2 * np.pi * rng.uniform(0.9, 1.3), 70)
        ex, ey = rx * np.cos(t), ry * np.sin(t)
        cos, sin = math.cos(turn), math.sin(turn)
        points.append(np.column_stack([x + ex * cos - ey * sin, ex * sin + ey * cos]))
        x += rx * rng.uniform(0.6, 1.4)
    strokes = [np.vstack(points)]
    if rng.random() < 0.75:
        y = rng.uniform(-0.4, 0.1)
        ends = [(-0.3, y + rng.uniform(-0.1, 0.1)), (x * 0.5, y), (x + 0.4, y + rng.uniform(-0.2, 0.3))]
        strokes.append(catmull_rom(ends, 24))
    return _slant(strokes, rng.uniform(-0.2, 0.4))


def render_strokes(strokes: list[np.ndarray], rng: random.Random, clean: bool = False, ss: int = 2) -> np.ndarray:
    """Strokes in unit coordinates to an alpha map BASE_WIDTH wide, with pen pressure (even when `clean`)."""
    allp = np.vstack(strokes)
    lo, span = allp.min(0), np.maximum(np.ptp(allp, 0), 1e-3)
    width = BASE_WIDTH * ss
    scale = width * 0.9 / span[0]
    height = int(np.clip(span[1] * scale / 0.85, width * 0.15, width * 1.1))
    scale = min(scale, height * 0.85 / span[1])
    offset = np.array([(width - span[0] * scale) / 2, (height - span[1] * scale) / 2])
    img = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(img)
    pen = rng.uniform(4, 15) * ss
    for stroke in strokes:
        pts = (stroke - lo) * scale + offset
        pts[:, 1] = height - pts[:, 1]
        n = len(pts)
        if clean:
            widths = np.full(n, pen * 0.7)
        else:
            profile = np.sin(np.linspace(0.15, np.pi - 0.15, n)) ** 0.5
            knots = [rng.uniform(-1, 1) for _ in range(6)]
            wobble = 1 + 0.3 * np.interp(np.arange(n), np.linspace(0, n - 1, 6), knots)
            widths = pen * (0.4 + 0.6 * profile) * wobble
        for i in range(n - 1):
            w = max(1.0, widths[i])
            draw.line([tuple(pts[i]), tuple(pts[i + 1])], fill=255, width=int(round(w)))
            r = w / 2
            draw.ellipse([pts[i][0] - r, pts[i][1] - r, pts[i][0] + r, pts[i][1] + r], fill=255)
    img = img.resize((width // ss, height // ss), Image.Resampling.LANCZOS)
    return np.asarray(img, np.float32) / 255.0


def script_alpha(rng: random.Random, text: str) -> np.ndarray | None:
    """`text` in a handwriting font, sheared and turned a little, maybe underlined; None without such fonts."""
    available = fonts.script_fonts()
    if not available:
        return None
    font = ImageFont.truetype(str(rng.choice(available)), rng.randint(140, 220))
    left, top, right, bottom = ImageDraw.Draw(Image.new("L", (8, 8))).textbbox((0, 0), text, font=font)
    pad = 80
    img = Image.new("L", (right - left + 2 * pad, bottom - top + 2 * pad), 0)
    draw = ImageDraw.Draw(img)
    weight = rng.choice([0, 0, 1, 2, 3])
    draw.text((pad - left, pad - top), text, font=font, fill=255, stroke_width=weight, stroke_fill=255)
    w, h = img.size
    if rng.random() < 0.45:  # an underline flourish
        y0 = pad + (bottom - top) * rng.uniform(0.8, 1.05)
        pts = catmull_rom([(pad * 0.5, y0 + rng.uniform(-10, 10)), (w * 0.5, y0 + rng.uniform(5, 30)),
                           (w - pad * 0.5, y0 - rng.uniform(10, 60))], 30)  # fmt: skip
        draw.line([tuple(p) for p in pts], fill=255, width=rng.randint(3, 9), joint="curve")
    shear = rng.uniform(-0.15, 0.3)
    img = img.transform((int(w + abs(shear) * h), h), Image.Transform.AFFINE,
                        (1, shear, -shear * h if shear > 0 else 0, 0, 1, 0), resample=Image.Resampling.BICUBIC)  # fmt: skip
    img = img.rotate(rng.uniform(-10, 10), resample=Image.Resampling.BICUBIC, expand=True)
    return np.asarray(img, np.float32) / 255.0


def _tight(alpha: np.ndarray, pad: int = 4) -> np.ndarray:
    ys, xs = np.nonzero(alpha > 0.02)
    if not len(ys):
        return alpha
    return alpha[max(ys.min() - pad, 0) : ys.max() + pad + 1, max(xs.min() - pad, 0) : xs.max() + pad + 1]


def make_signature(
    rng: random.Random, style: str, name: str, faint: bool = False, skips: bool = False
) -> np.ndarray:
    """A signature in `style` (see `GeneratorConfig.style_weights`) for a signer called `name`, as alpha."""
    clean = style == "esign"
    alpha: np.ndarray | None = None
    if style == "script_font" or (clean and rng.random() < 0.5):
        alpha = script_alpha(rng, signature_text(rng, name))
    elif style == "initials":
        words = [w for w in name.replace(",", " ").replace(".", " ").split() if w[:1].isalpha()]
        letters = "".join(w[0].upper() for w in words[: rng.randint(1, 3)]) or "A"
        alpha = script_alpha(rng, letters) if rng.random() < 0.5 else None
        if alpha is None:
            alpha = render_strokes(cursive_strokes(rng, rng.randint(1, 2), flourish=rng.random() < 0.7), rng)
    elif style == "scrawl":
        alpha = render_strokes(scrawl_strokes(rng), rng)
    elif style == "loops":
        alpha = render_strokes(loop_strokes(rng), rng)
    if alpha is None:  # cursive, an e-signature drawn as strokes, or no handwriting font installed
        alpha = render_strokes(cursive_strokes(rng, rng.randint(2, 10)), rng, clean=clean)
    return _tight(pen_texture(alpha, rng, clean=clean, faint=faint, skips=skips and not clean))
