import random

import numpy as np
import pytest

from sigcrop.config import GeneratorConfig
from sigcrop.crop import choose, ideal, propose
from sigcrop.damage import binarize, damage
from sigcrop.generate import MIN_INK_CONTRAST, main, make_sample, split_of
from sigcrop.ink import delta_e, pick_pen, pick_stamp
from sigcrop.scene import build_scene, sample_party
from sigcrop.sheet import contact_sheet
from sigcrop.signature import make_signature

CFG = GeneratorConfig()
STYLES = list(CFG.style_weights)


def test_a_sample_depends_on_its_seed_only():
    a_image, a_record = make_sample(11, CFG)
    b_image, b_record = make_sample(11, CFG)
    assert np.array_equal(a_image, b_image) and a_record == b_record
    c_image, _ = make_sample(12, CFG)
    assert c_image.shape != a_image.shape or not np.array_equal(a_image, c_image)


@pytest.mark.parametrize("seed", range(30))
def test_every_crop_keeps_its_label(seed):
    image, record = make_sample(seed, CFG)
    assert image.dtype == np.uint8 and image.ndim == 3 and image.shape[2] == 3
    assert max(image.shape[:2]) <= CFG.max_side_px
    if record["signed"]:
        assert record["visible_ink"] >= CFG.min_visible_ink
        assert record["ink_contrast"] >= MIN_INK_CONTRAST
        assert record["target"]["style"] in STYLES
    else:
        assert record["target"]["style"] is None and record["cut"] == []
    assert record["neighbour_ink"] <= CFG.max_neighbour_ink
    assert "name" not in record["target"] and "name" not in record["neighbour"]


@pytest.mark.parametrize("style", STYLES)
def test_every_style_draws_ink_tight_round_it(style):
    rng = random.Random(3)
    alpha = make_signature(rng, style, "Andi Pratama Wijaya")
    assert alpha.dtype == np.float32 and 0.0 <= alpha.min() and alpha.max() <= 1.0
    assert alpha.max() > 0.5
    assert alpha[:, :2].max() < 0.3 and alpha[:2].max() < 0.3  # a few pixels of paper round the ink, no more


def test_a_stamp_is_never_the_pens_colour():
    rng = random.Random(0)
    for _ in range(300):
        pen = pick_pen(rng)
        assert delta_e(pick_stamp(rng, pen, CFG), pen) >= CFG.stamp_pen_delta_e


def test_same_colour_stamps_only_when_asked():
    cfg = GeneratorConfig(p_same_colour=1.0)
    rng = random.Random(0)
    pen = (20, 40, 150)
    assert delta_e(pick_stamp(rng, pen, cfg), pen) < 15


def test_the_crop_kinds_move_the_box_the_way_they_say():
    space = (100.0, 100.0, 300.0, 200.0)
    x0, y0, x1, y1 = ideal(space)
    assert (x0, y0, x1, y1) == (80.0, 70.0, 320.0, 205.0)
    rng = random.Random(1)
    for _ in range(50):
        down = propose(rng, "shift_down", space)
        up = propose(rng, "shift_up", space)
        narrow = propose(rng, "narrow", space)
        short = propose(rng, "short", space)
        wide = propose(rng, "wide", space)
        assert down[1] > y0 + 0.1 * (y1 - y0)
        assert up[3] < y1 - 0.1 * (y1 - y0)
        assert narrow[2] - narrow[0] < 0.85 * (x1 - x0)
        assert short[3] - short[1] < 0.65 * (y1 - y0)
        assert wide[2] - wide[0] > 1.4 * (x1 - x0)


def _masks():
    target = np.zeros((300, 600), np.float32)
    other = np.zeros((300, 600), np.float32)
    target[120:170, 150:260] = 1.0  # the signature, in the target's space
    other[120:170, 420:540] = 1.0  # the neighbour's, in the next column
    return (120.0, 80.0, 300.0, 200.0), target, other


def test_a_signed_crop_always_shows_enough_of_the_signature():
    space, target, other = _masks()
    rng = random.Random(5)
    for _ in range(200):
        crop = choose(rng, CFG, space, target, other, signed=True)
        assert crop is not None and crop.visible_ink >= CFG.min_visible_ink
        x0, y0, x1, y1 = crop.box
        assert target[y0:y1, x0:x1].sum() / target.sum() == pytest.approx(crop.visible_ink, abs=1e-3)


@pytest.mark.parametrize("signed", [True, False])
def test_no_crop_shows_the_other_partys_signature(signed):
    # Not even a signed one: two signatures in view must not be what tells signed from unsigned.
    space, target, other = _masks()
    rng = random.Random(6)
    cfg = GeneratorConfig(crop_kinds={"wide": 1.0})
    for _ in range(100):
        crop = choose(rng, cfg, space, target if signed else np.zeros_like(target), other, signed=signed)
        assert crop is not None and crop.neighbour_ink <= CFG.max_neighbour_ink


def test_printed_lines_in_the_space_come_with_either_label():
    rng = random.Random(9)
    marks = {True: set(), False: set()}
    for _ in range(400):
        party = sample_party(rng, CFG, rng.choice(["vendor", "employee"]), True, "scan_gray")
        marks[party.signed].add(party.space_mark)
    assert marks[True] == marks[False] == set(CFG.space_marks)


