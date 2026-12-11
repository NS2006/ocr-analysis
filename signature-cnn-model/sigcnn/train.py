"""Train the signature CNN from scratch on generated crops.

    python -m sigcnn.train --crops ../signature-crop-generator/data/crops --ids 0-9999 --out runs/first-10k

Trains on the manifest's `train` split and validates on `val` and `test` together. That split is the generator's
80/10/10 by seed, so a crop never changes sides when more ids are added later. Inputs are converted once and cached
(`sigcnn.data`). On the GPU, mixed precision. Writes per-epoch metrics, the best and the last weights, the best
model's validation predictions, and its errors by slice (page mode, crop kind, style, stamp, meterai, ...).

Synthetic crops only: never train or tune on real contracts.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

from sigcnn.data import Cache, build_cache, decode, read_manifest
from sigcnn.losses import signature_loss
from sigcnn.model import SignatureNet, parameter_count

COLOUR_DROPOUT = 0.2  # share of training crops shown without colour, so the shape stream learns to decide alone
THRESHOLD = 0.5
SLICE_KEYS = ("mode", "crop", "side", "style", "stamp", "meterai", "space_mark", "colour")


def parse_ids(text: str) -> range:
    first, _, last = text.partition("-")
    return range(int(first), int(last or first) + 1)


def auc(scores: np.ndarray, labels: np.ndarray) -> float:
    """Area under the ROC curve: the chance a signed crop scores above an unsigned one."""
    pos, neg = labels == 1, labels == 0
    if not pos.any() or not neg.any():
        return float("nan")
    order = np.argsort(scores, kind="mergesort")
    ranks = np.empty(len(scores))
    ranks[order] = np.arange(1, len(scores) + 1)
    for value in np.unique(scores):  # ties share their mean rank
        tied = scores == value
        if tied.sum() > 1:
            ranks[tied] = ranks[tied].mean()
    return float((ranks[pos].sum() - pos.sum() * (pos.sum() + 1) / 2) / (pos.sum() * neg.sum()))


def scores(probs: np.ndarray, labels: np.ndarray, threshold: float = THRESHOLD) -> dict:
    said = probs >= threshold
    signed, unsigned = labels == 1, labels == 0
    return {
        "n": int(len(labels)),
        "accuracy": round(float((said == signed).mean()), 4),
        "auc": round(auc(probs, labels), 4),
        "signed_read_unsigned": int((signed & ~said).sum()),
        "unsigned_read_signed": int((unsigned & said).sum()),
        "signed": int(signed.sum()),
        "unsigned": int(unsigned.sum()),
    }


def _batch(cache: Cache, idx: np.ndarray, device: torch.device) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    q = torch.from_numpy(np.ascontiguousarray(cache.images[idx]))
    x = decode(q.to(device, non_blocking=True))
    has_colour = torch.from_numpy(cache.has_colour[idx]).to(device)
    labels = torch.from_numpy(cache.labels[idx]).to(device)
    return x, has_colour, labels


def evaluate(
    model: SignatureNet, cache: Cache, indices: np.ndarray, device: torch.device, batch: int
) -> tuple[np.ndarray, np.ndarray, float]:
    """Probabilities, colour trust and the mean main loss over `indices` (in that order)."""
    model.eval()
    probs, trust, losses = [], [], []
    with torch.inference_mode(), torch.autocast(device.type, dtype=torch.float16, enabled=device.type == "cuda"):
        for start in range(0, len(indices), batch):
            idx = indices[start : start + batch]
            x, has_colour, labels = _batch(cache, idx, device)
            out = model(x, has_colour)
            logit = out.logit.float()
            losses.append(F.binary_cross_entropy_with_logits(logit, labels, reduction="sum").item())
            probs.append(torch.sigmoid(logit).cpu().numpy())
            trust.append(out.colour_trust.float().cpu().numpy())
    return np.concatenate(probs), np.concatenate(trust), sum(losses) / max(len(indices), 1)


def _slice_value(record: dict, key: str, has_colour: float) -> str:
    target = record["target"]
    if key == "style":
        return target.get("style") or "unsigned"
    if key == "stamp":
        return target.get("stamp") or "none"
    if key == "meterai":
        return "meterai" if target.get("meterai") else "none"
    if key == "space_mark":
        return target.get("space_mark", "none")
    if key == "colour":
        return "colour" if has_colour else "no colour"
    return str(record[key])


def slice_errors(cache: Cache, indices: np.ndarray, probs: np.ndarray) -> dict[str, dict[str, dict]]:
    """For each slice key and value: crops, errors of each kind, error rate."""
    table: dict[str, dict[str, dict]] = {}
    said = probs >= THRESHOLD
    for key in SLICE_KEYS:
        groups: dict[str, dict] = {}
        for k, i in enumerate(indices):
            value = _slice_value(cache.records[i], key, cache.has_colour[i])
            g = groups.setdefault(value, {"n": 0, "signed_read_unsigned": 0, "unsigned_read_signed": 0})
            g["n"] += 1
            signed = cache.labels[i] == 1
            g["signed_read_unsigned"] += int(signed and not said[k])
            g["unsigned_read_signed"] += int(not signed and said[k])
        for g in groups.values():
            g["error_rate"] = round((g["signed_read_unsigned"] + g["unsigned_read_signed"]) / g["n"], 4)
        table[key] = dict(sorted(groups.items(), key=lambda kv: -kv[1]["error_rate"]))
    return table


def train(args: argparse.Namespace) -> dict:
    torch.manual_seed(args.seed)
    rng = np.random.default_rng(args.seed)
    device = torch.device(args.device or ("cuda" if torch.cuda.is_available() else "cpu"))
    torch.set_num_threads(args.threads)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    wanted = set(parse_ids(args.ids))
    records = [r for r in read_manifest(Path(args.crops)) if int(r["id"]) in wanted]
    if not records:
        raise SystemExit(f"no crops with ids {args.ids} in {args.crops}")
    cache_path = Path(args.cache_dir) / f"cache-{args.ids}"
    began = time.time()
    cache = build_cache(Path(args.crops), records, cache_path, args.workers)
    print(f"{len(cache)} crops cached in {time.time() - began:.0f} s ({cache_path.with_suffix('.npy')})")
    val_splits = set(args.val_splits.split(","))
    train_idx = np.array([i for i, r in enumerate(records) if r["split"] == "train"])
    val_idx = np.array([i for i, r in enumerate(records) if r["split"] in val_splits])
    print(f"train {len(train_idx)} ({int(cache.labels[train_idx].sum())} signed), "
          f"val {len(val_idx)} ({int(cache.labels[val_idx].sum())} signed), device {device}")  # fmt: skip

    model = SignatureNet(dropout=args.dropout).to(device)
    print(f"model: {parameter_count(model):,} parameters (inference)")
    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    steps = args.epochs * math.ceil(len(train_idx) / args.batch)
    schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, max_lr=args.lr, total_steps=steps, pct_start=0.1)
    cuda = device.type == "cuda"
    scaler = torch.amp.GradScaler(device.type, enabled=cuda)
    best = {"auc": -1.0, "loss": float("inf"), "epoch": 0}
    log = open(out / "metrics.jsonl", "w", encoding="utf-8")

    for epoch in range(1, args.epochs + 1):
        model.train()
        started = time.time()
        order = rng.permutation(train_idx)
        sums: dict[str, float] = {}
        batches = 0
        for start in range(0, len(order), args.batch):
            idx = np.sort(order[start : start + args.batch])  # sorted: the memory map reads forward
            x, has_colour, labels = _batch(cache, idx, device)
            drop = torch.rand(len(idx), device=device) < COLOUR_DROPOUT
            keep = (~drop).float()
            x = torch.cat([x[:, :1], x[:, 1:] * keep[:, None, None, None]], dim=1)
            has_colour = has_colour * keep
            with torch.autocast(device.type, dtype=torch.float16, enabled=cuda):
                parts = signature_loss(model(x, has_colour), labels, has_colour)
            optimizer.zero_grad(set_to_none=True)
            scaler.scale(parts.total).backward()
            scaler.step(optimizer)
            scaler.update()
            schedule.step()
            for name, value in parts.as_floats().items():
                sums[name] = sums.get(name, 0.0) + value
            batches += 1
        probs, trust, val_loss = evaluate(model, cache, val_idx, device, args.batch * 2)
        s = scores(probs, cache.labels[val_idx])
        colour = cache.has_colour[val_idx] == 1
        row = {
            "epoch": epoch,
            "seconds": round(time.time() - started, 1),
            "train": {k: round(v / batches, 4) for k, v in sums.items()},
            "val_loss": round(val_loss, 4),
            **{f"val_{k}": v for k, v in s.items()},
            "colour_trust": round(float(trust[colour].mean()), 3) if colour.any() else None,
        }
        log.write(json.dumps(row) + "\n")
        log.flush()
        print(f"epoch {epoch:2d}  {row['seconds']:5.1f}s  train {row['train']['total']:.3f}  val {val_loss:.3f}  "
              f"acc {s['accuracy']:.4f}  auc {s['auc']:.4f}  signed->no {s['signed_read_unsigned']:3d}  "
              f"unsigned->yes {s['unsigned_read_signed']:3d}  colour trust {row['colour_trust']}", flush=True)  # fmt: skip
        state = {"model": model.state_dict(), "epoch": epoch, "metrics": row, "args": vars(args)}
        torch.save(state, out / "last.pt")
        if s["auc"] > best["auc"] or (s["auc"] == best["auc"] and val_loss < best["loss"]):
            best = {"auc": s["auc"], "loss": val_loss, "epoch": epoch}
            torch.save(state, out / "best.pt")
    log.close()

    model.load_state_dict(torch.load(out / "best.pt", map_location=device, weights_only=True)["model"])
    probs, trust, val_loss = evaluate(model, cache, val_idx, device, args.batch * 2)
    with open(out / "predictions.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "signed", "prob", "colour_trust"])
        for k, i in enumerate(val_idx):
            writer.writerow([cache.ids[i], int(cache.labels[i]), round(float(probs[k]), 5), round(float(trust[k]), 3)])
    summary = {"best_epoch": best["epoch"], "val": scores(probs, cache.labels[val_idx]), "val_loss": round(val_loss, 4),
               "slices": slice_errors(cache, val_idx, probs), "minutes": round((time.time() - began) / 60, 1)}  # fmt: skip
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def print_slices(summary: dict) -> None:
    print(f"\nbest epoch {summary['best_epoch']}: {summary['val']}")
    for key, groups in summary["slices"].items():
        print(f"\n{key}:")
        for value, g in groups.items():
            print(f"  {value:22s} n {g['n']:5d}  errors {g['error_rate'] * 100:5.1f}%  "
                  f"signed->no {g['signed_read_unsigned']:3d}  unsigned->yes {g['unsigned_read_signed']:3d}")  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Train the signature CNN from scratch on generated crops")
    parser.add_argument("--crops", default="../signature-crop-generator/data/crops")
    parser.add_argument("--ids", default="0-9999", help="first-last crop ids to use, e.g. 0-9999")
    parser.add_argument("--val-splits", default="val,test", help="manifest splits to validate on")
    parser.add_argument("--out", default="runs/first-10k")
    parser.add_argument("--cache-dir", default="data")
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--batch", type=int, default=128)
    parser.add_argument("--lr", type=float, default=2e-3)
    parser.add_argument("--weight-decay", type=float, default=1e-4)
    parser.add_argument("--dropout", type=float, default=0.3)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--device", help="cuda or cpu (default: cuda when there is one)")
    parser.add_argument("--workers", type=int, default=4, help="processes converting crops for the cache")
    parser.add_argument("--threads", type=int, default=4, help="torch CPU threads")
    args = parser.parse_args(argv)
    print_slices(train(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
