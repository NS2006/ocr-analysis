"""The period or the title stated past the first page (`_read_past_identity`): read from a later page only when the
identity page gives none, never for the NIK, and a later page leaves the machine only as masked text."""

from datetime import date

import pytest
from helpers import (
    BODY_FILLER,
    EMPLOYEE_NIK,
    IDENTITY_LINES,
    PERIOD_LINES,
    SALARY_LINES,
    flow,
    llm_answer,
    make_pdf,
    signature_extras,
    signature_rows,
)
from test_identity_page import PageReader, page_answer

from contract_extractor import pipeline
from contract_extractor.common.config import ExtractorSettings, Settings
from contract_extractor.common.models import NikStatus, PositionSource, Reader
from contract_extractor.pipeline import EXTRA_ENTITY, EXTRA_PERIOD, EXTRA_POSITION, process_bytes, process_file

FILENAME = "Budi Santoso - 1 Januari 2026 - 31 Desember 2026.pdf"
VENDOR = "PT Contoh Sejahtera"
WEBSITE = Settings(extractor=ExtractorSettings(enabled=True, assist=True))
TITLE_LINE = "Pihak Kedua wajib menjalankan tugasnya sebagai Staf Gudang di lokasi yang ditentukan Pihak Pertama."
TERMS_LINES = [
    "Pasal 4 Jangka Waktu",
    "a. Jangka Waktu : 12 (dua belas) bulan",
    "b. Mulai dan Berakhir Tanggal : 01 Januari 2026 sd 31 Desember 2026",
]


def contract(path, identity: list[str], page2: list[str], page3: list[str]):
    """Five native pages: identity, two clause pages, filler, and the signed closing page."""
    closing = flow(["Pasal 10 Penutup"] + [BODY_FILLER] * 6) + signature_rows(350.0)
    pages = [
        ("text", "\n".join(identity)),
        ("text", "\n".join(page2 + [BODY_FILLER] * 30)),
        ("text", "\n".join(page3 + [BODY_FILLER] * 30)),
        ("text", "\n".join([BODY_FILLER] * 45)),
        ("layout", [(x, y, text) for y, x, text in closing]),
    ]
    return make_pdf(path, pages, {4: signature_extras("annotation")})


@pytest.fixture
def later_terms(tmp_path):
    """The title on page 2 beside the salary, the period on page 3, neither on the identity page."""
    return contract(tmp_path / FILENAME, IDENTITY_LINES, SALARY_LINES + [TITLE_LINE], TERMS_LINES)


def test_period_and_title_are_read_from_the_pages_that_state_them(later_terms):
    result = process_file(later_terms, Settings())
    assert result.log.halaman_tambahan == {EXTRA_PERIOD: 3, EXTRA_POSITION: 2}
    assert (result.tanggal_mulai, result.tanggal_selesai, result.durasi_bulan) == (date(2026, 1, 1), date(2026, 12, 31), 12)
    assert result.log.validasi_nama_file == {"nama": "cocok", "periode": "cocok"}
    assert (result.posisi, result.log.posisi.sumber) == ("Staf Gudang", PositionSource.SENTENCE)
    assert (result.nik, result.log.nik.status) == (EMPLOYEE_NIK, NikStatus.FOUND)  # still from the identity page


def test_the_search_stops_once_both_are_found(later_terms):
    result = process_file(later_terms, Settings())
    # Page 4 is read for the signature score, but never kept for the period once page 3 gave it.
    assert 4 not in result.log.halaman_tambahan.values()


def test_nothing_past_the_identity_page_is_read_when_it_states_both(tmp_path):
    identity = IDENTITY_LINES + PERIOD_LINES + [TITLE_LINE]
    other_terms = ["b. Mulai dan Berakhir Tanggal : 01 Februari 2026 sd 30 April 2026"]
    pdf = contract(tmp_path / FILENAME, identity, SALARY_LINES, other_terms)
    result = process_file(pdf, Settings())
    assert result.log.halaman_tambahan == {}  # the middle pages are read for the signature score only
    assert (result.tanggal_mulai, result.tanggal_selesai) == (date(2026, 1, 1), date(2026, 12, 31))


def test_a_later_page_with_a_conflicting_period_is_not_kept(tmp_path):
    conflicting = ["Mulai dan Berakhir Tanggal : 01 Januari 2026 sd 31 Desember 2026", "berakhir 30 Juni 2026"]
    pdf = contract(tmp_path / FILENAME, IDENTITY_LINES + [TITLE_LINE], SALARY_LINES, conflicting)
    result = process_file(pdf, Settings())
    assert EXTRA_PERIOD not in result.log.halaman_tambahan
    assert result.tanggal_mulai is None


