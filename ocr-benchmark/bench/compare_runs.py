"""Compare two runs of the same setup on both datasets, side by side, without touching results/:

    .venv/Scripts/python -m bench.compare_runs <before-tag> <after-tag> [engine]

Each tag names the first dataset's run (`<engine>-<tag>`); the second dataset's is `<engine>-v2-<tag>`. Scores with the
same code as bench.score (the website's cells, the generator's ground truth). Synthetic data only.
"""

from __future__ import annotations

import importlib
import json
import os
import sys

from bench import paths

# SIGN VENDOR (2026-12-09) shows "-" for a run made before the vendor's signature was read; such a run's whole-file
# counts are over the other fields.
FIELDS_SHOWN = ["name", "nik", "vendor", "entity", "position", "start", "end", "months", "signature", "vendorSignature"]


def _tokens(folder) -> tuple[int, int]:
    total, files = 0, 0
    for line in (folder / "files.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        used = (((record.get("reply") or {}).get("result") or {}).get("log") or {}).get("token_llm") or {}
        total += sum(used.get(k, 0) for k in ("masuk", "cache_tulis", "cache_baca", "keluar"))
        files += 1
    return total, files


def _score(dataset: str, key: str) -> dict:
    os.environ["BENCH_DATASET"] = dataset
    importlib.reload(paths)
    score = importlib.reload(importlib.import_module("bench.score"))
    run = score.score_run(key, score.load_truth())
    tokens, files = _tokens(paths.RUNS / key)
    return {"overall": run["overall"], "fields": run["fields"], "wall_s": run["resources"]["wall_s"],
            "mean_s": run["timing"]["all"]["mean_s"], "tokens": tokens, "files": files}


def _add(a: dict | None, b: dict) -> dict:
    if a is None:
        return json.loads(json.dumps(b))
    out = {k: a[k] + b[k] for k in ("wall_s", "tokens", "files")}
    out["mean_s"] = (a["mean_s"] * a["files"] + b["mean_s"] * b["files"]) / out["files"]
    out["overall"] = {k: a["overall"][k] + b["overall"][k] for k in a["overall"] if isinstance(a["overall"][k], int)}
    out["fields"] = {f: {k: a["fields"][f][k] + b["fields"][f][k] for k in a["fields"][f]} for f in a["fields"]}
    return out


def main() -> None:
    before_tag, after_tag = sys.argv[1], sys.argv[2]
    engine = sys.argv[3] if len(sys.argv) > 3 else "rapid_second"
    totals: dict[str, dict | None] = {"before": None, "after": None}
    for dataset, prefix in (("output", ""), ("output-v2", "v2-")):
        for side, tag in (("before", before_tag), ("after", after_tag)):
            totals[side] = _add(totals[side], _score(dataset, f"{engine}-{prefix}{tag}"))
    b, a = totals["before"], totals["after"]
    rows = [
        ("files", "files"), ("fully correct", "all_correct"), ("nothing to check", "no_yellow"),
        ("nothing to check but wrong", "no_yellow_but_wrong"), ("wrong values not marked", "wrong_unmarked_values"),
    ]
    print(f"{'':34}{'before':>10}{'after':>10}")
    for label, k in rows:
        print(f"{label:34}{b['overall'][k]:>10}{a['overall'][k]:>10}")
    print(f"{'tokens (M)':34}{b['tokens'] / 1e6:>10.2f}{a['tokens'] / 1e6:>10.2f}")
    print(f"{'seconds per file (8 workers)':34}{b['mean_s']:>10.1f}{a['mean_s']:>10.1f}")
    print(f"{'wall minutes':34}{b['wall_s'] / 60:>10.1f}{a['wall_s'] / 60:>10.1f}")
    print(f"\n{'field: correct / marked / wrong unmarked':42}{'before':>18}{'after':>18}")
    for f in FIELDS_SHOWN:
        fb, fa = b["fields"][f], a["fields"][f]
        cell = lambda x: f"{x['correct']}/{x['marked']}/{x['wrong_unmarked']}" if x.get("scored", 1) else "-"  # noqa: E731
        print(f"{f:42}{cell(fb):>18}{cell(fa):>18}")


if __name__ == "__main__":
    main()
