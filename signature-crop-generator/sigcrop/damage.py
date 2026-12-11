"""How the page reached the pipeline: as rendered (digital), through a scanner (colour, grey, 1-bit), or as a phone
photo. Follows the contract generator's `to_scan` and `to_photo`, but on the signing block only, and every geometric
change is applied to the ink masks and the signing space too, so the crop and its label stay true.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

from sigcrop.config import GeneratorConfig
from sigcrop.ink import smooth_noise
from sigcrop.scene import Scene


@dataclass
class Damaged:
    image: np.ndarray  # (H, W, 3) uint8 RGB; a grey or 1-bit page has three equal channels
    space: tuple[float, float, float, float]
    target_ink: np.ndarray  # (H, W) float32, what of the target's signature is still visible
    other_ink: np.ndarray
    details: dict
    name_box: tuple[float, float, float, float] | None = None  # the target's printed name line, moved like the space


def _jpeg(rgb: np.ndarray, quality: int) -> np.ndarray:
    ok, encoded = cv2.imencode(".jpg", rgb[..., ::-1], [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return cv2.imdecode(encoded, cv2.IMREAD_COLOR)[..., ::-1] if ok else rgb


def _move_box(box: tuple[float, float, float, float], matrix: np.ndarray) -> tuple[float, float, float, float]:
    """The axis-aligned box round a box's four corners after a 3x3 transform."""
    x0, y0, x1, y1 = box
    moved = cv2.perspectiveTransform(np.float32([[[x0, y0], [x1, y0], [x1, y1], [x0, y1]]]), matrix)[0]
    return float(moved[:, 0].min()), float(moved[:, 1].min()), float(moved[:, 0].max()), float(moved[:, 1].max())


def _warp_all(scene: Scene, matrix: np.ndarray, size: tuple[int, int], fill: float) -> tuple:
    """Apply one 3x3 transform to the image, both ink masks and the signing space (as the box round its corners)."""
    w, h = size
    image = cv2.warpPerspective(scene.image, matrix, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                                borderValue=(fill, fill, fill))  # fmt: skip
    target = cv2.warpPerspective(scene.target_ink, matrix, (w, h), flags=cv2.INTER_LINEAR)
    other = cv2.warpPerspective(scene.other_ink, matrix, (w, h), flags=cv2.INTER_LINEAR)
    return image, target, other, _move_box(scene.space, matrix)


def _scan_matrix(rng: random.Random, w: int, h: int, scale: float) -> np.ndarray:
    m = cv2.getRotationMatrix2D((w / 2, h / 2), rng.uniform(-1.5, 1.5), scale * rng.uniform(0.985, 1.0))
    return np.vstack([m, [0, 0, 1]])


def _photo_matrix(rng: random.Random, w: int, h: int, scale: float) -> np.ndarray:
    """A mild perspective and turn: the block is a small part of a photographed page."""
    k = rng.uniform(0.0, 0.08)
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    jitter = np.float32([[rng.uniform(-k, k) * w, rng.uniform(-k, k) * h] for _ in range(4)]) * 0.5
    dst = (src + jitter) * scale
    m = cv2.getPerspectiveTransform(src, dst)
    turn = cv2.getRotationMatrix2D((w * scale / 2, h * scale / 2), rng.uniform(-4, 4), 1.0)
    return np.vstack([turn, [0, 0, 1]]) @ m


# The resolution each kind of page reaches the pipeline at, in dots per inch of paper. The scene is drawn finer and
# shrunk to it: a phone photo of a whole A4 page that is 1,300 to 3,000 pixels tall gives about 110 to 260 dpi.
EFFECTIVE_DPI = {"digital": (150, 300), "scan": (150, 300), "photo": (110, 260)}


def _scale(rng: random.Random, mode: str, dpi: int) -> float:
    low, high = EFFECTIVE_DPI["scan" if mode.startswith("scan") else mode]
    return min(1.0, rng.uniform(low, high) / dpi)


