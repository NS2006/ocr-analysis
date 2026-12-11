# signature-crop-generator

Makes synthetic, labelled signature crops (signed or unsigned) to train the signature model in
[`signature-cnn-model/`](../signature-cnn-model/README.md). Everything is made up: no real contract, name or
signature is used.

Each sample goes the way a real crop does:

1. **Signing block** (`scene.py`). It has closing text, a place and date, the two parties' columns (heading, signing
   space, printed name, title) and the marks in them. One column is the target; the other is its neighbour, whose
   ink a careless crop may catch.
2. **Damage** (`damage.py`). The whole block becomes a digital page, a colour, grey or 1-bit scan, or a phone photo,
   at the resolution the pipeline sees. Every warp is also applied to the ink masks and the signing space, so the
   label stays true.
3. **Crop** (`crop.py`). The block is cut where the pipeline would cut it, often badly.

## Run

From this folder, with the repository's `.venv` (numpy, opencv, Pillow):

```powershell
..\.venv\Scripts\python -m sigcrop.generate --out data/crops --count 20000 --workers 6
```

```powershell
..\.venv\Scripts\python -m sigcrop.sheet data/crops --n 48
```

The second command draws a contact sheet. `--only crop=narrow` or `--only signed=0` shows one slice.

The generator writes:

- `data/crops/images/0000000.png`: RGB crops, longest side at most 512 px (about 110 KB each, 2.1 GB per 20,000).
- `data/crops/labels.csv`: `id, file, signed, split, side, mode, crop`. The split is 80/10/10 train/val/test, fixed by the seed.
- `data/crops/manifest.jsonl`: everything that was drawn, to slice results by style, page mode, crop kind, stamp,
  meterai and so on.

Sample *i* depends only on `(--seed, i)`, so the same seed gives the same crops with any number of workers.
`--start N` adds samples N onwards to an earlier run. About 9 crops a second with 6 workers, 17 with 14.

`--crop-kinds` sets the crop mix, for example `above_name=1` or `good=0.7,jitter=0.3`. `--no-fallback` redraws a sample
whose crop kind cannot keep its label, instead of falling back to a `good` crop, so a one-kind run holds that kind
only.

### The 100,000-crop set (2026-12-10)

`data/crops` holds two variants, told apart by the `crop` column of `labels.csv`, to mix when training:

| Ids | Command | Crops |
|---|---|---|
| 0–49,999 | `--seed 1` | the default mix below: the printed name is in |
| 50,000–99,999 | `--seed 1 --start 50000 --crop-kinds above_name=1 --no-fallback` | `above_name` only: the printed name is out |

The handwriting fonts come from `contract-pdf-generator/fonts/`, which that generator downloads on its first run.
Without them, `script_font` signatures fall back to drawn strokes. `SIGCROP_FONT_DIR` points elsewhere.

## What varies

All rates are in `sigcrop/config.py` (`GeneratorConfig`).

| | Variation |
|---|---|
| Party | vendor or employee, 50/50; the target is signed 60% of the time, its neighbour 85% |
| Signature style | `cursive` (pen-pressure loops, from the contract generator), `script_font` (the name in one of 15 handwriting fonts), `scrawl` (fast zigzag), `loops` (big overlapping loops with a stroke through them), `initials`, `esign` (clean even line, sometimes with a "Digitally signed" caption) |
| Pen | black, blue, rarely violet, green or red; faint (10%, never on 1-bit scans), skipping ballpoint (25%) |
| Placement | width 2–5.5 cm, anywhere in the space; 30% dip through the printed name, 15% rise into the heading |
| Company stamp | vendor 55%, employee 3%; round, oval or rectangular; over or under the signature, or alone on an unsigned block. **Always a clearly different colour from the pen** (ΔE ≥ 30), as in real contracts (owner, 2026-12-10). `--p-same-colour` overrides this |
| Meterai | employee 25%, vendor 5%; signed across it 70% of the time |
| Printed lines in the space | none, dotted line, `( ....... )`, or a signing line, on signed and unsigned spaces alike (people sign over them) |
| Layout | font, size, bold, underlined or bracketed name, title, headings (`PIHAK PERTAMA,`, `Untuk dan atas nama` + company, company only, `Yang menerima,` ...), centred or left |
| Page | digital 8%, colour scan 22%, grey scan 22%, 1-bit scan 10%, phone photo 38%; skew, blur, noise, JPEG, light falloff, shadow, colour cast, hand shake, perspective. A 1-bit copy is a plain threshold (a meterai goes solid black), error diffusion or an ordered halftone (greys turn to dots) |

## Crops

The ideal crop is the one the pipeline sends to Claude (`_signature_crop`). It is the signing space plus 10% on each
side, 30% above and 5% below. The signing space runs from the heading's bottom to the printed name's bottom and is
2.5 name widths wide.

| Kind | Share | Mimics |
|---|---|---|
| `good` | 42% | close to the ideal |
| `jitter` | 18% | edges off by up to about 22% |
| `shift_down` | 9% | the title taken for the name: the signature's top is cut, the title is in |
| `shift_up` | 7% | anchored too high: the heading and closing text are in, the bottom is cut |
| `narrow` | 9% | a column bound cut short: one side of the signature is cut |
| `short` | 5% | a thin strip, as when a stamp's lettering bounded the space |
| `wide` | 5% | into the margins and the next column |
| `tall` | 5% | far above and below |
| `above_name` | 0% (own run) | stops just above the printed name, so the name's text is not in; a signature written over the name keeps only its upper part. The heading above the space is still in |

Two rules keep every label true. A crop that breaks one is redrawn.

- A **signed** crop shows at least 25% of the signature's ink, and its strokes stand at least 30 grey levels below
  the paper after the damage. A signature cut away or washed out further could not be called signed by anyone.
- **Any** crop shows at most 2% of the other party's signature. Otherwise an unsigned crop would contradict its label,
  and signed crops would teach that two signatures in view mean signed.

`cut` in the manifest names the crop sides that pass through the signature. About 40% of signed crops are cut.

## Shortcut check

The label must come from the signature alone. On 1,200 crops (2026-12-10), the first version put dotted lines and
`( ..... )` only on unsigned spaces (161 against 0). It also let the other party's signature into signed crops only
(19). Both are fixed. Dotted lines are now 55% signed, the same as the whole set.

A model given everything but the signature, the ink included, now scores 0.71 AUC: the crop kind, page mode, stamp,
meterai, printed lines, size and brightness. Before the fix it scored 0.79. What is left comes mostly from how much
dark ink the crop holds, which the signature itself adds.

## Tests

```powershell
..\.venv\Scripts\python -m pytest -q
```

The tests check:

- the same seed gives the same sample;
- every crop keeps its label;
- every style draws ink;
- the stamp is never the pen's colour;
- printed lines come with either label, and no crop shows the other party's signature;
- each copier method turns grey the way it says;
- each crop kind moves the box the way it says;
- the ink mask stays on the strokes after each kind of damage;
- the splits are stable;
- an `above_name` crop never reaches the printed name, and a one-kind run never falls back to another kind;
- the command writes, appends and refuses to overwrite.
