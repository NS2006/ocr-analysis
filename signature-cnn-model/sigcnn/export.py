"""Export a trained checkpoint to ONNX for the extractor, which runs it in onnxruntime on the CPU (no torch there).

    python -m sigcnn.export runs/first-10k/best.pt ../ocr-analysis/apps/extractor/models/signature-cnn.onnx

The ONNX model takes `x` (B, 3, INPUT_H, INPUT_W) float32 from `to_input` and `has_colour` (B,) float32, and gives
`prob` (B,), the chance the crop is signed. The export is checked against torch on random and real-shaped inputs, and
a `.json` beside it records where it came from. Needs the `onnx` package (training environment only).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import torch

from sigcnn.lab import INPUT_H, INPUT_W
from sigcnn.model import SignatureNet, parameter_count

OPSET = 17
TOLERANCE = 1e-4


class _Probability(torch.nn.Module):
    """Inference only: the fused head's probability; the training heads are left out of the graph."""

    def __init__(self, net: SignatureNet) -> None:
        super().__init__()
        self.net = net

    def forward(self, x: torch.Tensor, has_colour: torch.Tensor) -> torch.Tensor:
        return torch.sigmoid(self.net(x, has_colour).logit)


def export(checkpoint: Path, target: Path) -> dict:
    import onnxruntime as ort

    state = torch.load(checkpoint, map_location="cpu", weights_only=True)
    net = SignatureNet()
    net.load_state_dict(state["model"])
    model = _Probability(net).eval()
    target.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(0)
    x = torch.from_numpy(rng.random((4, 3, INPUT_H, INPUT_W), dtype=np.float32))
    x[:, 1:] = x[:, 1:] * 4 - 2  # colour channels span -2..2
    has_colour = torch.tensor([1.0, 0.0, 1.0, 0.0])
    torch.onnx.export(
        model, (x, has_colour), str(target), dynamo=False, opset_version=OPSET,
        input_names=["x", "has_colour"], output_names=["prob"],
        dynamic_axes={"x": {0: "batch"}, "has_colour": {0: "batch"}, "prob": {0: "batch"}},
    )  # fmt: skip
    session = ort.InferenceSession(str(target), providers=["CPUExecutionProvider"])
    with torch.inference_mode():
        expected = model(x, has_colour).numpy()
    got = session.run(["prob"], {"x": x.numpy(), "has_colour": has_colour.numpy()})[0]
    gap = float(np.abs(expected - got).max())
    if gap > TOLERANCE:
        raise RuntimeError(f"onnxruntime differs from torch by {gap}")
    info = {
        "model": "sigcnn SignatureNet (two-stream Lab CNN, adaptive fusion)",
        "input": {"x": [None, 3, INPUT_H, INPUT_W], "has_colour": [None]},
        "output": "prob: chance the crop is signed",
        "parameters": parameter_count(net),
        "checkpoint": str(checkpoint),
        "epoch": state.get("epoch"),
        "val_metrics": {k: v for k, v in (state.get("metrics") or {}).items() if k.startswith("val_")},
        "train_args": {k: state["args"][k] for k in ("crops", "ids", "epochs", "lr", "seed") if k in state.get("args", {})},
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        "max_gap_vs_torch": gap,
        "opset": OPSET,
    }
    target.with_suffix(".json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    return info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a signature CNN checkpoint to ONNX")
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args(argv)
    info = export(args.checkpoint, args.target)
    print(f"wrote {args.target} ({args.target.stat().st_size / 1024:.0f} KB), max gap vs torch {info['max_gap_vs_torch']:.2e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
