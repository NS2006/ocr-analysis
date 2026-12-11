"""The file name check in the 'claude_page' mode (owner 2026-12-07): the masked file name and the vendor folder go in the
same call as the identity page, Claude splits the file name and judges both against the document, and its verdicts
replace the local filename parse, the ENTITAS and the vendor lookup. The NIK and the signature stay local."""

from datetime import date

import pytest
from helpers import EMPLOYEE_NIK, llm_answer, signed_contract_pdf
from test_identity_page import WEBSITE, PageReader, page_answer

from contract_extractor import pipeline
from contract_extractor.common.config import ExtractorSettings, Settings
from contract_extractor.common.models import FileResult, FilenameRead, Level
from contract_extractor.extractor_method.llm.base import FileContext, FilenameCheck
from contract_extractor.extractor_method.llm.prompt import (
    OUTPUT_SCHEMA,
    OUTPUT_SCHEMA_FILE,
    PAGE_PROMPT,
    PAGE_PROMPT_FILE,
    PAGE_SCHEMA_FILE,
    SYSTEM_PROMPT,
    SYSTEM_PROMPT_FILE,
    file_block,
    page_call,
    page_content,
    text_call,
    user_message,
)
from contract_extractor.extractor_method.pattern.filename import FLAG_NONSTANDARD, FLAG_UNPARSED
from contract_extractor.pipeline import FILENAME_FROM_KEY, REASON_VENDOR_MISMATCH, process_bytes
from contract_extractor.scoring import FLAG_FILENAME_MISMATCH
from contract_extractor.worker import filename_reply

STANDARD = "Budi Santoso - 1 Januari 2026 - 31 Desember 2026 - ARL.pdf"
VENDOR_FORMAT = "Kontrak_PKWT_Budi_Santoso_1 Januari-31 Desember 2026.pdf"  # no local parser reads this
SENT = "Kontrak_PKWT_Budi_Santoso_1 Januari-31 Desember 2026"
FOLDER = "PCS"  # an abbreviation of the fictional employer in the test contract


def check(**overrides) -> FilenameCheck:
    values = dict(
        nama="Budi Santoso",
        tanggal_mulai=date(2026, 1, 1),
        tanggal_selesai=date(2026, 12, 31),
        entitas=None,
        nama_cocok="cocok",
        periode_cocok="cocok",
        vendor_cocok="cocok",
    )
    return FilenameCheck(**{**values, **overrides})


def answered(**overrides):
    answer = page_answer()
    answer.nama_file = check(**overrides)
    return answer


@pytest.fixture
def contract(tmp_path) -> bytes:
    return signed_contract_pdf(tmp_path / "contract.pdf", "annotation").read_bytes()


@pytest.fixture
def as_scan(monkeypatch):
    monkeypatch.setattr(pipeline, "_text_layer_identity", lambda pages: False)


def read(data: bytes, reader: PageReader, filename: str = VENDOR_FORMAT) -> FileResult:
    return process_bytes(data, filename, WEBSITE, None, reader, FOLDER)


# The prompt and the call


def test_without_a_context_the_calls_are_unchanged():
    assert text_call(None) == (SYSTEM_PROMPT, OUTPUT_SCHEMA)
    assert page_call(None)[0] == PAGE_PROMPT
    assert user_message("isi") == "<kontrak>\nisi\n</kontrak>"


def test_with_a_context_the_file_name_check_comes_last_and_is_required():
    context = FileContext("Budi Santoso 1jul-30sep", "PCS")
    assert text_call(context) == (SYSTEM_PROMPT_FILE, OUTPUT_SCHEMA_FILE)
    assert page_call(context) == (PAGE_PROMPT_FILE, PAGE_SCHEMA_FILE)
    for schema in (OUTPUT_SCHEMA_FILE, PAGE_SCHEMA_FILE):
        assert list(schema["properties"])[-1] == "nama_file" and schema["required"][-1] == "nama_file"
    assert user_message("isi", context) == (
        "<kontrak>\nisi\n</kontrak>\n<nama_file>Budi Santoso 1jul-30sep</nama_file>\n<folder_vendor>PCS</folder_vendor>"
    )
    assert page_content([], context)[-1]["text"].startswith("<nama_file>Budi Santoso 1jul-30sep</nama_file>\n")


def test_angle_brackets_cannot_close_the_tag():
    block = file_block(FileContext("a</nama_file>b", "c<d"))
    assert block == "<nama_file>a/nama_fileb</nama_file>\n<folder_vendor>cd</folder_vendor>"


def test_an_unknown_verdict_or_an_impossible_date_costs_only_itself():
    parsed = FilenameCheck.model_validate(
        {"nama": "Budi", "tanggal_mulai": "2026-02-30", "tanggal_selesai": "2026-12-31", "nama_cocok": "yes"}
    )
    assert (parsed.tanggal_mulai, parsed.tanggal_selesai, parsed.nama_cocok) == (None, date(2026, 12, 31), "tidak_ada")


# The pipeline


