"""Fonts: the contract generator's downloaded open fonts first, then the system's.

Handwriting fonts draw `script_font` signatures; body fonts the printed text around the signing space.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

ROOT = Path(__file__).resolve().parents[2]  # contract-ocr
FONT_DIRS = [
    Path(os.environ["SIGCROP_FONT_DIR"]) if os.environ.get("SIGCROP_FONT_DIR") else None,
    ROOT / "contract-pdf-generator" / "fonts",
    Path("C:/Windows/Fonts"),
    Path.home() / "AppData/Local/Microsoft/Windows/Fonts",
    Path("/usr/share/fonts"),
    Path("/Library/Fonts"),
]
SCRIPT_FONT_NAMES = [
    "GreatVibes-Regular.ttf", "Allura-Regular.ttf", "AlexBrush-Regular.ttf", "Sacramento-Regular.ttf",
    "MrDafoe-Regular.ttf", "HerrVonMuellerhoff-Regular.ttf", "HomemadeApple-Regular.ttf", "Yellowtail-Regular.ttf",
    "MonsieurLaDoulaise-Regular.ttf", "LaBelleAurore.ttf", "Meddon.ttf", "DancingScript[wght].ttf",
    "Qwigley-Regular.ttf", "MissFajardose-Regular.ttf", "RougeScript-Regular.ttf",
]  # fmt: skip
BODY_FONT_PAIRS = [  # (regular, bold)
    ("Tinos-Regular.ttf", "Tinos-Bold.ttf"), ("Carlito-Regular.ttf", "Carlito-Bold.ttf"),
    ("Caladea-Regular.ttf", "Caladea-Bold.ttf"), ("Lato-Regular.ttf", "Lato-Bold.ttf"),
    ("PT_Sans-Web-Regular.ttf", "PT_Sans-Web-Bold.ttf"), ("PT_Serif-Web-Regular.ttf", "PT_Serif-Web-Bold.ttf"),
    ("arial.ttf", "arialbd.ttf"), ("times.ttf", "timesbd.ttf"), ("calibri.ttf", "calibrib.ttf"),
    ("tahoma.ttf", "tahomabd.ttf"), ("verdana.ttf", "verdanab.ttf"), ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
]  # fmt: skip


@lru_cache(maxsize=1)
def _index() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for folder in FONT_DIRS:
        if folder is not None and folder.is_dir():
            for path in folder.rglob("*.ttf"):
                found.setdefault(path.name.lower(), path)
    return found


@lru_cache(maxsize=1)
def script_fonts() -> tuple[Path, ...]:
    index = _index()
    return tuple(index[name.lower()] for name in SCRIPT_FONT_NAMES if name.lower() in index)


@lru_cache(maxsize=1)
def body_fonts() -> tuple[tuple[Path, Path], ...]:
    index = _index()
    return tuple(
        (index[r.lower()], index[b.lower()]) for r, b in BODY_FONT_PAIRS if r.lower() in index and b.lower() in index
    )


@lru_cache(maxsize=512)
def truetype(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def font(pair: tuple[Path, Path] | None, size_px: float, bold: bool = False) -> ImageFont.ImageFont:
    """A body font at `size_px`; Pillow's own font when no TrueType font is installed."""
    size = max(6, int(round(size_px)))
    if pair is None:
        return ImageFont.load_default(size=size)
    return truetype(str(pair[1] if bold else pair[0]), size)
