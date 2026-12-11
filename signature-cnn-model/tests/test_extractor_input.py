"""The extractor's copy of `to_input` (ocr-analysis/apps/extractor/.../signature/model.py) must stay equal to the
training code's: the model only works on inputs made the same way. Skipped where the extractor is not installed."""

import numpy as np
import pytest

from sigcnn.lab import to_input

extractor = pytest.importorskip("contract_extractor.signature.model")


@pytest.mark.parametrize("seed", range(6))
def test_the_extractor_makes_the_same_input(seed):
    rng = np.random.default_rng(seed)
    h, w = rng.integers(40, 400), rng.integers(80, 900)
    crop = np.full((h, w, 3), rng.integers(200, 256, 3), np.uint8)
    for _ in range(rng.integers(0, 6)):
        colour = tuple(int(c) for c in rng.integers(0, 256, 3))
        p = rng.integers(0, [w, h, w, h])
        import cv2

        cv2.line(crop, (int(p[0]), int(p[1])), (int(p[2]), int(p[3])), colour, int(rng.integers(1, 6)))
    ours, colour_ours = to_input(crop)
    theirs, colour_theirs = extractor.to_input(crop)
    assert colour_ours == colour_theirs
    np.testing.assert_array_equal(ours, theirs)
    assert (extractor.INPUT_H, extractor.INPUT_W) == ours.shape[1:]
