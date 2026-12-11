import json

import cv2
import numpy as np
import pytest
import torch

from sigcnn.data import build_cache, decode, encode, read_manifest
from sigcnn.lab import CHROMA_CLIP, INPUT_H, INPUT_W
from sigcnn.train import auc, main, parse_ids, scores


def _fake_crops(folder, n=24):
    """A tiny generator-like folder: signed crops carry a blue scribble, unsigned ones only grey 'text' bars."""
    (folder / "images").mkdir(parents=True)
    rng = np.random.default_rng(0)
    with open(folder / "manifest.jsonl", "w", encoding="utf-8") as f:
        for i in range(n):
            img = np.full((60, 180, 3), 245, np.uint8)
            cv2.rectangle(img, (20, 45), (150, 50), (60, 60, 60), -1)
            signed = i % 2
            if signed:
                pts = np.stack([np.linspace(30, 150, 12), 25 + 12 * rng.standard_normal(12)], 1).astype(np.int32)
                cv2.polylines(img, [pts], False, (30, 40, 160), 2)
            cv2.imwrite(str(folder / "images" / f"{i:07d}.png"), img[..., ::-1])
            record = {"id": f"{i:07d}", "file": f"images/{i:07d}.png", "signed": signed,
                      "split": "train" if i < 16 else "val", "mode": "digital", "crop": "good", "side": "vendor",
                      "target": {"style": "cursive" if signed else None, "stamp": None, "meterai": False,
                                 "space_mark": "none"}}  # fmt: skip
            f.write(json.dumps(record) + "\n")


def test_encoding_keeps_inputs_within_a_step():
    rng = np.random.default_rng(1)
    x = np.stack([rng.random((INPUT_H, INPUT_W)), rng.uniform(-2.5, 2.5, (INPUT_H, INPUT_W)),
                  rng.uniform(-2.5, 2.5, (INPUT_H, INPUT_W))]).astype(np.float32)  # fmt: skip
    back = decode(torch.from_numpy(encode(x))[None])[0].numpy()
    assert np.abs(back[0] - x[0]).max() <= 0.5 / 255 + 1e-6
    assert np.abs(back[1:] - np.clip(x[1:], -CHROMA_CLIP, CHROMA_CLIP)).max() <= CHROMA_CLIP / 127 + 1e-6
    assert decode(torch.full((1, 3, 2, 2), 128, dtype=torch.uint8))[0, 1:].abs().max() == 0  # neutral stays neutral


def test_a_cache_is_built_once_and_reopened(tmp_path):
    _fake_crops(tmp_path / "crops")
    records = read_manifest(tmp_path / "crops")
    cache = build_cache(tmp_path / "crops", records, tmp_path / "cache" / "c", workers=1)
    assert cache.images.shape == (24, 3, INPUT_H, INPUT_W) and cache.labels.sum() == 12
    assert cache.has_colour[1::2].all() and not cache.has_colour[0::2].any()  # blue ink on the signed ones only
    stamp = (tmp_path / "cache" / "c.npy").stat().st_mtime_ns
    again = build_cache(tmp_path / "crops", records, tmp_path / "cache" / "c", workers=1)
    assert (tmp_path / "cache" / "c.npy").stat().st_mtime_ns == stamp and again.ids == cache.ids


def test_auc_and_scores():
    labels = np.array([1, 1, 0, 0])
    assert auc(np.array([0.9, 0.8, 0.2, 0.1]), labels) == 1.0
    assert auc(np.array([0.5, 0.5, 0.5, 0.5]), labels) == 0.5
    s = scores(np.array([0.9, 0.3, 0.6, 0.1]), labels)
    assert s["signed_read_unsigned"] == 1 and s["unsigned_read_signed"] == 1 and s["accuracy"] == 0.5
    assert parse_ids("0-9999") == range(0, 10000) and parse_ids("7") == range(7, 8)


def test_training_runs_end_to_end_on_the_cpu(tmp_path, capsys):
    _fake_crops(tmp_path / "crops")
    out = tmp_path / "run"
    argv = ["--crops", str(tmp_path / "crops"), "--ids", "0-23", "--out", str(out), "--cache-dir", str(tmp_path),
            "--epochs", "2", "--batch", "8", "--device", "cpu", "--workers", "1", "--threads", "1"]  # fmt: skip
    assert main(argv) == 0
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["val"]["n"] == 8 and summary["best_epoch"] in (1, 2)
    assert set(summary["slices"]) >= {"mode", "crop", "style", "colour"}
    assert len((out / "metrics.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert (out / "best.pt").exists() and (out / "last.pt").exists()
    assert len((out / "predictions.csv").read_text(encoding="utf-8").splitlines()) == 9
    state = torch.load(out / "best.pt", weights_only=True)  # plain data only: safe to load
    assert "model" in state and state["args"]["ids"] == "0-23"


@pytest.mark.parametrize("bad", ["", "x-1"])
def test_bad_id_ranges_fail(bad):
    with pytest.raises(ValueError):
        parse_ids(bad)
