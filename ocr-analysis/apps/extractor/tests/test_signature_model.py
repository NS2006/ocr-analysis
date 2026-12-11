"""The signature CNN in the flow (settings.signature_model): its input, its crop, and what it may decide."""

import os

import cv2
import numpy as np
import pytest
from typer.testing import CliRunner

from contract_extractor import cli, pipeline
from contract_extractor.common.config import Settings, SignatureModelSettings
from contract_extractor.common.models import FileResult, SignatureStatus
from contract_extractor.document.ocr.preprocess import deskew, deskew_region
from contract_extractor.extractor_method.llm.base import ImageAnswer
from contract_extractor.scoring import Level
from contract_extractor.signature import model as signature_model
from contract_extractor.signature.model import (
    DEFAULT_MODEL_PATH,
    INPUT_H,
    INPUT_W,
    SignatureGuess,
    SignatureModelUnavailable,
    load_signature_model,
    to_input,
)
from contract_extractor.signature.signature import SignatureResult

FILE = "Budi Santoso - 1 Januari 2026 - 31 Desember 2026.pdf"
ROI = (0.5, 0.6, 0.8, 0.7)


class FakeModel:
    def __init__(self, signed: float | Exception):
        self.signed, self.crops = signed, []

    def guess(self, rgb):
        self.crops.append(rgb)
        if isinstance(self.signed, Exception):
            raise self.signed
        return SignatureGuess(self.signed, False)


class FakeExtractor:
    name = "fake-llm"

    def __init__(self, answer: ImageAnswer):
        self.answer, self.crops = answer, []

    def read_image(self, task, png):
        self.crops.append(task)
        return self.answer


def _images(native: bool = False, angle: float = 0.0) -> pipeline._SignatureImages:
    page = np.full((700, 500), 255, np.uint8)
    colour = np.full((700, 500, 3), 255, np.uint8)
    return pipeline._SignatureImages(native, page, page, [], None, colour, angle)


def _judge(local, clear, signed, mode="assist", native=False, extractor=None, side=pipeline._EMPLOYEE):
    result = FileResult(file=FILE)
    found = SignatureResult(local, "pixels", "nama", clear, 0.5, roi=ROI)
    model = FakeModel(signed)
    cnn = pipeline._Cnn(model, SignatureModelSettings(mode=mode))
    level = pipeline._judge_side(result, found, _images(native), 5, extractor, side, cnn)
    return result, level, model


def test_the_input_is_letterboxed_ink_and_colour_only_when_the_ink_is_coloured():
    crop = np.full((100, 600, 3), 250, np.uint8)
    cv2.line(crop, (50, 50), (550, 60), (0, 0, 0), 4)
    x, has_colour = to_input(crop)
    assert x.shape == (3, INPUT_H, INPUT_W) and x.dtype == np.float32
    assert not has_colour and x[1:].max() == 0 and x[0].max() > 0.9
    assert x[0, :, :][:10].max() == 0  # the padding above a wide crop is paper
    cv2.line(crop, (50, 50), (550, 60), (200, 40, 30), 4)  # red pen
    assert to_input(crop)[1]
    with pytest.raises(ValueError):
        to_input(crop[..., 0])


@pytest.mark.parametrize("angle", [0.0, 2.5, -4.0])
@pytest.mark.parametrize("channels", [1, 3])
def test_a_straightened_region_is_the_same_as_cutting_it_from_the_straightened_page(angle, channels):
    rng = np.random.default_rng(1)
    # smooth like a page: OpenCV's fixed-point sampling may round a sub-pixel position differently when only the region
    # is computed, which white noise turns into a few grey levels on about 1% of pixels, a page into at most one
    page = cv2.GaussianBlur(rng.integers(0, 256, (400, 300) if channels == 1 else (400, 300, 3), dtype=np.uint8), (0, 0), 3)
    whole = deskew(page, angle) if channels == 1 else cv2.warpAffine(
        page, cv2.getRotationMatrix2D((150, 200), -angle, 1.0), (300, 400), flags=cv2.INTER_LINEAR,
        borderValue=(255, 255, 255),
    ) if abs(angle) >= 0.1 else page  # fmt: skip
    got = deskew_region(page, angle, 40, 250, 220, 330)
    assert got.shape[:2] == (80, 180)
    assert np.abs(got.astype(int) - whole[250:330, 40:220].astype(int)).max() <= 1


def test_the_cnn_crop_is_the_extractor_crop_box_of_the_colour_page():
    images = _images()
    crop = pipeline._colour_crop(images, ROI)
    x0, top, x1, bottom = pipeline._crop_box(ROI)
    assert crop.shape == (round(bottom * 700) - int(top * 700), round(x1 * 500) - int(x0 * 500), 3)


