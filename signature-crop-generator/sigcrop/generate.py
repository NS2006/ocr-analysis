"""Make labelled signature crops: python -m sigcrop.generate --count 1000 --out data/crops

Each sample is a signing block drawn, damaged as a digital page, scan or photo, then cut as the pipeline would cut it,
often badly. Sample i draws from seed (base seed, i) only, so a run gives the same crops with any number of workers.
Writes `<out>/images/<id>.png`, `<out>/labels.csv` (id, file, signed, split) and `<out>/manifest.jsonl` (everything
that was drawn, for slicing results by style, mode, crop kind and so on).
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from pathlib import Path

import cv2
import numpy as np

from sigcrop import fonts
from sigcrop.config import GeneratorConfig
from sigcrop.crop import Crop, choose
from sigcrop.damage import Damaged, damage
from sigcrop.scene import build_scene

SPLITS = (("train", 0.8), ("val", 0.1), ("test", 0.1))
MAX_REDRAWS = 20
# A signed crop's strokes must stand this many grey levels below the paper (median of the crop) after the damage; a
# signature washed out further could not be called signed by anyone, so the sample is redrawn.
MIN_INK_CONTRAST = 30.0


def ink_contrast(image: np.ndarray, ink: np.ndarray) -> float:
    """Paper grey minus the mean grey of the strokes' cores, in `image` (a crop) and its ink mask."""
    if ink.max() <= 0:
        return 0.0
    grey = image.astype(np.float32).mean(axis=2)
    core = ink > 0.5 * ink.max()
    return float(np.median(grey) - grey[core].mean())


def sample_seed(base: int, index: int) -> int:
    return (base * 1_000_003 + index) & 0xFFFFFFFF


def split_of(seed: int) -> str:
    u = random.Random(seed ^ 0x5EED).random()
    edge = 0.0
    for name, share in SPLITS:
        edge += share
        if u < edge:
            return name
    return SPLITS[-1][0]


def make_sample(seed: int, cfg: GeneratorConfig) -> tuple[np.ndarray, dict]:
    """One crop (RGB uint8) and its record. Redraws a sample whose signature did not survive the damage or whose crop
    could not keep its label."""
    rng = random.Random(seed)
    for attempt in range(MAX_REDRAWS):
        mode = rng.choices(list(cfg.mode_weights), weights=list(cfg.mode_weights.values()))[0]
        scene = build_scene(rng, cfg, mode)
        page: Damaged = damage(scene, mode, rng, cfg)
        signed = scene.target.signed
        if signed and float(page.target_ink.sum()) < 0.2 * float(scene.target_ink.sum()):
            continue  # the 1-bit threshold erased the signature: no one could call it signed
        name_top = page.name_box[1] if page.name_box else None
        crop: Crop | None = choose(rng, cfg, page.space, page.target_ink, page.other_ink, signed, name_top)
        if crop is None:
            continue
        x0, y0, x1, y1 = crop.box
        image = page.image[y0:y1, x0:x1]
        contrast = ink_contrast(image, page.target_ink[y0:y1, x0:x1]) if signed else None
        if contrast is not None and contrast < MIN_INK_CONTRAST:
            continue
        longest = max(image.shape[:2])
        if longest > cfg.max_side_px:
            f = cfg.max_side_px / longest
            image = cv2.resize(image, (max(1, int(image.shape[1] * f)), max(1, int(image.shape[0] * f))),
                               interpolation=cv2.INTER_AREA)  # fmt: skip
        record = {
            "signed": int(signed),
            "side": scene.target.side,
            "mode": mode,
            "crop": crop.kind,
            "visible_ink": crop.visible_ink,
            "neighbour_ink": crop.neighbour_ink,
            "ink_contrast": None if contrast is None else round(contrast, 1),
            "cut": list(crop.cut),
            "target": scene.target.record(),
            "neighbour": scene.other.record(),
            "layout": scene.layout,
            "damage": page.details,
            "size": [int(image.shape[1]), int(image.shape[0])],
            "redraws": attempt,
        }
        return np.ascontiguousarray(image), record
    raise RuntimeError(f"seed {seed}: no usable sample in {MAX_REDRAWS} draws")


def _work(args: tuple[int, int, str, dict]) -> dict:
    index, base, out, overrides = args
    cfg = GeneratorConfig(**overrides)
    seed = sample_seed(base, index)
    image, record = make_sample(seed, cfg)
    sample_id = f"{index:07d}"
    path = Path(out) / "images" / f"{sample_id}.png"
    ok, encoded = cv2.imencode(".png", image[..., ::-1])
    if not ok:
        raise RuntimeError(f"could not encode {sample_id}")
    path.write_bytes(encoded.tobytes())
    return {"id": sample_id, "file": f"images/{sample_id}.png", "seed": seed, "split": split_of(seed), **record}


