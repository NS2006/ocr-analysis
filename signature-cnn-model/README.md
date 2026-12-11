# signature-cnn-model

A small CNN that tells whether a crop of a signing space (the employee's or the vendor's) is signed. It is meant to
run locally next to the ink check, so fewer signature crops go to Claude. **Status: architecture only.** Crop
preparation, training and export to ONNX come next.

**Synthetic data only.** Train and tune it on the generator's contracts (`contract-pdf-generator/output*`), never on
real contracts: a signature is personal data.

## Input: Lab, three channels (`sigcnn/lab.py`)

An RGB crop is white-balanced on its paper, letterboxed to 128 x 384 and turned into:

| Channel | Meaning |
| --- | --- |
| 0, ink | Lightness turned round: paper 0, the darkest ink 1 |
| 1, a | Green to red, paper at 0, scaled to about [-2, 2] |
| 2, b | Blue to yellow, paper at 0, scaled to about [-2, 2] |

`has_colour` is false when less than 5% of the ink is clearly coloured (a grey or black-and-white scan, or only black
ink); channels 1 and 2 are then 0 and the colour stream gets no weight.

## Architecture (`sigcnn/model.py`), about 143k parameters

| Stage | Shape stream (ink) | Colour stream (a, b) |
| --- | --- | --- |
| Input | 1 x 128 x 384 | 2 x 128 x 384 |
| 1 | Conv 3x3, 16, BN, ReLU, MaxPool | Conv 3x3, 8, BN, ReLU, MaxPool |
| 2 | Conv 3x3, 32, BN, ReLU, MaxPool | Conv 3x3, 16, BN, ReLU, MaxPool, Conv 1x1, 32, BN |
| Out | 32 x 32 x 96 | 32 x 32 x 96 |

**Adaptive stream fusion** (after APRF in LitePulse): one quality estimator (1x1 Conv 32 -> 16, ReLU, 1x1 Conv 16 -> 1),
shared by both streams, scores each stream at every position; a softmax across the two gives trust weights that sum
to 1 (colour forced to 0 without colour); each stream is scaled by its weight and the two are concatenated (64 x 32 x
96).

**Trunk and head:** Conv 3x3 64 (twice), MaxPool, Conv 3x3 96, then average and max pooling (192), Dropout 0.3,
Linear 192 -> 32, ReLU, Linear 32 -> 1: the logit of P(signed). `SignatureOutput.colour_trust` tells how far colour
decided a crop.

**Training-only heads:** each stream also answers alone (Linear 64 -> 1 on its pooled features), so the gate can
never leave a stream untrained.

## Loss (`sigcnn/losses.py`)

    L = BCE(z, y) + 0.3 * [BCE(z_shape, y) + m * BCE(z_colour, y)] + 0.1 * mean_r E[ w_r * (p_r - sg[p])^2 ]

`m` is 1 when the crop has colour; `w_r` a stream's trust averaged over the crop, detached so the gate is not taught
to drop a stream that disagrees; `sg` stop-gradient. Agreement is on probabilities, and kept small, because shape and
colour see different clues.

## Set up and run the tests

The repository's root `.venv` runs this folder. It already has OpenCV and NumPy from `requirements.txt`. Add torch
once, in its CUDA 12.6 build, so training can use the laptop's GPU (RTX 3050, driver 566 = CUDA 12.7; the cu128 and
cu130 builds need a newer driver). `filelock` and `setuptools` are pinned past the versions on PyTorch's index, which
have known advisories (OSV, 2026-12-10):

    .venv/Scripts/python -m pip install "torch==2.14.1+cu126" "filelock==4.4.2" "setuptools==84.2.1" --index-url https://download.pytorch.org/whl/cu126 --extra-index-url https://pypi.org/simple

Then:

    cd signature-cnn-model
    ../.venv/Scripts/python -m pytest

Deployment needs neither torch nor a GPU: the trained model is exported to ONNX and runs in `onnxruntime` on the CPU,
which the extractor already ships.

## Train

