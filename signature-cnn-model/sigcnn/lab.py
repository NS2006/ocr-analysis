"""The model's input: an RGB crop of a signing space as three Lab channels, letterboxed to INPUT_H x INPUT_W.

Channel 0, ink: lightness turned round so paper is 0 and the darkest ink 1, whatever the scanner's brightness.
Channels 1 and 2, colour: the a and b axes after a white balance that makes the paper neutral (a photo's colour cast
scales each RGB channel, so dividing by the paper's RGB takes it off dark ink and paper alike), scaled to about
[-2, 2]. Both are 0 when the crop has no colour (a grey or black-and-white scan, or only black ink): the model's
fusion then gives the colour stream no weight at all (`has_colour`).
"""

from __future__ import annotations

import cv2
import numpy as np

INPUT_H, INPUT_W = 128, 384  # a signing space is about three times as wide as it is tall

PAPER_PERCENTILE = 90  # lightness most of the crop reaches: the paper
DARKEST_PERCENTILE = 1  # the darkest ink, robust to a few black specks
MIN_INK_SPAN = 15.0  # Lab lightness units: a crop of blank paper is not stretched until its noise reads as ink
BACKGROUND_PERCENTILE = 75  # pixels at least this light give the paper's colour, for the white balance
CHROMA_SCALE = 40.0  # Lab colour units to the model's: a strong pen or stamp colour (40 to 80) lands near 1 to 2
CHROMA_CLIP = 2.0

# A crop has colour when enough of its ink is clearly coloured: blue or red pen, a coloured stamp, a meterai. Black
# pen on a colour scan stays below it, as does a grey scan's JPEG noise.
INK_LEVEL = 0.25  # the ink channel's value from which a pixel counts as ink
COLOUR_CHROMA = 12.0  # Lab colour units away from neutral, after the white balance
COLOUR_SHARE = 0.05  # share of the ink pixels that must be that colourful


def letterbox_size(height: int, width: int) -> tuple[int, int]:
    """The crop's size inside the input, proportions kept."""
    scale = min(INPUT_H / height, INPUT_W / width)
    return max(1, round(height * scale)), max(1, round(width * scale))


def to_input(rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """An (h, w, 3) uint8 RGB crop to the (3, INPUT_H, INPUT_W) float32 input, and whether it has colour.

    The crop is shrunk by area averaging (a faint stroke turns light grey instead of vanishing) and centred; the
    padding is 0 in every channel, which is paper."""
    if rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.dtype != np.uint8:
        raise ValueError(f"expected an (h, w, 3) uint8 RGB crop, got {rgb.shape} {rgb.dtype}")
    height, width = rgb.shape[:2]
    new_h, new_w = letterbox_size(height, width)
    shrink = new_h < height or new_w < width
    small = cv2.resize(rgb, (new_w, new_h), interpolation=cv2.INTER_AREA if shrink else cv2.INTER_LINEAR)
    rgbf = small.astype(np.float32) / 255.0
    brightness = rgbf.mean(axis=2)
    paper_rgb = np.median(rgbf[brightness >= np.percentile(brightness, BACKGROUND_PERCENTILE)], axis=0)
    balanced = np.clip(rgbf * (paper_rgb.mean() / np.maximum(paper_rgb, 1e-3)), 0.0, 1.0)
    lab = cv2.cvtColor(balanced, cv2.COLOR_RGB2LAB)  # L 0..100, a and b about -128..127, paper near a = b = 0
    lightness, chroma_a, chroma_b = lab[..., 0], lab[..., 1], lab[..., 2]

    paper = float(np.percentile(lightness, PAPER_PERCENTILE))
    darkest = float(np.percentile(lightness, DARKEST_PERCENTILE))
    ink = np.clip((paper - lightness) / max(paper - darkest, MIN_INK_SPAN), 0.0, 1.0)

    inked = ink > INK_LEVEL
    colourful = np.hypot(chroma_a, chroma_b)[inked] > COLOUR_CHROMA
    has_colour = bool(inked.any() and colourful.mean() >= COLOUR_SHARE)

    out = np.zeros((3, INPUT_H, INPUT_W), np.float32)
    top, left = (INPUT_H - new_h) // 2, (INPUT_W - new_w) // 2
    window = (slice(top, top + new_h), slice(left, left + new_w))
    out[0][window] = ink
    if has_colour:
        out[1][window] = np.clip(chroma_a / CHROMA_SCALE, -CHROMA_CLIP, CHROMA_CLIP)
        out[2][window] = np.clip(chroma_b / CHROMA_SCALE, -CHROMA_CLIP, CHROMA_CLIP)
    return out, has_colour