def generate(out: Path, count: int, base_seed: int, workers: int, start: int = 0, overrides: dict | None = None) -> list[dict]:
    (out / "images").mkdir(parents=True, exist_ok=True)
    jobs = [(i, base_seed, str(out), overrides or {}) for i in range(start, start + count)]
    records: list[dict] = []
    began = time.time()
    if workers <= 1:
        results = map(_work, jobs)
        for done, record in enumerate(results, 1):
            records.append(record)
            _progress(done, count, began)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for done, record in enumerate(pool.map(_work, jobs, chunksize=8), 1):
                records.append(record)
                _progress(done, count, began)
    records.sort(key=lambda r: r["id"])
    _write(out, records, append=start > 0)
    return records


def _progress(done: int, total: int, began: float) -> None:
    if done == total or done % max(1, total // 20) == 0:
        rate = done / max(time.time() - began, 1e-6)
        print(f"  {done}/{total}  {rate:.1f}/s", flush=True)


def _write(out: Path, records: list[dict], append: bool) -> None:
    mode = "a" if append else "w"
    with open(out / "manifest.jsonl", mode, encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    labels = out / "labels.csv"
    fresh = not append or not labels.exists()
    with open(labels, mode if not fresh else "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if fresh:
            writer.writerow(["id", "file", "signed", "split", "side", "mode", "crop"])
        for r in records:
            writer.writerow([r["id"], r["file"], r["signed"], r["split"], r["side"], r["mode"], r["crop"]])


def summary(records: list[dict]) -> str:
    def count(key: str) -> str:
        values: dict[str, int] = {}
        for r in records:
            values[str(r[key])] = values.get(str(r[key]), 0) + 1
        return ", ".join(f"{k} {v}" for k, v in sorted(values.items()))

    styles: dict[str, int] = {}
    for r in records:
        style = r["target"]["style"] or "unsigned"
        styles[style] = styles.get(style, 0) + 1
    lines = [
        f"{len(records)} crops",
        f"  signed: {count('signed')}",
        f"  side: {count('side')}",
        f"  mode: {count('mode')}",
        f"  crop: {count('crop')}",
        f"  style: {', '.join(f'{k} {v}' for k, v in sorted(styles.items()))}",
        f"  split: {count('split')}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("data/crops"))
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--start", type=int, default=0, help="first sample index, to add to an earlier run")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--p-signed", type=float, help="share of signed targets (both sides)")
    parser.add_argument("--p-same-colour", type=float, help="share of stamps in the pen's own colour (default 0)")
    parser.add_argument("--crop-kinds", help="crop kind weights, e.g. above_name=1 or good=0.7,jitter=0.3")
    parser.add_argument("--no-fallback", action="store_true",
                        help="redraw a sample whose drawn crop kind cannot keep its label, instead of a good crop")
    args = parser.parse_args(argv)

    if not fonts.script_fonts():
        print("warning: no handwriting fonts found; script_font signatures fall back to drawn strokes. "
              "Run contract-pdf-generator once (it downloads them) or set SIGCROP_FONT_DIR.", file=sys.stderr)  # fmt: skip
    overrides: dict = {}
    if args.p_signed is not None:
        overrides["p_signed"] = {"vendor": args.p_signed, "employee": args.p_signed}
    if args.p_same_colour is not None:
        overrides["p_same_colour"] = args.p_same_colour
    if args.crop_kinds:
        kinds = {}
        for part in args.crop_kinds.split(","):
            kind, _, weight = part.partition("=")
            kinds[kind.strip()] = float(weight or 1)
        unknown = set(kinds) - set(GeneratorConfig().crop_kinds) - {"above_name"}
        if unknown:
            print(f"unknown crop kinds: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
        overrides["crop_kinds"] = kinds
    if args.no_fallback:
        overrides["fallback_kind"] = None
    if args.start == 0 and (args.out / "manifest.jsonl").exists():
        print(f"{args.out} already has a run; use --start to add to it or pick another --out", file=sys.stderr)
        return 2
    began = time.time()
    records = generate(args.out, args.count, args.seed, args.workers, args.start, overrides)
    print(summary(records))
    print(f"wrote {args.out} in {time.time() - began:.0f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