@pytest.mark.parametrize("method", list(CFG.bw_methods))
def test_a_copier_turns_grey_black_and_white(method):
    grey = np.full((64, 64), 255, np.uint8)
    grey[:, :32] = 128  # a mid-grey patch, like a meterai
    grey[:, 60:] = 10  # ink
    dark, how = binarize(grey, method, random.Random(1))
    assert dark.dtype == bool and how["bw"] == method
    assert not dark[:, 33:59].any() and dark[:, 61:].all()  # paper white, ink black
    patch = dark[:, 2:30].mean()
    if method == "threshold":
        assert patch in (0.0, 1.0)  # one level: all black or all white
    else:
        assert 0.15 < patch < 0.85  # dots


def test_a_cut_side_is_reported():
    space, target, other = _masks()
    cfg = GeneratorConfig(crop_kinds={"narrow": 1.0})
    rng = random.Random(2)
    cuts = [choose(rng, cfg, space, target, other, signed=True).cut for _ in range(40)]
    assert any("left" in c or "right" in c for c in cuts)


@pytest.mark.parametrize("mode", list(CFG.mode_weights))
def test_damage_keeps_the_ink_mask_on_the_ink(mode):
    for seed in range(40):
        rng = random.Random(seed)
        scene = build_scene(rng, CFG, mode)
        if scene.target.signed and not scene.target.faint:
            break
    page = damage(scene, mode, rng)
    grey = page.image.mean(axis=2)
    assert page.target_ink.shape == grey.shape
    on = page.target_ink > 0.5 * page.target_ink.max()  # a shrunk thin stroke keeps less than full alpha
    assert on.sum() > 15
    dark = np.median(grey) - grey
    here = dark[on].mean()
    assert here > 10
    for dy, dx in ((0, 6), (6, 0), (0, -6), (-6, 0)):  # the mask lies on the strokes, not beside them
        assert here > np.roll(dark, (dy, dx), axis=(0, 1))[on].mean() + 3
    x0, y0, x1, y1 = page.space
    h, w = grey.shape
    assert 0 <= x0 < x1 <= w + 2 and -2 <= y0 < y1 <= h + 2


def test_splits_are_stable_and_about_80_10_10():
    names = [split_of(s) for s in range(3000)]
    assert names == [split_of(s) for s in range(3000)]
    share = {k: names.count(k) / len(names) for k in ("train", "val", "test")}
    assert share["train"] == pytest.approx(0.8, abs=0.03) and share["val"] == pytest.approx(0.1, abs=0.02)


def test_the_command_writes_crops_labels_and_a_sheet(tmp_path, capsys):
    out = tmp_path / "crops"
    assert main(["--out", str(out), "--count", "6", "--workers", "1", "--seed", "4"]) == 0
    rows = (out / "labels.csv").read_text(encoding="utf-8").splitlines()
    assert rows[0] == "id,file,signed,split,side,mode,crop" and len(rows) == 7
    assert len(list((out / "images").glob("*.png"))) == 6
    assert len((out / "manifest.jsonl").read_text(encoding="utf-8").splitlines()) == 6
    assert main(["--out", str(out), "--count", "2", "--workers", "1"]) == 2  # never overwrites a run
    assert main(["--out", str(out), "--count", "2", "--workers", "1", "--start", "6"]) == 0
    assert len((out / "labels.csv").read_text(encoding="utf-8").splitlines()) == 9
    assert contact_sheet(out, 8, 4, 0).size[0] > 0


ABOVE = GeneratorConfig(crop_kinds={"above_name": 1.0}, fallback_kind=None)


def test_an_above_the_name_box_stops_at_the_name():
    space = (100.0, 100.0, 300.0, 200.0)
    rng = random.Random(4)
    for _ in range(50):
        box = propose(rng, "above_name", space, name_top=185.0)
        assert box[3] <= 185.0 and box[1] < 140.0
    with pytest.raises(ValueError):
        propose(rng, "above_name", space)


@pytest.mark.parametrize("seed", range(12))
def test_above_the_name_crops_leave_the_printed_name_out(seed):
    rng = random.Random(seed)
    mode = "digital"  # no warp beyond scaling: the name box is exact
    scene = build_scene(rng, ABOVE, mode)
    page = damage(scene, mode, rng, ABOVE)
    crop = choose(rng, ABOVE, page.space, page.target_ink, page.other_ink, scene.target.signed, page.name_box[1])
    if crop is None:  # redrawn in a real run, never another kind
        return
    assert crop.kind == "above_name"
    x0, y0, x1, y1 = crop.box
    assert y1 <= page.name_box[1] + 1  # the name line starts below the crop


def test_a_one_kind_run_never_falls_back_to_another_kind():
    kinds = {make_sample(seed, ABOVE)[1]["crop"] for seed in range(10)}
    assert kinds == {"above_name"}


def test_the_command_takes_crop_kinds(tmp_path):
    out = tmp_path / "above"
    assert main(["--out", str(out), "--count", "3", "--workers", "1", "--crop-kinds", "above_name=1", "--no-fallback"]) == 0
    rows = (out / "labels.csv").read_text(encoding="utf-8").splitlines()[1:]
    assert {r.split(",")[-1] for r in rows} == {"above_name"}
    assert main(["--out", str(tmp_path / "x"), "--count", "1", "--crop-kinds", "nope=1"]) == 2