@pytest.mark.parametrize("side", [pipeline._EMPLOYEE, pipeline._VENDOR])
def test_assist_decides_an_undecided_reading_when_it_is_sure(side):
    result, level, _ = _judge(SignatureStatus.UNCERTAIN, False, 0.99, side=side)
    assert getattr(result, side.status) is SignatureStatus.SIGNED and level is Level.GREEN
    assert result.log.alasan == [side.prefix + "signature_from_cnn"]
    assert result.confidence[side.key] == 0.99 and getattr(result.log, side.log).cnn == 0.99

    result, level, _ = _judge(SignatureStatus.UNCERTAIN, False, 0.02, side=side)
    assert getattr(result, side.status) is SignatureStatus.UNSIGNED and result.confidence[side.key] == 0.98


def test_assist_confirms_an_unsure_reading_it_agrees_with_and_no_crop_goes_to_the_extractor():
    extractor = FakeExtractor(ImageAnswer(status="signed", confidence=0.99))
    result, level, _ = _judge(SignatureStatus.SIGNED, False, 0.98, extractor=extractor)  # not clear on a scan
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.SIGNED, Level.GREEN, ["signature_cnn_agrees"])
    assert extractor.crops == []
    # an unsigned text-layer page, where an e-signature can look like no ink
    result, level, _ = _judge(SignatureStatus.UNSIGNED, True, 0.01, native=True, extractor=extractor)
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.UNSIGNED, Level.GREEN, ["signature_cnn_agrees"])
    # a text-layer page read signed but not clear: no crop goes to the extractor for it, the CNN still confirms it
    result, level, _ = _judge(SignatureStatus.SIGNED, False, 0.97, native=True, extractor=extractor)
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.SIGNED, Level.GREEN, ["signature_cnn_agrees"])
    assert extractor.crops == []


def test_assist_never_overrules_a_local_reading_it_disagrees_with():
    extractor = FakeExtractor(ImageAnswer(status="unclear", confidence=0.5))
    result, level, _ = _judge(SignatureStatus.SIGNED, False, 0.01, extractor=extractor)
    assert result.status_ttd is SignatureStatus.SIGNED and "signature_not_clear" in result.log.alasan
    assert extractor.crops and result.log.tanda_tangan.cnn == 0.01  # the extractor's crop goes as before
    result, level, _ = _judge(SignatureStatus.SIGNED, False, 0.01)  # without the extractor: the local level stays
    assert (result.status_ttd, level) == (SignatureStatus.SIGNED, Level.YELLOW)


@pytest.mark.parametrize(
    "local, clear, signed, mode",
    [
        (SignatureStatus.UNCERTAIN, False, 0.5, "assist"),  # the CNN is not sure either
        (SignatureStatus.UNCERTAIN, False, 0.99, "shadow"),  # shadow only records
        (SignatureStatus.SIGNED, True, 0.01, "assist"),  # a clear local reading is not the CNN's to change
    ],
)
def test_the_cnn_is_only_recorded_when_it_may_not_decide(local, clear, signed, mode):
    result, _, model = _judge(local, clear, signed, mode)
    assert result.status_ttd is local and not any("cnn" in r for r in result.log.alasan)
    assert result.log.tanda_tangan.cnn == signed and len(model.crops) == 1


def test_a_failing_cnn_leaves_the_local_reading():
    result, level, _ = _judge(SignatureStatus.UNCERTAIN, False, RuntimeError("boom"))
    assert (result.status_ttd, level, result.log.tanda_tangan.cnn) == (SignatureStatus.UNCERTAIN, Level.YELLOW, None)


def test_the_cnn_is_off_by_default():
    assert pipeline._signature_cnn(Settings()) is None


def test_a_missing_model_file_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("SIGNATURE_MODEL_PATH", raising=False)
    monkeypatch.setattr(signature_model, "DEFAULT_MODEL_PATH", tmp_path / "none.onnx")
    with pytest.raises(SignatureModelUnavailable):
        load_signature_model(tmp_path / "missing.onnx")
    bad = tmp_path / "bad.onnx"
    bad.write_bytes(b"not a model")
    with pytest.raises(SignatureModelUnavailable):
        load_signature_model(bad)