On the crops from [`signature-crop-generator/`](../signature-crop-generator/README.md), from this folder:

    ../.venv/Scripts/python -m sigcnn.train --crops ../signature-crop-generator/data/crops --ids 0-9999 --out runs/first-10k

- **Split:** it trains on the generator's `train` split and validates on `val` + `test`, about 80/20 by seed, so a crop
  never changes sides when more ids are added.
- **Cache:** crops are converted to model inputs once and cached as uint8 in `data/` (1.5 GB per 10,000).
- **Colour dropout:** 20% of training crops lose their colour, so the shape stream learns to decide alone.
- **Settings:** AdamW, one-cycle learning rate up to 2e-3, batch 128, mixed precision on the GPU.
- **Output in `runs/<name>/`:** `metrics.jsonl` per pass, `best.pt` (highest validation AUC) and `last.pt`,
  `predictions.csv`, and `summary.json` with errors by page mode, crop kind, side, style, stamp, meterai, printed line
  and colour.

First run, 2026-12-10: ids 0–9,999 (7,997 train, 2,003 val), 30 passes, about 23 s each on the RTX 3050.

- **Best pass 24:** accuracy 97.75%, AUC 0.997. Errors: 29 signed read unsigned, 16 unsigned read signed.
- **Unsigned read signed** is mostly round stamps (13 of 16) and the meterai (7).
- **Signed read unsigned** is mostly in crops shifted up or down, where the signature is cut (5.5–6% errors against
  1.1% for good crops).
- **Not overfitting:** validation loss stayed flat while training loss kept falling, so more crops should help.

Full run, 2026-12-10 (`--ids 0-99999 --epochs 12 --workers 12 --out runs/full-100k`): all 100,000 crops, half with
the name inside the crop and half with the signing space above the name (ids 50,000 and up), 79,831 train and 20,169
val, both variants in both at about 80/20. The cache is a 14.7 GB memmap built in 383 s; each pass took about 5.6 min
on the RTX 3050, so 12 passes took about 70 min.

- **Best pass 12:** accuracy 99.26%, AUC 0.9994. Errors: 97 signed read unsigned, 52 unsigned read signed.
- **By variant:** name inside the crop 99.16%, signing space above the name 99.36%.
- **Sure and wrong** (what the `first` mode trusts): at 0.95/0.05 the model is sure of 98.5% of crops, with 7 wrong
  signed and 48 wrong unsigned; at 0.99/0.01 it is sure of 96.9%, with 3 and 26.
- **Hardest slices:** meterai 2.7% errors, black-and-white scans 1.7%, round stamps 1.5%, signed initials 1.4%.
- **Colour trust** fell to about 0.09: the model decides almost entirely from the shape of the strokes.

A check on the 12 real contracts (both signatures signed, owner confirmed) gave 24 of 24 signed, lowest 0.958. The
crops were cut locally with Claude off and scored on the laptop, never opened. This is a check only: real contracts
are never used to train or tune.

## Export and use in the extractor

    ../.venv/Scripts/python -m sigcnn.export runs/full-100k/best.pt ../ocr-analysis/apps/extractor/models/signature-cnn.onnx

- **Export:** writes the ONNX model (inference head only, about 570 KB) and a `.json` beside it (checkpoint, pass,
  validation numbers, SHA-256). It checks onnxruntime against torch (gap 6e-8 on the first model). Needs the `onnx`
  package, in the root `.venv` only.
- **Extractor:** `contract_extractor/signature/model.py` runs it in onnxruntime on the CPU; the extractor never imports
  torch. Its `to_input` is a copy of `sigcnn.lab.to_input`, and `tests/test_extractor_input.py` checks the two stay
  equal.
