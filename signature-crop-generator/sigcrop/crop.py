"""The crop: where the pipeline would cut the signing space out of the page, and the ways it goes wrong.

The ideal crop is the one the pipeline sends to Claude (`_signature_crop`): the signing space (from the line above it
to the bottom of the printed name, 2.5 name widths wide) plus 10% on each side, 30% above and 5% below. The other
kinds mimic a misplaced anchor: the title taken for the name (the crop drops and cuts the signature's top), a heading
taken too high, a column bound cut short, a stamp's lettering taken for a word. `above_name` is a crop that stops just
above the printed name, so the name's text is not in it (a signature written over the name keeps only its upper part).
"""

from __future__ import annotations

import random
from dataclasses import dataclass

import numpy as np

from sigcrop.config import GeneratorConfig


@dataclass(frozen=True)
class Crop:
    box: tuple[int, int, int, int]  # x0, y0, x1, y1 in the damaged page's pixels
    kind: str
    visible_ink: float  # share of the target's signature inside the box (0 when unsigned)
    neighbour_ink: float  # share of the other party's signature inside the box
    cut: tuple[str, ...]  # sides of the box that pass through the target's signature


def ideal(space: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = space
    w, h = x1 - x0, y1 - y0
    return x0 - 0.1 * w, y0 - 0.3 * h, x1 + 0.1 * w, y1 + 0.05 * h


def propose(
    rng: random.Random, kind: str, space: tuple[float, float, float, float], name_top: float | None = None
) -> tuple[float, ...]:
    """A box of `kind` (see `GeneratorConfig.crop_kinds`) around the signing space. `above_name` needs `name_top`, the
    top of the printed name line (the box round it after the damage's warp, so all of the name lies below it)."""
    x0, y0, x1, y1 = ideal(space)
    w, h = x1 - x0, y1 - y0

    def nudge(a: float) -> tuple[float, float, float, float]:
        return (rng.uniform(-a, a) * w, rng.uniform(-a, a) * h, rng.uniform(-a, a) * w, rng.uniform(-a, a) * h)

    small = nudge(0.05)
    x0, y0, x1, y1 = x0 + small[0], y0 + small[1], x1 + small[2], y1 + small[3]
    if kind == "jitter":
        d = nudge(0.22)
        x0, y0, x1, y1 = x0 + d[0], y0 + d[1], x1 + d[2], y1 + d[3]
    elif kind == "shift_down":
        dy = rng.uniform(0.25, 0.7) * h
        y0, y1 = y0 + dy, y1 + dy
    elif kind == "shift_up":
        dy = rng.uniform(0.25, 0.6) * h
        y0, y1 = y0 - dy, y1 - dy
    elif kind == "narrow":
        cut = rng.uniform(0.25, 0.6) * w
        if rng.random() < 0.5:
            x0 += cut
        else:
            x1 -= cut
        if rng.random() < 0.3:  # both sides, less each
            x0 += cut * 0.3
    elif kind == "short":
        keep = rng.uniform(0.25, 0.5) * h
        start = y0 + rng.uniform(0, h - keep)
        y0, y1 = start, start + keep
    elif kind == "wide":
        x0 -= rng.uniform(0.3, 1.2) * w
        x1 += rng.uniform(0.3, 1.2) * w
    elif kind == "tall":
        y0 -= rng.uniform(0.4, 1.4) * h
        y1 += rng.uniform(0.3, 1.0) * h
    elif kind == "above_name":
        if name_top is None:
            raise ValueError("above_name needs the printed name's top")
        y0 += rng.uniform(-0.1, 0.1) * h
        y1 = name_top - rng.uniform(0.0, 0.06) * h  # a small gap at most: a dotted or signing line may stay in
    return x0, y0, x1, y1


def _share(mask: np.ndarray, box: tuple[int, int, int, int]) -> float:
    total = float(mask.sum())
    if total <= 0:
        return 0.0
    x0, y0, x1, y1 = box
    return float(mask[y0:y1, x0:x1].sum()) / total


def _cut_sides(mask: np.ndarray, box: tuple[int, int, int, int]) -> tuple[str, ...]:
    """Sides of `box` with signature ink just outside them."""
    if mask.sum() <= 0:
        return ()
    x0, y0, x1, y1 = box
    h, w = mask.shape
    band = 3
    sides = {
        "left": mask[y0:y1, max(0, x0 - band) : x0],
        "right": mask[y0:y1, x1 : min(w, x1 + band)],
        "top": mask[max(0, y0 - band) : y0, x0:x1],
        "bottom": mask[y1 : min(h, y1 + band), x0:x1],
    }
    return tuple(side for side, strip in sides.items() if strip.size and float(strip.max()) > 0.3)


def _clip(box: tuple[float, ...], shape: tuple[int, ...]) -> tuple[int, int, int, int] | None:
    h, w = shape[:2]
    x0, y0, x1, y1 = (int(round(v)) for v in box)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
    if x1 - x0 < 16 or y1 - y0 < 12:
        return None
    return x0, y0, x1, y1


def choose(
    rng: random.Random,
    cfg: GeneratorConfig,
    space: tuple[float, float, float, float],
    target_ink: np.ndarray,
    other_ink: np.ndarray,
    signed: bool,
    name_top: float | None = None,
) -> Crop | None:
    """A crop whose label still holds: a signed crop shows at least `min_visible_ink` of the signature, and any crop
    at most `max_neighbour_ink` of the other party's. None when no box of any kind does (the sample is redrawn).
    After `crop_tries` boxes of the drawn kind fail, `fallback_kind` is tried, unless it is None."""
    first = rng.choices(list(cfg.crop_kinds), weights=list(cfg.crop_kinds.values()))[0]
    kinds = [first] * cfg.crop_tries + ([cfg.fallback_kind] * cfg.crop_tries if cfg.fallback_kind else [])
    for kind in kinds:
        if kind == "above_name" and name_top is None:
            continue
        box = _clip(propose(rng, kind, space, name_top), target_ink.shape)
        if box is None:
            continue
        visible = _share(target_ink, box) if signed else 0.0
        neighbour = _share(other_ink, box)
        if signed and visible < cfg.min_visible_ink:
            continue
        if neighbour > cfg.max_neighbour_ink:
            continue
        return Crop(box, kind, round(visible, 3), round(neighbour, 3), _cut_sides(target_ink, box) if signed else ())
    return None