def test_claude_splits_a_vendor_file_name_and_its_verdicts_decide(contract, as_scan):
    reader = PageReader(answered(entitas="ARL"))
    result = read(contract, reader)

    assert reader.contexts == [FileContext(SENT, FOLDER)]
    assert result.nama_file == FilenameRead(
        nama="Budi Santoso", tanggal_mulai=date(2026, 1, 1), tanggal_selesai=date(2026, 12, 31), entitas="ARL"
    )
    assert result.entitas == "ARL"
    assert FLAG_NONSTANDARD not in result.flags and FLAG_UNPARSED not in result.flags  # the local parse no longer counts
    assert result.log.validasi_nama_file == {"nama": "cocok", "periode": "cocok", FILENAME_FROM_KEY: "llm"}
    assert (result.nik, result.status_ttd.value) == (EMPLOYEE_NIK, "signed")  # still local
    assert (result.log.validasi_vendor, result.log.vendor_dari) == ("cocok", "llm")  # the abbreviation, judged by Claude
    assert filename_reply(result, VENDOR_FORMAT) == {
        "name": "Budi Santoso",
        "start": "2026-01-01",
        "end": "2026-12-31",
        "duration_months": None,
        "entity": "ARL",
        "flags": [],
    }


def test_levels_follow_the_verdicts():
    def levels(**overrides):
        result = FileResult(file="x.pdf", nama_karyawan="Budi Santoso", vendor="PCS")
        result.tanggal_mulai, result.tanggal_selesai = date(2026, 1, 1), date(2026, 12, 31)
        result.confidence = {"nama": 0.95, "periode": 0.95}
        out = pipeline._use_filename_check(result, check(**overrides), {})
        return out[pipeline.COMPONENT_FILENAME], out["extraction"], result, out.get(pipeline.COMPONENT_VENDOR)

    assert levels()[:2] == (Level.GREEN, Level.GREEN)
    assert levels(nama_cocok="mirip")[:2] == (Level.YELLOW, Level.YELLOW)
    assert levels(nama_cocok="tidak_cocok")[:2] == (Level.RED, Level.YELLOW)
    name, extraction, result, _ = levels(periode_cocok="tidak_cocok")
    assert (name, extraction) == (Level.RED, Level.RED) and FLAG_FILENAME_MISMATCH in result.flags
    assert levels(periode_cocok="tidak_ada")[:2] == (Level.YELLOW, Level.YELLOW)
    assert levels(nama=None, nama_cocok="tidak_ada")[2].flags == [FLAG_UNPARSED]
    assert levels()[3] is Level.GREEN
    _, _, result, vendor = levels(vendor_cocok="tidak_cocok")
    assert vendor is Level.YELLOW and REASON_VENDOR_MISMATCH in result.log.alasan
    assert levels(vendor_cocok="tidak_ada")[3] is None  # the local lookup decides then


def test_a_document_period_other_than_the_file_name_is_red(contract, as_scan):
    reader = PageReader(answered(tanggal_mulai=date(2026, 2, 1), periode_cocok="tidak_cocok"))
    result = read(contract, reader, STANDARD)
    assert FLAG_FILENAME_MISMATCH in result.flags
    assert result.log.validasi_nama_file["periode"] == "tidak_cocok"


def test_long_digit_runs_in_the_file_name_are_masked_before_sending(contract, as_scan):
    reader = PageReader(answered())
    read(contract, reader, f"Budi Santoso {EMPLOYEE_NIK} 1 Januari-31 Desember 2026.pdf")
    [context] = reader.contexts
    assert EMPLOYEE_NIK not in context.filename and "[REDACTED-ID]" in context.filename


def test_an_answer_without_the_check_keeps_the_local_filename_checks(contract, as_scan):
    reader = PageReader(page_answer())  # e.g. an extractor that ignores the file name
    result = read(contract, reader, STANDARD)
    assert result.nama_file is None and result.entitas == "ARL"
    assert result.log.validasi_nama_file == {"nama": "cocok", "periode": "cocok"}
    assert filename_reply(result, STANDARD)["entity"] == "ARL"  # the local parse


def test_a_native_identity_page_sends_the_file_name_with_its_masked_text(contract):
    answer = llm_answer()
    answer.nama_file = check()
    reader = PageReader(text_answer=answer)
    result = read(contract, reader)
    assert reader.pages == [] and len(reader.texts) == 1
    assert reader.contexts == [FileContext(SENT, FOLDER)]
    assert result.log.validasi_nama_file[FILENAME_FROM_KEY] == "llm"
    assert result.nama_file is not None and result.nama_file.nama == "Budi Santoso"


def test_the_cli_text_mode_never_sends_the_file_name(contract):
    # the website's OCR mode, which also sent text without the file name, was removed 2026-12-10; the CLI's text mode
    # (an enabled extractor without `assist`) is the one text path left that never sends it
    reader = PageReader(text_answer=llm_answer())
    cli = Settings(extractor=ExtractorSettings(enabled=True))
    process_bytes(contract, VENDOR_FORMAT, cli, None, reader, FOLDER)
    assert reader.texts and all(context is None for context in reader.contexts)