# 8 x 8 Bayer matrix: the order an ordered halftone turns its dots on in.
_BAYER = np.array(
    [[0, 32, 8, 40, 2, 34, 10, 42], [48, 16, 56, 24, 50, 18, 58, 26], [12, 44, 4, 36, 14, 46, 6, 38],
     [60, 28, 52, 20, 62, 30, 54, 22], [3, 35, 11, 43, 1, 33, 9, 41], [51, 19, 59, 27, 49, 17, 57, 25],
     [15, 47, 7, 39, 13, 45, 5, 37], [63, 31, 55, 23, 61, 29, 53, 21]], np.float32
)  # fmt: skip


def binarize(grey: np.ndarray, method: str, rng: random.Random) -> tuple[np.ndarray, dict]:
    """Where a black-and-white copier puts black, for a grey page (uint8). `threshold` cuts at one grey level;
    `diffusion` and `ordered` first stretch the page so paper is white and the darkest ink black, then turn the greys
    between into scattered dots (Floyd-Steinberg) or a regular dot grid (Bayer, one or two pixels per cell)."""
    if method == "threshold":
        level = rng.uniform(140, 195)
        return grey < level, {"bw": method, "bw_threshold": round(level, 1)}
    low, high = rng.uniform(20, 70), rng.uniform(185, 225)
    stretched = np.clip((grey.astype(np.float32) - low) * 255.0 / (high - low), 0, 255)
    if method == "diffusion":
        white = np.asarray(Image.fromarray(stretched.astype(np.uint8), "L").convert("1"))
        return ~white, {"bw": method, "bw_range": [round(low), round(high)]}
    cell = rng.choice([1, 1, 2])
    tile = np.kron((_BAYER + 0.5) * 255.0 / 64.0, np.ones((cell, cell), np.float32))
    reps = (-(-grey.shape[0] // tile.shape[0]), -(-grey.shape[1] // tile.shape[1]))
    levels = np.tile(tile, reps)[: grey.shape[0], : grey.shape[1]]
    return stretched < levels, {"bw": method, "bw_range": [round(low), round(high)], "bw_cell": cell}


def damage(scene: Scene, mode: str, rng: random.Random, cfg: GeneratorConfig | None = None) -> Damaged:
    cfg = cfg or GeneratorConfig()
    nrng = np.random.default_rng(rng.getrandbits(32))
    h, w = scene.image.shape[:2]
    paper = float(np.median(scene.image[:8].reshape(-1, 3).mean(1)))
    details: dict = {"mode": mode}

    if mode == "digital":
        image = scene.image.copy()
        target, other, space = scene.target_ink, scene.other_ink, scene.space
        scale = _scale(rng, mode, scene.dpi)
        matrix = np.diag([scale, scale, 1.0])
        if scale < 1.0:  # rendered at the pipeline's resolution
            size = (int(w * scale), int(h * scale))
            image, target, other, space = _warp_all(scene, matrix, size, paper)
        details["scale"] = round(scale, 3)
        out = np.clip(image, 0, 255).astype(np.uint8)
        return Damaged(out, space, target, other, details, _move_box(scene.name_box, matrix))

    if mode.startswith("scan"):
        scale = _scale(rng, mode, scene.dpi)
        size = (int(w * scale), int(h * scale))
        matrix = _scan_matrix(rng, w, h, scale)
        image, target, other, space = _warp_all(scene, matrix, size, paper)
        gray = mode != "scan_color"
        if gray:
            image = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)[..., None].repeat(3, axis=2)
            image *= rng.uniform(0.93, 1.0)
        else:
            image *= np.array([rng.uniform(0.95, 1.0), rng.uniform(0.94, 1.0), rng.uniform(0.88, 0.98)], np.float32)
        hh, ww = image.shape[:2]
        ramp = np.linspace(0, 1, ww if rng.random() < 0.5 else hh, dtype=np.float32)
        shade = 1 - rng.uniform(0, 0.08) * (ramp[None, :] if len(ramp) == ww else ramp[:, None])
        image *= shade[..., None]
        contrast, brightness = rng.uniform(0.85, 1.3), rng.uniform(-14, 14)
        image = (image - 128) * contrast + 128 + brightness
        if rng.random() < 0.6:
            image = cv2.GaussianBlur(image, (0, 0), rng.uniform(0.2, 0.8))
        noise = rng.uniform(1, 6)
        image += nrng.normal(0, noise, (hh, ww, 1) if gray else image.shape).astype(np.float32)
        specks = int(rng.uniform(0, 1.2e-4) * hh * ww)
        image[nrng.integers(0, hh, specks), nrng.integers(0, ww, specks)] = rng.uniform(0, 80)
        out = _jpeg(np.clip(image, 0, 255).astype(np.uint8), rng.randint(65, 92))
        details.update(scale=round(scale, 3), contrast=round(contrast, 2), noise=round(noise, 1))
        if mode == "scan_bw":  # the copier turns its own grey scan black and white: thin strokes break, greys dot
            method = rng.choices(list(cfg.bw_methods), weights=list(cfg.bw_methods.values()))[0]
            dark, how = binarize(cv2.cvtColor(out, cv2.COLOR_RGB2GRAY), method, rng)
            out = np.where(dark[..., None], 0, 255).astype(np.uint8).repeat(3, axis=2)
            target, other = target * dark, other * dark  # what of each signature is still black
            details.update(how)
        return Damaged(out, space, target, other, details, _move_box(scene.name_box, matrix))

    # photo
    scale = _scale(rng, mode, scene.dpi)
    matrix = _photo_matrix(rng, w, h, scale)
    size = (int(w * scale), int(h * scale))
    image, target, other, space = _warp_all(scene, matrix, size, paper)
    hh, ww = image.shape[:2]
    yy, xx = np.mgrid[0:hh, 0:ww].astype(np.float32)
    angle = rng.uniform(0, 2 * np.pi)
    linear = (xx / ww - 0.5) * np.cos(angle) + (yy / hh - 0.5) * np.sin(angle)
    light = 1 - rng.uniform(0.02, 0.18) * (linear + 0.5)
    light *= 0.88 + 0.12 * smooth_noise(nrng, hh, ww, 4)
    if rng.random() < 0.3:  # the shadow of the phone or a hand, soft, across part of the block
        edge = rng.uniform(0.2, 0.8)
        side = (xx / ww if rng.random() < 0.5 else yy / hh) - edge
        light *= 1 - rng.uniform(0.1, 0.35) * (1 / (1 + np.exp(-side * rng.uniform(8, 30))))
    image *= light[..., None]
    cast = np.array([1 + rng.uniform(-0.035, 0.035) for _ in range(3)], np.float32)
    image *= cast * rng.uniform(0.85, 1.02)  # white balance a little off, exposure often low
    if rng.random() < 0.25:  # hand shake
        k = rng.randint(3, 7)
        kernel = np.zeros((k, k), np.float32)
        kernel[k // 2, :] = 1 / k
        rot = cv2.getRotationMatrix2D((k / 2 - 0.5, k / 2 - 0.5), rng.uniform(0, 180), 1)
        kernel = cv2.warpAffine(kernel, rot, (k, k))
        image = cv2.filter2D(image, -1, kernel / max(kernel.sum(), 1e-6))
    else:
        image = cv2.GaussianBlur(image, (0, 0), rng.uniform(0.3, 1.0))
    if rng.random() < 0.2:  # out of focus
        image = cv2.GaussianBlur(image, (0, 0), rng.uniform(1.0, 1.8))
    image += nrng.normal(0, rng.uniform(1.5, 6), image.shape).astype(np.float32)
    out = _jpeg(np.clip(image, 0, 255).astype(np.uint8), rng.randint(60, 92))
    details.update(scale=round(scale, 3))
    return Damaged(out, space, target, other, details, _move_box(scene.name_box, matrix))