def test_the_cli_checks_the_model_on_start_and_only_knows_three_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("SIGNATURE_MODEL_PATH", str(tmp_path / "missing.onnx"))
    monkeypatch.setattr(signature_model, "DEFAULT_MODEL_PATH", tmp_path / "none.onnx")
    cli._check_signature_model(Settings())  # off: nothing to load
    with pytest.raises(SignatureModelUnavailable):
        cli._check_signature_model(Settings(signature_model=SignatureModelSettings(mode="shadow")))
    assert cli._mode(" Assist ") == "assist"
    with pytest.raises(ValueError):
        cli._mode("maybe")
    outcome = CliRunner().invoke(cli.app, ["run", str(tmp_path), "--signature-model", "assist", "-o", str(tmp_path / "out")])
    assert outcome.exit_code == 2 and "signature model not found" in outcome.output


@pytest.mark.skipif(not DEFAULT_MODEL_PATH.is_file() and not os.environ.get("SIGNATURE_MODEL_PATH"), reason="no model file")
def test_the_exported_model_reads_a_crop():
    model = load_signature_model(None)
    blank = np.full((150, 450, 3), 255, np.uint8)
    guess = model.guess(blank)
    assert 0.0 <= guess.signed <= 1.0 and not guess.colour


# CNN-first mode (owner 2026-12-10): the CNN decides; the local ink check's verdict plays no part (owner 2026-12-11).
@pytest.mark.parametrize("side", [pipeline._EMPLOYEE, pipeline._VENDOR])
@pytest.mark.parametrize(
    "local, clear, signed, status",
    [
        (SignatureStatus.UNCERTAIN, False, 0.99, SignatureStatus.SIGNED),
        (SignatureStatus.SIGNED, True, 0.99, SignatureStatus.SIGNED),
        (SignatureStatus.UNSIGNED, False, 0.99, SignatureStatus.SIGNED),
        (SignatureStatus.UNSIGNED, True, 0.98, SignatureStatus.SIGNED),  # a clear local opposite raises no alarm
        (SignatureStatus.SIGNED, True, 0.02, SignatureStatus.UNSIGNED),
        (SignatureStatus.SIGNED, False, 0.01, SignatureStatus.UNSIGNED),
        (SignatureStatus.UNSIGNED, True, 0.03, SignatureStatus.UNSIGNED),
    ],
)
def test_first_mode_the_cnn_decides_what_it_is_sure_of_whatever_the_ink_check_reads(side, local, clear, signed, status):
    result, level, _ = _judge(local, clear, signed, mode="first", side=side)
    assert (getattr(result, side.status), level) == (status, Level.GREEN)
    assert result.log.alasan == [side.prefix + "signature_by_cnn"]  # the ink rules' doubts are gone
    assert getattr(result.log, side.log).lokal == local.value  # logged only
    assert result.confidence[side.key] == (signed if status is SignatureStatus.SIGNED else round(1 - signed, 4))


@pytest.mark.parametrize(
    "local, clear, signed",
    [
        (SignatureStatus.SIGNED, True, 0.6),  # however sure the ink check is, an unsure CNN asks the extractor
        (SignatureStatus.UNSIGNED, True, 0.4),
        (SignatureStatus.UNCERTAIN, False, 0.3),
    ],
)
def test_first_mode_an_unsure_cnn_goes_to_the_extractor(local, clear, signed):
    result, level, _ = _judge(local, clear, signed, mode="first")
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.UNCERTAIN, Level.YELLOW, ["signature_cnn_unsure"])

    extractor = FakeExtractor(ImageAnswer(status="unsigned", confidence=0.97))
    result, level, _ = _judge(local, clear, signed, mode="first", extractor=extractor)
    assert extractor.crops == [pipeline._EMPLOYEE.task]
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.UNSIGNED, Level.GREEN, ["signature_from_llm"])

    extractor = FakeExtractor(ImageAnswer(status="unclear", confidence=0.5))
    result, level, _ = _judge(local, clear, signed, mode="first", extractor=extractor)
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.UNCERTAIN, Level.YELLOW, ["signature_cnn_unsure"])


def test_first_mode_a_sure_cnn_sends_nothing_to_the_extractor():
    extractor = FakeExtractor(ImageAnswer(status="unsigned", confidence=0.99))
    result, level, _ = _judge(SignatureStatus.UNCERTAIN, False, 0.97, mode="first", extractor=extractor)
    assert (result.status_ttd, level, extractor.crops) == (SignatureStatus.SIGNED, Level.GREEN, [])


def test_first_mode_keeps_a_signed_signature_field_whatever_the_cnn_sees():
    result = FileResult(file=FILE)
    found = SignatureResult(SignatureStatus.SIGNED, "digital", "nama", True, 0.9, roi=ROI)
    cnn = pipeline._Cnn(FakeModel(0.01), SignatureModelSettings(mode="first"))
    level = pipeline._judge_side(result, found, _images(), 5, None, pipeline._EMPLOYEE, cnn)
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.SIGNED, Level.GREEN, [])
    assert result.log.tanda_tangan.cnn == 0.01  # still recorded


