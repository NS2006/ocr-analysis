"""Generated crops (signature-crop-generator) to model inputs, converted once and cached on disk.

`to_input` (white balance, Lab, letterbox) costs a few milliseconds a crop, more than a training step on the GPU spends
on it, so every crop is converted once and kept as uint8: the ink channel in 255 steps, the colour channels in 255
steps over their clipped range (about 0.6 Lab units a step). A cache is a `.npy` array (N, 3, H, W) read through a
memory map, plus a `.json` with the ids, labels and colour flags in the same order.
"""

from __future__ import annotations

import json
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import torch

from sigcnn.lab import CHROMA_CLIP, INPUT_H, INPUT_W, to_input

CACHE_VERSION = 1
SHAPE = (3, INPUT_H, INPUT_W)


def encode(x: np.ndarray) -> np.ndarray:
    """A (3, H, W) float32 input to uint8: ink 0..1 to 0..255, colour -CLIP..CLIP to 1..255 (128 is neutral)."""
    q = np.empty(x.shape, np.uint8)
    q[0] = np.rint(np.clip(x[0], 0.0, 1.0) * 255.0)
    q[1:] = np.rint(np.clip(x[1:], -CHROMA_CLIP, CHROMA_CLIP) / CHROMA_CLIP * 127.0 + 128.0)
    return q


def decode(q: torch.Tensor) -> torch.Tensor:
    """(B, 3, H, W) uint8 back to float32 inputs, on whatever device `q` is on."""
    x = q.float()
    ink = x[:, :1] / 255.0
    colour = (x[:, 1:] - 128.0) / 127.0 * CHROMA_CLIP
    return torch.cat([ink, colour], dim=1)


def read_manifest(folder: Path) -> list[dict]:
    """The generator's records, in file order."""
    lines = (folder / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _convert(path: str) -> tuple[np.ndarray, bool]:
    bgr = cv2.imread(path, cv2.IMREAD_COLOR)
    if bgr is None:
        raise FileNotFoundError(path)
    x, has_colour = to_input(np.ascontiguousarray(bgr[..., ::-1]))
    return encode(x), has_colour


@dataclass
class Cache:
    images: np.ndarray  # (N, 3, H, W) uint8, memory-mapped
    ids: list[str]
    labels: np.ndarray  # (N,) float32, 1 signed
    has_colour: np.ndarray  # (N,) float32, 1 when the crop has colour
    records: list[dict]  # the manifest records, same order

    def __len__(self) -> int:
        return len(self.ids)


def build_cache(folder: Path, records: list[dict], cache: Path, workers: int = 4) -> Cache:
    """Convert `records`' crops into `cache` (.npy and .json beside it), or open it when it already holds exactly
    these ids."""
    raw, meta_path = cache.with_suffix(".npy"), cache.with_suffix(".json")
    ids = [r["id"] for r in records]
    if raw.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("version") == CACHE_VERSION and meta.get("ids") == ids:
            return _open(raw, meta, records)
    cache.parent.mkdir(parents=True, exist_ok=True)
    images = np.lib.format.open_memmap(raw, mode="w+", dtype=np.uint8, shape=(len(records), *SHAPE))
    has_colour = np.zeros(len(records), np.float32)
    paths = [str(folder / r["file"]) for r in records]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for i, (q, colour) in enumerate(pool.map(_convert, paths, chunksize=32)):
            images[i] = q
            has_colour[i] = float(colour)
            if (i + 1) % 2000 == 0:
                print(f"  cached {i + 1}/{len(records)}", flush=True)
    images.flush()
    del images
    meta = {"version": CACHE_VERSION, "folder": str(folder), "ids": ids, "has_colour": has_colour.tolist()}
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return _open(raw, meta, records)


def _open(raw: Path, meta: dict, records: list[dict]) -> Cache:
    images = np.load(raw, mmap_mode="r")
    labels = np.array([float(r["signed"]) for r in records], np.float32)
    return Cache(images, meta["ids"], labels, np.array(meta["has_colour"], np.float32), records)
