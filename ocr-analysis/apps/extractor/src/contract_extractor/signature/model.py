"""The signature CNN (signature-cnn-model/ at the repository root), run here in onnxruntime on the CPU, never torch.

It reads a colour crop of one signing space, the crop the extractor would get, and gives the chance it is signed.
It was trained on synthetic crops only (signature-crop-generator/), never on real contracts; `settings.signature_model`
says whether it runs and what it may decide. The model file is exported with `python -m sigcnn.export` and is not in
git (apps/extractor/models/ is ignored).

`to_input` is the training code's `sigcnn.lab.to_input`, copied: the model only works on inputs made the same way, so
any change here must be made there too and the model retrained (signature-cnn-model/tests/test_extractor_input.py
checks the two stay equal).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[3] / "models" / "signature-cnn.onnx"

INPUT_H, INPUT_W = 128, 384  # a signing space is about three times as wide as it is tall

PAPER_PERCENTILE = 90  # lightness most of the crop reaches: the paper
DARKEST_PERCENTILE = 1  # the darkest ink, robust to a few black specks
MIN_INK_SPAN = 15.0  # Lab lightness units: a crop of blank paper is not stretched until its noise reads as ink
BACKGROUND_PERCENTILE = 75  # pixels at least this light give the paper's colour, for the white balance
CHROMA_SCALE = 40.0  # Lab colour units to the model's: a strong pen or stamp colour (40 to 80) lands near 1 to 2
CHROMA_CLIP = 2.0
INK_LEVEL = 0.25  # the ink channel's value from which a pixel counts as ink
COLOUR_CHROMA = 12.0  # Lab colour units away from neutral, after the white balance
COLOUR_SHARE = 0.05  # share of the ink pixels that must be that colourful


class SignatureModelUnavailable(RuntimeError):
    """The model file is missing or onnxruntime cannot load it."""


def letterbox_size(height: int, width: int) -> tuple[int, int]:
    scale = min(INPUT_H / height, INPUT_W / width)
    return max(1, round(height * scale)), max(1, round(width * scale))


def to_input(rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """An (h, w, 3) uint8 RGB crop to the (3, INPUT_H, INPUT_W) float32 input, and whether it has colour: ink
    (paper 0, darkest ink 1) and the Lab a and b axes after a white balance, letterboxed with paper (0)."""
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
    lab = cv2.cvtColor(balanced, cv2.COLOR_RGB2LAB)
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


@dataclass(frozen=True)
class SignatureGuess:
    signed: float  # the chance the crop is signed, 0 to 1
    colour: bool  # whether the crop had colour the model could use


class SignatureModel:
    """One loaded model; `guess` is safe to call from one thread at a time, as the workers do."""

    def __init__(self, path: Path, threads: int = 1) -> None:
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 3
        try:
            self._session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])
        except Exception as exc:  # onnxruntime raises its own types for a bad or unreadable file
            raise SignatureModelUnavailable(f"signature model could not be loaded: {type(exc).__name__}") from exc
        names = {i.name for i in self._session.get_inputs()}
        if names != {"x", "has_colour"}:
            raise SignatureModelUnavailable("signature model has unexpected inputs")
        self.path = path

    def guess(self, rgb: np.ndarray) -> SignatureGuess:
        x, has_colour = to_input(rgb)
        prob = self._session.run(["prob"], {"x": x[None], "has_colour": np.array([float(has_colour)], np.float32)})[0]
        return SignatureGuess(float(prob[0]), has_colour)


def model_path(configured: Path | None) -> Path:
    """The configured file, else SIGNATURE_MODEL_PATH, else the checkout's models/signature-cnn.onnx."""
    for candidate in (configured, os.environ.get("SIGNATURE_MODEL_PATH"), DEFAULT_MODEL_PATH):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise SignatureModelUnavailable(
        "signature model not found: set signature_model.model_path or SIGNATURE_MODEL_PATH, or export it to "
        "apps/extractor/models/signature-cnn.onnx (python -m sigcnn.export in signature-cnn-model/)"
    )


@lru_cache(maxsize=4)
def _load(path: Path, threads: int) -> SignatureModel:
    return SignatureModel(path, threads)


def load_signature_model(configured: Path | None, threads: int = 1) -> SignatureModel:
    """The model, loaded once per file and thread count."""
    return _load(model_path(configured).resolve(), threads)