def test_first_mode_never_falls_back_to_the_ink_check_when_the_cnn_cannot_run():
    # A failing model (or no colour crop) is a CNN that is not sure: the ink check's clear signed does not decide.
    result, level, _ = _judge(SignatureStatus.SIGNED, True, RuntimeError("boom"), mode="first")
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.UNCERTAIN, Level.YELLOW, ["signature_uncertain"])

    extractor = FakeExtractor(ImageAnswer(status="signed", confidence=0.97))
    result, level, _ = _judge(SignatureStatus.UNSIGNED, True, RuntimeError("boom"), mode="first", extractor=extractor)
    assert extractor.crops == [pipeline._EMPLOYEE.task]
    assert (result.status_ttd, level, result.log.alasan) == (SignatureStatus.SIGNED, Level.GREEN, ["signature_from_llm"])


def test_first_mode_a_signing_space_without_an_area_to_crop_stays_undecided():
    # Two printed names whose areas the detector could not settle: no area, so no CNN and no crop.
    result = FileResult(file=FILE)
    found = SignatureResult(SignatureStatus.UNCERTAIN, None, "nama", False, 0.5)
    extractor = FakeExtractor(ImageAnswer(status="signed", confidence=0.97))
    cnn = pipeline._Cnn(FakeModel(0.99), SignatureModelSettings(mode="first"))
    level = pipeline._judge_side(result, found, _images(), 5, extractor, pipeline._EMPLOYEE, cnn)
    assert (result.status_ttd, level, result.log.alasan, extractor.crops) == (
        SignatureStatus.UNCERTAIN, Level.YELLOW, ["signature_uncertain"], [])


def test_first_mode_without_a_signing_space_stays_as_the_local_check_left_it():
    result = FileResult(file=FILE)
    found = SignatureResult(SignatureStatus.UNCERTAIN, None, None, False, 0.0)  # no anchor: no signing space
    model = FakeModel(0.99)
    cnn = pipeline._Cnn(model, SignatureModelSettings(mode="first"))
    level = pipeline._judge_side(result, found, _images(), 5, None, pipeline._EMPLOYEE, cnn)
    assert (result.status_ttd, level, model.crops) == (SignatureStatus.UNCERTAIN, Level.RED, [])


class AreaModel:
    """A CNN that reads each area it is given in turn."""

    def __init__(self, *signed: float):
        self.signed, self.crops = list(signed), []

    def guess(self, rgb):
        self.crops.append(rgb)
        return SignatureGuess(self.signed[len(self.crops) - 1], False)


AREAS = ((0.5, 0.6, 0.8, 0.7), (0.5, 0.3, 0.8, 0.4))


@pytest.mark.parametrize(
    "chances, status, level, crops",
    [
        ((0.02, 0.99), SignatureStatus.SIGNED, Level.GREEN, 0),  # the signature is in one of the areas
        ((0.01, 0.03), SignatureStatus.UNSIGNED, Level.GREEN, 0),  # every area sure empty
        ((0.02, 0.6), SignatureStatus.UNSIGNED, Level.GREEN, 1),  # unsure somewhere: the crop of that area decides
    ],
)
def test_first_mode_reads_every_area_and_the_most_signature_like_counts(chances, status, level, crops):
    result = FileResult(file=FILE)
    found = SignatureResult(SignatureStatus.UNCERTAIN, None, "nama", False, 0.5, roi=AREAS[0], candidates=2, areas=AREAS)
    model = AreaModel(*chances)
    extractor = FakeExtractor(ImageAnswer(status="unsigned", confidence=0.97))
    cnn = pipeline._Cnn(model, SignatureModelSettings(mode="first"))
    got = pipeline._judge_side(result, found, _images(), 5, extractor, pipeline._EMPLOYEE, cnn)
    assert (result.status_ttd, got, len(extractor.crops), len(model.crops)) == (status, level, crops, 2)
    look = result.log.tanda_tangan
    assert (look.cnn, look.cnn_area) == (max(chances), list(chances))
    assert look.roi == AREAS[1]  # the most signature-like area in every case here, the one a crop shows


def test_first_mode_asks_the_detector_for_ink_free_areas_and_other_modes_do_not():
    assert pipeline._ink_free(pipeline._Cnn(FakeModel(0.5), SignatureModelSettings(mode="first")))
    assert not pipeline._ink_free(pipeline._Cnn(FakeModel(0.5), SignatureModelSettings(mode="assist")))
    assert not pipeline._ink_free(None)