- **Modes:** `signature_model.mode` in the extractor config, or `SIGNATURE_MODEL` for the website:
  - `off`: the extractor config's default (the CLI). The website runs `first` unless `SIGNATURE_MODEL` says otherwise
    (owner 2026-12-11), with the model file `apps/extractor/models/signature-cnn.onnx` kept in git.
  - `shadow`: logs the chance per signing space (`log.tanda_tangan.cnn`, `log.tanda_tangan_vendor.cnn`).
  - `assist`: also settles a local reading that is not sure when the model is (0.95 or more, or 0.05 or less): it
    decides an undecided one (`signature_from_cnn`) or confirms one it agrees with (`signature_cnn_agrees`), before any
    crop goes to Claude. It never overrules a local signed or unsigned.
  - `first` (owner 2026-12-10): the model decides every signing space it is sure of (`signature_by_cnn`). A model
    that is not sure (`signature_cnn_unsure`), or cannot run, sends the crop to Claude, or leaves it yellow without
    Claude. The local ink check's verdict plays no part (owner 2026-12-11; until then it raised an alarm when it
    clearly read the opposite, which fired 4 times on the 973, each time against a right model reading); it is only
    logged (`lokal`). Nor does it choose the signing area: the detector offers every area the layout gives (above
    each printed name, wider for a short name, up to the vendor's own label), the model reads each, and the most
    signature-like counts (`cnn_area` in the log); a crop for Claude shows that area. A signed signature field stays
    signed, since it can be invisible on the page.
- **Crop:** the same box as Claude's crop (the ROI plus 10% each side, 30% above, 5% below), cut from the colour page
  straightened like the grey one.

## Next

1. Crops: cut the signing spaces from the synthetic benchmark runs (positions from the logs, labels from the ground
   truth), in colour, with some margin for shifting them in training.
2. Generator: done in [`signature-crop-generator/`](../signature-crop-generator/README.md) (pen and stamp always in
   different colours, six signature styles, imperfect crops).
3. Training from scratch (first run done, see Train): augmentation (shift, scale, rotation, blur, JPEG, fainter ink, hue turned for the whole crop,
   colour dropout), first dataset to train, second dataset held out.
4. Export to ONNX for the extractor: done (see Export).
5. Train on all 100,000 crops: done (see Train), exported to the extractor (the first model is kept as
   `signature-cnn-10k.onnx`). Tested on the 973 synthetic scans and photos through the extractor, `first` mode with Claude on, against
   the same run without the CNN (2026-12-10, `img-claude-page-1210-cnn` vs `img-claude-page-1210-heading` in
   `ocr-benchmark/runs/`):

   | | Without the CNN | CNN first |
   | --- | --- | --- |
   | Files fully correct (all fields) | 915 (94.0%) | 945 (97.1%) |
   | Files with nothing to check | 879 | 918 |
   | Employee signature correct / yellow / wrong but green | 940 / 35 / 4 | 956 / 12 / 5 |
   | Vendor signature correct / yellow / wrong but green | 947 / 26 / 3 | 962 / 6 / 5 |
   | Unsigned read as signed, green | 1 | 0 |
   | Signed read as unsigned, green | 6 | 10 |
   | Signature crops sent to Claude | 758 | 19 |
   | Claude tokens | 19.11M | 16.89M (-12%) |
   | Worker time | 62,481 s | 57,384 s (-8%) |

   Of 1,946 signing spaces, 1,932 had a signing space to crop. The model was sure of 1,917: 1,908 right and 9 wrong,
   every one a signed block read unsigned. The alarm (since removed) sent 4 of the 1,917 to Claude, all of them right
   model readings (3 confirmed, 1 left yellow). The 15 it was not sure of went to Claude: 11 right, 3 yellow, 1
   wrong. The 14 without a signing space stayed yellow (9 of them because the ink check could not settle two
   printed names).
6. Signing area chosen without the ink check, and the NIK read locally only (owner 2026-12-11), rerun on the 973
   (`img-claude-page-1211-niklocal`): files fully correct 945 to 952 (97.8%), signatures yellow 18 to 8, signature
   crops 19 to 15, wrong but green on signatures 10 to 10 (9 signed read unsigned, 1 unsigned read signed). The extra
   layout areas found a signature the usual area missed 4 times, all right; once the usual area was sure empty, a wider
   one unsure, and Claude read that crop as signed (wrong). NIK: yellow 4 to 21, correct 968 to 967, wrong but green
   1 to 1. Next: why the model misses the 9 signed blocks (cut crop, faint ink, meterai).
