"""A signing block as it sits on a contract's last page: closing text, two parties' columns (headings, the space they
sign in, printed name, title), and the marks in them. One column is the target the crop is about; the other is its
neighbour, whose ink a careless crop may catch.

Everything is drawn in pixels at the scene's `dpi`; layout lengths are drawn in points and centimetres like a page.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw

from sigcrop import fonts, text
from sigcrop.config import CM, GeneratorConfig
from sigcrop.ink import multiply, paste_into, pick_pen, pick_stamp
from sigcrop.marks import make_meterai, make_stamp
from sigcrop.signature import make_signature


def _weighted(rng: random.Random, weights: dict[str, float]) -> str:
    return rng.choices(list(weights), weights=list(weights.values()))[0]


@dataclass
class Party:
    side: str  # vendor | employee
    signed: bool
    name: str
    style: str | None = None
    pen: tuple[int, int, int] | None = None
    faint: bool = False
    skips: bool = False
    esign_caption: bool = False
    stamp: str | None = None  # round | oval | rect
    stamp_colour: tuple[int, int, int] | None = None
    stamp_under: bool = False
    meterai: bool = False
    over_meterai: bool = False
    space_mark: str = "none"  # printed line in the signing space: none, dotted_line, dots_in_brackets, signing_line

    def record(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in vars(self).items() if k != "name"}


def sample_party(rng: random.Random, cfg: GeneratorConfig, side: str, target: bool, mode: str) -> Party:
    signed = rng.random() < (cfg.p_signed[side] if target else cfg.p_neighbour_signed)
    party = Party(side=side, signed=signed, name=text.person(rng))
    if signed:
        party.style = _weighted(rng, cfg.style_weights)
        party.pen = pick_pen(rng)
        party.faint = mode != "scan_bw" and rng.random() < cfg.p_faint  # a faint stroke would vanish in 1-bit
        party.skips = rng.random() < cfg.p_skips
        party.esign_caption = party.style == "esign" and rng.random() < cfg.p_esign_caption
    party.space_mark = _weighted(rng, cfg.space_marks)
    if rng.random() < cfg.p_stamp[side]:
        party.stamp = _weighted(rng, cfg.stamp_shapes)
        party.stamp_colour = pick_stamp(rng, party.pen, cfg)
        party.stamp_under = signed and rng.random() < cfg.p_stamp_under
    if rng.random() < cfg.p_meterai[side]:
        party.meterai = True
        party.over_meterai = signed and rng.random() < cfg.p_signature_over_meterai
    return party


@dataclass
class Scene:
    image: np.ndarray  # (H, W, 3) float32 0..255, before any damage
    space: tuple[float, float, float, float]  # the target's signing space, pixels: heading's bottom to name's bottom
    target_ink: np.ndarray  # (H, W) float32: where the target's signature is (zeros when unsigned)
    other_ink: np.ndarray  # the neighbour's signature
    target: Party
    other: Party
    dpi: int
    layout: dict = field(default_factory=dict)
    name_box: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)  # the target's printed name line


@dataclass
class _Column:
    x0: float
    x1: float
    heading_bottom: float = 0.0
    name_top: float = 0.0
    name_bottom: float = 0.0
    name_cx: float = 0.0
    name_w: float = 0.0


def build_scene(rng: random.Random, cfg: GeneratorConfig, mode: str) -> Scene:
    dpi = rng.randint(*cfg.dpi)
    px = dpi / 72  # pixels per point
    pair = rng.choice(fonts.body_fonts()) if fonts.body_fonts() else None
    size = rng.uniform(*cfg.font_pt) * px
    lead = size * rng.uniform(1.2, 1.45)
    regular, bold = fonts.font(pair, size), fonts.font(pair, size, bold=True)
    ink_rgb = tuple(rng.randint(10, 55) for _ in range(3))

    margin, col_w, gap = rng.uniform(15, 40) * px, rng.uniform(180, 280) * px, rng.uniform(10, 70) * px
    width = int(2 * margin + 2 * col_w + gap)
    target_left = rng.random() < 0.5
    target_side = "vendor" if rng.random() < cfg.p_vendor else "employee"
    other_side = "employee" if target_side == "vendor" else "vendor"
    target = sample_party(rng, cfg, target_side, True, mode)
    other = sample_party(rng, cfg, other_side, False, mode)
    company, acronym, city = text.company(rng)
    columns = [_Column(margin, margin + col_w), _Column(margin + col_w + gap, width - margin)]
    parties = [target, other] if target_left else [other, target]
    centred = rng.random() < 0.7
    inset = 0.0 if centred else rng.uniform(0, 0.8 * CM) * px

    # Vertical plan: closing text, a date, headings, the space, the name, a title.
    y = rng.uniform(8, 25) * px
    lines: list[tuple[float, float, str, object]] = []  # x, y, text, font
    if rng.random() < cfg.p_closing_text:
        for sentence in rng.sample(text.CLOSING, rng.randint(1, 3)):
            while regular.getlength(sentence) > width - 2 * margin and " " in sentence:
                sentence = sentence.rsplit(" ", 1)[0]
            lines.append((margin, y, sentence, regular))
            y += lead
        y += lead * rng.uniform(0.3, 1.2)
    if rng.random() < cfg.p_date_line:
        date = text.date_line(rng)
        col = columns[rng.choice([0, 1])]
        lines.append((col.x0 + (col.x1 - col.x0 - regular.getlength(date)) * rng.choice([0.0, 0.5, 1.0]), y, date, regular))
        y += lead * rng.uniform(1.0, 1.8)
    heads = [text.headings(rng, p.side, company) for p in parties]
    heading_bold = rng.random() < 0.6
    for col, rows in zip(columns, heads):
        for i, row in enumerate(rows):
            f = bold if heading_bold and (row.isupper() or i == len(rows) - 1) else regular
            lines.append((_x(col, f.getlength(row), centred, inset), y + i * lead, row, f))
        col.heading_bottom = y + len(rows) * lead
    top = y + max(len(r) for r in heads) * lead
    space_h = rng.uniform(*cfg.space_height_cm) * CM * px
    name_y = top + space_h
    name_bold, underline = rng.random() < 0.7, rng.random() < cfg.p_name_underline
    brackets, signing_line = rng.random() < cfg.p_name_brackets, rng.random() < cfg.p_signing_line
    titles = rng.random() < cfg.p_title
    rules: list[tuple[float, float, float, float, bool]] = []  # x0, y, x1, width, dotted
    for col, party in zip(columns, parties):
        shown = f"( {party.name} )" if brackets else party.name
        f = bold if name_bold else regular
        w = f.getlength(shown)
        x = _x(col, w, centred, inset)
        lines.append((x, name_y, shown, f))
        col.name_top, col.name_bottom, col.name_cx, col.name_w = name_y, name_y + size * 1.15, x + w / 2, w
        if underline:
            rules.append((x, name_y + size * 1.15, x + w, max(1.0, 0.6 * px), False))
        if signing_line or party.space_mark == "signing_line":
            rules.append((x - 0.3 * CM * px, name_y - 2 * px, x + w + 0.3 * CM * px, max(1.0, 0.5 * px), False))
        if party.space_mark == "dotted_line":
            half = rng.uniform(1.5, 2.5) * CM * px
            rules.append((col.name_cx - half, name_y - 4 * px, col.name_cx + half, max(1.0, 0.6 * px), True))
        if party.space_mark == "dots_in_brackets":
            dots = "( " + "." * rng.randint(25, 45) + " )"
            lines.append((_x(col, regular.getlength(dots), centred, inset), name_y - lead * 1.1, dots, regular))
        if titles:
            title = text.title(rng, party.side)
            lines.append((_x(col, regular.getlength(title), centred, inset), name_y + lead, title, regular))
    height = int(name_y + lead * (2 if titles else 1) + rng.uniform(10, 30) * px)

    paper = np.array([rng.uniform(244, 255)] * 3, np.float32) * [rng.uniform(0.98, 1.0), rng.uniform(0.98, 1.0), 1.0]
    canvas = Image.new("RGB", (width, height), tuple(int(v) for v in paper))
    draw = ImageDraw.Draw(canvas)
    for x, y0, s, f in lines:
        draw.text((x, y0), s, font=f, fill=ink_rgb)
    for x0, y0, x1, lw, dotted in rules:
        if dotted:
            step = 3 * lw
            for xs in np.arange(x0, x1, 2 * step):
                draw.line([(xs, y0), (min(xs + step, x1), y0)], fill=ink_rgb, width=int(round(lw)))
        else:
            draw.line([(x0, y0), (x1, y0)], fill=ink_rgb, width=int(round(lw)))

    image = np.asarray(canvas, np.float32).copy()
    target_ink = np.zeros(image.shape[:2], np.float32)
    other_ink = np.zeros(image.shape[:2], np.float32)
    captions: list[tuple[float, float, str]] = []
    for col, party in zip(columns, parties):
        mask = target_ink if party is target else other_ink
        caption = _mark_party(rng, cfg, image, mask, col, party, top, space_h, px, company, acronym, city)
        if caption:
            captions.append(caption)
    if captions:  # an e-signature tool's caption, small and grey, under the signature
        canvas = Image.fromarray(np.clip(image, 0, 255).astype(np.uint8))
        draw = ImageDraw.Draw(canvas)
        small = fonts.font(pair, 6 * px)
        for cx, y0, s in captions:
            draw.text((cx - small.getlength(s) / 2, y0), s, font=small, fill=(90, 90, 90))
        image = np.asarray(canvas, np.float32).copy()

    col = columns[0] if target_left else columns[1]
    half = max(1.25 * col.name_w, 0.25 * (col.x1 - col.x0))  # the pipeline's area: 2.5 name widths, centred
    space = (max(col.x0, col.name_cx - half), col.heading_bottom, min(col.x1, col.name_cx + half), col.name_bottom)
    layout = {"dpi": dpi, "font_px": round(size, 1), "space_h_px": round(space_h, 1), "target_left": target_left,
              "centred": centred, "brackets": brackets, "underline": underline, "signing_line": signing_line}  # fmt: skip
    name_box = (col.name_cx - col.name_w / 2, col.name_top, col.name_cx + col.name_w / 2, col.name_bottom)
    return Scene(image, space, target_ink, other_ink, target, other, dpi, layout, name_box)


def _x(col: _Column, w: float, centred: bool, inset: float) -> float:
    return col.x0 + (col.x1 - col.x0 - w) / 2 if centred else col.x0 + inset


def _mark_party(
    rng: random.Random,
    cfg: GeneratorConfig,
    image: np.ndarray,
    ink_mask: np.ndarray,
    col: _Column,
    party: Party,
    top: float,
    space_h: float,
    px: float,
    company: str,
    acronym: str,
    city: str,
) -> tuple[float, float, str] | None:
    """Meterai, stamp and signature in one column's space, in the order they reach the paper. Returns an e-signature
    caption to print, if any."""
    cm = CM * px
    bottom = col.name_top
    centre_x = col.name_cx + rng.uniform(-0.6, 0.6) * cm
    meterai_box = None
    if party.meterai:
        sticker = make_meterai(rng)
        mw = rng.uniform(2.2, 2.9) * cm
        mh = mw * sticker.shape[0] / sticker.shape[1]
        mx = col.name_cx - mw / 2 - rng.uniform(0.3, 1.3) * cm
        my = bottom - mh - rng.uniform(0.05, 0.4) * max(0.0, space_h - mh)
        _paste_rgba(image, sticker, mx, my, mw, mh)
        meterai_box = (mx, my, mx + mw, my + mh)
        if party.signed and not party.over_meterai:
            centre_x = mx + mw + rng.uniform(0.8, 2.0) * cm  # signed beside the meterai, not on it

    signature = None
    if party.signed:
        alpha = make_signature(rng, party.style or "cursive", party.name, party.faint, party.skips)
        sw = rng.uniform(*cfg.signature_width_cm) * cm
        sh = sw * alpha.shape[0] / alpha.shape[1]
        if sh > space_h * 1.3:
            sh, sw = space_h * 1.3, space_h * 1.3 * alpha.shape[1] / alpha.shape[0]
        y0 = top + rng.uniform(0, max(0.0, space_h - sh))
        if rng.random() < cfg.p_signature_over_name:
            y0 += sh * rng.uniform(0.15, 0.5)
        elif rng.random() < cfg.p_signature_above_space:
            y0 -= sh * rng.uniform(0.15, 0.45)
        if meterai_box is not None and party.over_meterai:
            centre_x = (meterai_box[0] + meterai_box[2]) / 2 + rng.uniform(-0.5, 1.5) * cm
        signature = (_resize(alpha, sw, sh), int(centre_x - sw / 2), int(y0))

    stamp = None
    if party.stamp:
        alpha = make_stamp(rng, party.stamp, company, acronym, city)
        d = rng.uniform(*cfg.stamp_size_cm) * cm
        cx = centre_x - rng.uniform(0.3, 1.2) * cm
        cy = top + space_h / 2 + rng.uniform(-0.45, 0.45) * cm
        stamp = (_resize(alpha, d, d), int(cx - d / 2), int(cy - d / 2))

    if stamp and party.stamp_under:
        multiply(image, stamp[0], party.stamp_colour, stamp[1], stamp[2])
    if signature:
        multiply(image, signature[0], party.pen, signature[1], signature[2])
        paste_into(ink_mask, signature[0], signature[1], signature[2])
    if stamp and not party.stamp_under:
        multiply(image, stamp[0], party.stamp_colour, stamp[1], stamp[2])
    if signature and party.esign_caption:
        alpha, x, y = signature
        caption = rng.choice(["Ditandatangani secara elektronik", "Digitally signed", "Signed electronically"])
        return (x + alpha.shape[1] / 2, min(y + alpha.shape[0] + 2 * px, bottom - 8 * px), caption)
    return None


def _resize(alpha: np.ndarray, w: float, h: float) -> np.ndarray:
    import cv2

    w, h = max(2, int(round(w))), max(2, int(round(h)))
    shrink = w < alpha.shape[1]
    return cv2.resize(alpha, (w, h), interpolation=cv2.INTER_AREA if shrink else cv2.INTER_LINEAR)


def _paste_rgba(image: np.ndarray, rgba: np.ndarray, x: float, y: float, w: float, h: float) -> None:
    import cv2

    patch = cv2.resize(rgba, (max(2, int(w)), max(2, int(h))), interpolation=cv2.INTER_AREA).astype(np.float32)
    a = patch[..., 3:] / 255.0
    x, y = int(x), int(y)
    ph, pw = patch.shape[:2]
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + pw, image.shape[1]), min(y + ph, image.shape[0])
    if x0 < x1 and y0 < y1:
        region = (slice(y0, y1), slice(x0, x1))
        sub = (slice(y0 - y, y1 - y), slice(x0 - x, x1 - x))
        image[region] = image[region] * (1 - a[sub]) + patch[sub][..., :3] * a[sub]