def test_a_native_later_page_goes_to_claude_as_masked_text(later_terms):
    reader = PageReader(text_answer=llm_answer(position="Staf Gudang", position_quote="tugasnya sebagai Staf Gudang"))
    result = process_bytes(later_terms.read_bytes(), FILENAME, WEBSITE, None, reader, VENDOR, page_image=True)
    [payload] = reader.texts
    assert "Mulai dan Berakhir Tanggal" in payload and "tugasnya sebagai Staf Gudang" in payload
    assert EMPLOYEE_NIK not in payload
    assert "7.500.000" not in payload and "Gaji" not in payload  # the salary line beside the title is masked
    assert result.log.komponen_halaman[2][-1] == result.log.komponen_halaman[3][-1] == "fake-llm:masked"
    assert result.log.pembaca is Reader.LLM


def test_a_later_page_is_never_sent_as_an_image_and_its_reading_fills_what_claude_left(later_terms, monkeypatch):
    monkeypatch.setattr(pipeline, "_text_layer_identity", lambda pages: False)  # treat the identity page as a scan
    reader = PageReader(page_answer(start=None, end=None, title=None))
    result = process_bytes(later_terms.read_bytes(), FILENAME, WEBSITE, None, reader, VENDOR, page_image=True)
    [[_identity_only]] = reader.pages
    assert reader.texts == []
    assert (result.tanggal_mulai, result.tanggal_selesai) == (date(2026, 1, 1), date(2026, 12, 31))
    assert result.confidence["periode"] == 1.0
    assert result.posisi == "Staf Gudang"  # the local reading of page 2
    assert not any(c.startswith("fake-llm") for n in (2, 3) for c in result.log.komponen_halaman[n])


# The client or work location past the identity page (the 'claude_page' mode, owner 2026-12-07)

CLIENT_LINES = [
    "Pasal 12 Berakhirnya Hubungan Kerja",
    "Berakhirnya kerjasama Pihak Pertama dengan perusahaan pemberi kerja (PT Contoh Klien Abadi), hal ini dapat terjadi.",
    "Gaji pokok Pihak Kedua sebesar Rp 7.500.000,- dibayarkan setiap tanggal 25.",
    "Uang pisah dihitung 2 kali upah sebulan untuk masa kerja 3 tahun.",
]


def test_a_later_page_naming_the_client_goes_with_every_number_masked(tmp_path):
    identity = IDENTITY_LINES + PERIOD_LINES + [TITLE_LINE]
    pdf = contract(tmp_path / FILENAME, identity, [BODY_FILLER], CLIENT_LINES)
    reader = PageReader(text_answer=llm_answer())
    result = process_bytes(pdf.read_bytes(), FILENAME, WEBSITE, None, reader, VENDOR, page_image=True)
    [context] = reader.contexts
    assert "pemberi kerja (PT Contoh Klien Abadi)" in context.entity_page
    assert not any(ch.isdecimal() for ch in context.entity_page)  # the salary, the dates, every figure
    assert "7.500.000" not in context.entity_page and "[ANGKA]" in context.entity_page
    assert result.log.halaman_tambahan == {EXTRA_ENTITY: 3}
    assert result.log.komponen_halaman[3][-1] == "fake-llm:entitas"
    assert "Contoh Klien" not in reader.texts[0]  # never in the document text itself


def test_no_later_page_is_sought_when_the_identity_page_names_the_work_location(tmp_path):
    identity = IDENTITY_LINES + PERIOD_LINES + [TITLE_LINE, "b. Lokasi Kerja : GUDANG CONTOH - Kota Contoh"]
    pdf = contract(tmp_path / FILENAME, identity, [BODY_FILLER], CLIENT_LINES)
    reader = PageReader(text_answer=llm_answer())
    result = process_bytes(pdf.read_bytes(), FILENAME, WEBSITE, None, reader, VENDOR, page_image=True)
    assert reader.contexts[0].entity_page is None and result.log.halaman_tambahan == {}


def test_the_ocr_mode_never_looks_for_the_client(tmp_path):
    identity = IDENTITY_LINES + PERIOD_LINES + [TITLE_LINE]
    pdf = contract(tmp_path / FILENAME, identity, [BODY_FILLER], CLIENT_LINES)
    result = process_file(pdf, Settings())
    assert EXTRA_ENTITY not in result.log.halaman_tambahan
