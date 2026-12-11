"""A contact sheet of generated crops, to look at a run: python -m sigcrop.sheet data/crops --n 48

Each tile is a crop with a caption: signed or not, the side, the page mode and the crop kind.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

from PIL import Image, ImageDraw

from sigcrop import fonts

TILE_W, TILE_H, CAPTION = 384, 150, 34


def contact_sheet(folder: Path, n: int, columns: int, seed: int, only: str | None = None) -> Image.Image:
    records = [json.loads(line) for line in (folder / "manifest.jsonl").read_text(encoding="utf-8").splitlines() if line]
    if only:
        key, _, value = only.partition("=")
        records = [r for r in records if str(r.get(key)) == value]
    picked = random.Random(seed).sample(records, min(n, len(records)))
    rows = (len(picked) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * TILE_W, rows * (TILE_H + CAPTION)), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    pair = fonts.body_fonts()[0] if fonts.body_fonts() else None
    small = fonts.font(pair, 13)
    for k, r in enumerate(picked):
        x, y = (k % columns) * TILE_W, (k // columns) * (TILE_H + CAPTION)
        crop = Image.open(folder / r["file"]).convert("RGB")
        crop.thumbnail((TILE_W - 8, TILE_H - 4))
        sheet.paste(crop, (x + (TILE_W - crop.width) // 2, y + (TILE_H - crop.height) // 2))
        draw.rectangle([x + 2, y + 1, x + TILE_W - 3, y + TILE_H - 2], outline=(200, 200, 200))
        label = "SIGNED" if r["signed"] else "unsigned"
        colour = (0, 120, 0) if r["signed"] else (170, 0, 0)
        extra = [r["target"].get("style") or ""]
        if r["target"].get("space_mark", "none") != "none":
            extra.append(r["target"]["space_mark"])
        if r["target"].get("stamp"):
            extra.append(f"stamp {r['target']['stamp']}")
        if r["target"].get("meterai"):
            extra.append("meterai")
        if r["cut"]:
            extra.append("cut " + "/".join(r["cut"]))
        draw.text((x + 6, y + TILE_H + 1), f"{label}  {r['side']}  {r['mode']}  {r['crop']}", font=small, fill=colour)
        draw.text((x + 6, y + TILE_H + 17), "  ".join(e for e in extra if e), font=small, fill=(60, 60, 60))
    return sheet


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--n", type=int, default=48)
    parser.add_argument("--columns", type=int, default=4)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--only", help="key=value on the manifest's top level, e.g. crop=narrow or signed=0")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    out = args.out or args.folder / "sheet.png"
    contact_sheet(args.folder, args.n, args.columns, args.seed, args.only).save(out)
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
