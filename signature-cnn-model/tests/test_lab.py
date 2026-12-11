"""The Lab input on drawn crops: no real signature or contract is used."""

import cv2
import numpy as np
import pytest

from sigcnn.lab import INPUT_H, INPUT_W, to_input


def _paper(h=300, w=900, colour=(250, 250, 248)):
    return np.full((h, w, 3), colour, np.uint8)


def _stroke(image, rgb, thickness=5):
    xs = np.linspace(80, image.shape[1] - 80, 300)
    ys = image.shape[0] / 2 + 60 * np.sin(xs / 25)
    cv2.polylines(image, [np.stack([xs, ys], axis=1).astype(np.int32)], False, rgb, thickness)
    return image


def test_paper_is_zero_and_the_darkest_ink_one():
    x, _ = to_input(_stroke(_paper(), (10, 10, 10)))
    assert x.shape == (3, INPUT_H, INPUT_W) and x.dtype == np.float32
    assert x[0, 2, 2] == pytest.approx(0.0, abs=1e-3)  # paper
    assert x[0].max() == pytest.approx(1.0, abs=1e-3)  # the stroke


def test_a_blank_crop_is_not_stretched_into_ink():
    noisy = np.clip(_paper().astype(int) + np.random.default_rng(0).integers(-3, 4, (300, 900, 3)), 0, 255)
    x, colour = to_input(noisy.astype(np.uint8))
    assert x[0].max() < 0.3 and not colour


def test_black_ink_on_a_colour_scan_has_no_colour():
    x, colour = to_input(_stroke(_paper(), (15, 15, 20)))
    assert not colour and not x[1:].any()


@pytest.mark.parametrize("pen", [(20, 40, 150), (170, 30, 45)])  # the generator's blue pen, a red stamp's colour
def test_coloured_ink_has_colour(pen):
    x, colour = to_input(_stroke(_paper(), pen))
    assert colour and np.abs(x[1:]).max() > 0.5


def test_a_photos_colour_cast_is_not_colour():
    # Yellowish paper under warm light, black pen: the paper's own colour is taken off before colour is measured.
    x, colour = to_input(_stroke(_paper(colour=(235, 220, 180)), (20, 18, 15)))
    assert not colour


def test_the_crop_keeps_its_proportions_and_the_padding_is_paper():
    tall = _stroke(_paper(h=600, w=600), (10, 10, 10))  # square: fits the height, padded left and right
    x, _ = to_input(tall)
    assert not x[:, :, :100].any() and not x[:, :, -100:].any()
    assert x[0, :, 128:256].max() > 0.9


def test_only_uint8_rgb_crops_are_taken():
    with pytest.raises(ValueError):
        to_input(np.zeros((10, 10), np.uint8))
