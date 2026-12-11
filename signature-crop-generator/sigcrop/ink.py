"""Pen and stamp colours, and ink texture.

Marks are kept as an alpha map (0 paper, 1 full ink) plus a colour, and laid on the page by multiplying, as ink on
paper does: a blue pen over a red stamp comes out darker than either, never hidden behind it.
"""

from __future__ import annotations

import random

import cv2
import numpy as np

from sigcrop.config import GeneratorConfig

PEN = {
    "black": [(15, 15, 20), (30, 30, 38), (5, 5, 12), (45, 45, 50)],
    "blue": [(20, 40, 150), (25, 35, 110), (10, 60, 170), (35, 45, 125), (40, 75, 190), (15, 25, 80)],
    "other": [(95, 30, 125), (20, 95, 60), (150, 25, 35)],  # violet, green, red: rare, but pens come in them
}
PEN_WEIGHTS = {"black": 0.45, "blue": 0.5, "other": 0.05}
STAMP = [(40, 60, 170), (90, 40, 150), (170, 30, 45), (30, 90, 160), (125, 40, 135), (30, 115, 80), (55, 55, 60)]


def _jitter(rgb: tuple[int, int, int], rng: random.Random, amount: int = 12) -> tuple[int, int, int]:
    return tuple(int(np.clip(c + rng.randint(-amount, amount), 0, 255)) for c in rgb)  # type: ignore[return-value]


def _lab(rgb: tuple[int, int, int]) -> np.ndarray:
    pixel = np.array([[rgb]], np.float32) / 255.0
    return cv2.cvtColor(pixel, cv2.COLOR_RGB2LAB)[0, 0]


def delta_e(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """CIE76 colour difference: about 2 is just visible, 30 clearly another colour."""
    return float(np.linalg.norm(_lab(a) - _lab(b)))


def pick_pen(rng: random.Random) -> tuple[int, int, int]:
    family = rng.choices(list(PEN_WEIGHTS), weights=list(PEN_WEIGHTS.values()))[0]
    return _jitter(rng.choice(PEN[family]), rng)


def pick_stamp(rng: random.Random, pen: tuple[int, int, int] | None, cfg: GeneratorConfig) -> tuple[int, int, int]:
    """A stamp colour clearly unlike the pen's (owner 2026-12-10: in real contracts they always differ), unless
    `cfg.p_same_colour` asks for the same."""
    if pen is not None and rng.random() < cfg.p_same_colour:
        return _jitter(pen, rng, 8)
    for _ in range(100):
        colour = _jitter(rng.choice(STAMP), rng, 15)
        if pen is None or delta_e(colour, pen) >= cfg.stamp_pen_delta_e:
            return colour
    raise RuntimeError(f"no stamp colour {cfg.stamp_pen_delta_e} from pen {pen}")


def smooth_noise(nrng: np.random.Generator, h: int, w: int, cells: int = 8) -> np.ndarray:
    """Values in about [0, 1] that vary slowly across an (h, w) area."""
    gh, gw = max(2, int(cells * h / max(h, w)) + 1), max(2, int(cells * w / max(h, w)) + 1)
    return cv2.resize(nrng.random((gh, gw)).astype(np.float32), (w, h), interpolation=cv2.INTER_CUBIC)


def pen_texture(
    alpha: np.ndarray, rng: random.Random, clean: bool = False, faint: bool = False, skips: bool = False
) -> np.ndarray:
    """A drawn stroke's alpha made to look written: soft edges, uneven ink, a lighter hand, a skipping ballpoint."""
    nrng = np.random.default_rng(rng.getrandbits(32))
    a = alpha.astype(np.float32)
    if not clean:
        a = cv2.GaussianBlur(a, (0, 0), rng.uniform(0.4, 1.0))
        a *= np.clip(0.6 + 0.5 * smooth_noise(nrng, *a.shape, cells=rng.randint(6, 18)), 0, 1)
        a *= rng.uniform(0.8, 1.0)
    if skips:
        gaps = smooth_noise(nrng, *a.shape, cells=rng.randint(25, 60)) > rng.uniform(0.72, 0.88)
        a *= np.where(gaps, rng.uniform(0.0, 0.35), 1.0).astype(np.float32)
    if faint:
        a *= rng.uniform(0.3, 0.55)
    return np.clip(a, 0.0, 1.0)


def stamp_texture(alpha: np.ndarray, rng: random.Random) -> np.ndarray:
    """A rubber stamp's print: uneven pressure, spots where no ink took, a soft edge."""
    nrng = np.random.default_rng(rng.getrandbits(32))
    a = alpha.astype(np.float32)
    a *= np.clip(0.4 + 0.8 * smooth_noise(nrng, *a.shape, cells=rng.randint(4, 12)), 0, 1)
    a *= nrng.random(a.shape) > rng.uniform(0.02, 0.15)
    return np.clip(cv2.GaussianBlur(a, (0, 0), 0.8) * rng.uniform(0.6, 0.95), 0.0, 1.0)


def multiply(page: np.ndarray, alpha: np.ndarray, colour: tuple[int, int, int], x: int, y: int) -> None:
    """Lay an ink mark on `page` (H, W, 3 float32, 0..255) with its top-left at (x, y), clipped to the page."""
    h, w = alpha.shape
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, page.shape[1]), min(y + h, page.shape[0])
    if x0 >= x1 or y0 >= y1:
        return
    a = alpha[y0 - y : y1 - y, x0 - x : x1 - x, None]
    tint = np.asarray(colour, np.float32) / 255.0
    page[y0:y1, x0:x1] *= 1.0 - a + a * tint


def paste_into(mask: np.ndarray, alpha: np.ndarray, x: int, y: int) -> None:
    """Add an alpha map into a page-sized mask (to know later where a mark's ink is), clipped to the page."""
    h, w = alpha.shape
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, mask.shape[1]), min(y + h, mask.shape[0])
    if x0 < x1 and y0 < y1:
        np.maximum(mask[y0:y1, x0:x1], alpha[y0 - y : y1 - y, x0 - x : x1 - x], out=mask[y0:y1, x0:x1])
