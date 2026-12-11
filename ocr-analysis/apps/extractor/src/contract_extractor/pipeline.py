"""Orkestrasi per file. Satu file rusak tidak pernah menghentikan batch (FR-1)."""

from __future__ import annotations

import hashlib
import logging
import re
from contextlib import closing
from dataclasses import dataclass, field, replace
from collections.abc import Callable, Iterator
from pathlib import Path, PurePath

import cv2
import numpy as np
from rapidfuzz import fuzz

from contract_extractor.common.config import Settings, SignatureModelSettings
from contract_extractor.extractor_method.llm.base import (
    ExtractionResult,
    Extractor,
    ExtractorError,
    FileContext,
    FilenameCheck,
    ImageTask,
)
from contract_extractor.common.dates import months_between
from contract_extractor.common.layout import PageText
from contract_extractor.common.models import (
    Decision,
    FilenameRead,
    FileResult,
    Level,
    LlmPeriod,
    NikCheck,
    NikLog,
    NikStatus,
    PageKind,
    PositionLog,
    PositionSource,
    PositionStatus,
    Reader,
    SignatureLog,
    SignatureStatus,
    TokenUsage,
)
from contract_extractor.document.ocr.engine import OcrRunner
from contract_extractor.document.ocr.preprocess import deskew, deskew_region, straighten
from contract_extractor.document.pdf.objects import Box, PageObjects, read_page_objects
from contract_extractor.document.pdf.reader import (
    DocumentRead,
    InputRejected,
    read_document,
    read_native_pages,
    validate_pdf_bytes,
    validate_pdf_file,
)
from contract_extractor.document.pdf.render import PageRenderer
from contract_extractor.extractor_method.llm.verification import (
    REASON_NAME_NOT_IN_SOURCE,
    REASON_PERIOD_NOT_IN_SOURCE,
    SURE,
    VerifiedExtraction,
    extraction_level,
    verify_extraction,
)
from contract_extractor.extractor_method.pattern.filename import (
    FLAG_NONSTANDARD,
    FLAG_UNPARSED,
    Match,
    ParsedFilename,
    compare_name,
    compare_period,
    name_printed,
    normalize_name,
    parse_filename,
    same_name,
)
from contract_extractor.identity_page import masked_jpegs
from contract_extractor.signature.ink import find_meterai
from contract_extractor.signature.model import SignatureModel, load_signature_model
from contract_extractor.extractor_method.llm.masking import mask_all_numbers, PAGE_SEPARATOR, MaskLeakError, mask_pages, mask_text
from contract_extractor.extractor_method.pattern.nik import find_nik
from contract_extractor.extractor_method.pattern.position import SAME_POSITION, find_position
from contract_extractor.document.pages.page_classify import vendor_note
from contract_extractor.document.pages.page_selection import SIGNATURE_THRESHOLD, score_page, select_pages
from contract_extractor.extractor_method.pattern.period_regex import dates_in_text, find_period
from contract_extractor.extractor_method.pattern.vendor import vendor_in_text
from contract_extractor.scoring import (
    COMPONENT_FILENAME,
    FLAG_FILENAME_MISMATCH,
    decide,
    filename_level,
    nik_level,
    ocr_level,
    signature_level,
)
from contract_extractor.signature.signature import (
    ANCHOR_NAME,
    SOURCE_DIGITAL,
    SignatureResult,
    detect_signature,
    detect_vendor_signature,
    employee_labels,
    employee_name_printed,
)

log = logging.getLogger(__name__)

# pdfminer logs raw content-stream tokens at DEBUG, which would copy contract text (names, NIK) into logs.
for _pdf_logger in ("pdfminer", "pdfplumber"):
    logging.getLogger(_pdf_logger).setLevel(logging.WARNING)

FLAG_INPUT_REJECTED = "input_rejected"
FLAG_PROCESSING_ERROR = "processing_error"
FLAG_AUTO_DISABLED = "auto_disabled"
FLAG_FORMAT_NONSTANDARD = "format_nonstandard"
COMPONENT_FORMAT = "format_halaman"
# No page scored high enough; one reason per missing page, so a reviewer knows which page to look for.
REASON_IDENTITY_PAGE_NOT_FOUND = "identity_page_not_found"
REASON_SIGNATURE_PAGE_NOT_FOUND = "signature_page_not_found"
REASON_SIGNATURE_PAGE_GUESSED = "signature_page_guessed"  # no page scored as one; the best candidate was checked
_PAGE_NOT_FOUND = (REASON_IDENTITY_PAGE_NOT_FOUND, REASON_SIGNATURE_PAGE_NOT_FOUND)
REASON_OCR_UNAVAILABLE = "ocr_unavailable"
REASON_OCR_LOW_CONFIDENCE = "ocr_low_confidence"
REASON_MASK_LEAK = "mask_leak"
REASON_EXTRACTOR_DISABLED = "extractor_disabled"
REASON_PERIOD_CONFLICT = "period_conflict"  # the document text gives several different periods
REASON_PAGE_SELECTION_LOW_MARGIN = "page_selection_low_margin"  # chosen, but other pages scored close
REASON_SIGNATURE_NOT_CLEAR = "signature_not_clear"  # anchored by a label only, or ink near the threshold
REASON_EXTRACTOR_ERROR = "extractor_error"
# The P_id OCR failed its quality check, so its text was not sent; the file is read the local way instead.
REASON_EXTRACTOR_NOT_SENT = "extractor_not_sent"
# The website's flow with Claude on: the local reading settled every field the text call reads, so nothing was sent.
REASON_EXTRACTOR_NOT_NEEDED = "extractor_not_needed"
REASON_SIGNATURE_PAGE_UNREADABLE = "signature_page_unreadable"
REASON_SIGNATURE_ANCHOR_NOT_FOUND = "signature_anchor_not_found"
REASON_SIGNATURE_UNCERTAIN = "signature_uncertain"
REASON_NIK_NOT_FOUND = "nik_not_found"
REASON_NIK_INVALID = "nik_invalid"
REASON_NIK_CONFLICT = "nik_conflict"
REASON_NIK_BIRTH_DATE_MISMATCH = "nik_birth_date_mismatch"
REASON_NIK_GENDER_MISMATCH = "nik_gender_mismatch"
REASON_NIK_FROM_OCR = "nik_from_ocr"
# More than 16 digits followed the label and one 16-digit window was picked: a person checks it. On the
# website run of 300 synthetic contracts (2026-11-04) one such pick had the first 3 digits wrong and passed both checks.
REASON_NIK_DIGITS_REPAIRED = "nik_digits_repaired"
REASON_SIGNATURE_FROM_LLM = "signature_from_llm"  # the local check was unsure; the extractor's look at a crop decided
# The signature CNN (settings.signature_model, mode assist) decided a local check that was undecided, or agreed, sure
# of itself, with one that was unsure (not clear on a scan or photo, unsigned on a text-layer page); no crop then went
# to the extractor. Trained on synthetic crops only: its thresholds are not calibrated on real contracts yet.
REASON_SIGNATURE_FROM_CNN = "signature_from_cnn"
REASON_SIGNATURE_CNN_AGREES = "signature_cnn_agrees"
# CNN-first mode (settings.signature_model.mode first, owner 2026-12-10): the CNN decided, sure of itself; or it was
# not sure, and the crop goes to the extractor when there is one, else the signature stays undecided. The local ink
# check's verdict plays no part (owner 2026-12-11: its alarm, when it clearly read the opposite, fired 4 times on the
# 973 synthetic scans and photos, each time against a right CNN reading).
REASON_SIGNATURE_BY_CNN = "signature_by_cnn"
REASON_SIGNATURE_CNN_UNSURE = "signature_cnn_unsure"
REASON_SIGNATURE_LLM_DIFFERS = "signature_llm_differs"  # the local check read unsigned; the extractor saw a signature
# A scan or photo the local check read signed; the extractor saw no signature in the crop. On the 800-contract website
# run (2026-11-04) the ink check read a black-and-white scan with only a meterai as signed, and nothing marked it.
REASON_SIGNATURE_LLM_SEES_NONE = "signature_llm_sees_none"
# A local signed or unsigned the ink check called not clear; the extractor's look at the crop saw the same, sure enough.
REASON_SIGNATURE_LLM_AGREES = "signature_llm_agrees"
# The vendor's signature (owner 2026-12-08) gives the same reasons as the employee's, each with this prefix.
VENDOR_REASON_PREFIX = "vendor_"
CALL_VENDOR_SIGNATURE = "ttd_vendor"
COMPONENT_NIK = "nik"
COMPONENT_VENDOR = "vendor"
REASON_VENDOR_NOT_IN_SOURCE = "vendor_not_in_source"  # the vendor folder's name is not printed on the read pages
REASON_VENDOR_MISMATCH = "vendor_mismatch"  # the extractor read another employer company than the vendor folder
# The 'claude_page' mode: the name, period, title and employer came from the identity page image, NIK blacked out ...
REASON_IDENTITY_IMAGE = "read_identity_image"
# ... or the image was not sent, since the NIK could not be located to black it out; the masked text was read instead.
REASON_IDENTITY_IMAGE_NOT_SENT = "identity_image_not_sent"
# ... or, for a native identity page, they came from its masked text layer instead of an image (owner 2026-11-18).
REASON_IDENTITY_TEXT = "read_identity_text"
CALL_IDENTITY_PAGE = "halaman_identitas"
CALL_ENTITY = "entitas"  # a later page naming the client or work location, every number masked (`_entity_past_identity`)
# `validasi_nama_file` key set when the filename's name was confirmed in the signature block, not on the identity page.
NAME_PAGE_KEY, NAME_PAGE_SIGNATURE = "nama_halaman", "tanda_tangan"
# Set when the second OCR's reading completed a period Tesseract's text left a date of unread.
PERIOD_FROM_KEY, PERIOD_FROM_SECOND = "periode_dari", "pembaca_kedua"
# `validasi_nama_file` key set when Claude read the file name and gave the verdicts (`_use_filename_check`).
FILENAME_FROM_KEY, FILENAME_FROM_LLM = "nama_file_dari", "llm"
# The patterns' own reasons for a yellow file; the fallback extractor's verification decides them afresh.
_PATTERN_REASONS = (REASON_NAME_NOT_IN_SOURCE, REASON_PERIOD_NOT_IN_SOURCE)
_NIK_STATUS_REASONS = {
    NikStatus.MISSING: REASON_NIK_NOT_FOUND,
    NikStatus.INVALID: REASON_NIK_INVALID,
    NikStatus.CONFLICT: REASON_NIK_CONFLICT,
}

SIGNATURE_DPI = 300  # native pages; scans reuse the OCR read resolution so word coordinates line up
# How sure the extractor must be about a signature crop to decide it. Signed was set higher at first, since a wrong
# "signed" can let an unsigned contract pass. On 300 synthetic contracts through the website (2026-11-04, Haiku 5.5)
# Claude said signed 27 times, all signed, and never for any of about 55 unsigned crops; 9 of the 27 came at 0.80 to
# 0.88 and stayed uncertain under a 0.9 bar. In the rerun on the regenerated 300 Claude said unsigned 55 times: the
# one wrong answer (a signed crop half under a black meterai) came at 0.80, every right one at 0.87 or more.
# Raised from 0.80 to 0.85 (owner 2026-12-09): on the 973 synthetic scans and photos (2026-12-08 run) Claude decided
# signed at 0.80-0.84 twice for a signature the local check left undecided; one was an unsigned contract with only a
# meterai, the silent wrong YES this bar exists to stop, the other a signed one that now goes yellow.
LLM_SIGNED_CONF = 0.85
LLM_UNSIGNED_CONF = 0.85
# How sure a "signed" must be to contradict a local unsigned and send the signature to a person. Kept at the old
# signed bar: a lower bar here only adds yellow, never a wrong value.
LLM_SIGNED_DIFFERS_CONF = 0.8
# How sure the extractor must be to settle a local signed or unsigned that the ink check called not clear (ink near
# its threshold): the same answer this surely makes it sure. On the 973 synthetic scans and photos of both datasets
# (benchmark, 2026-11-13, Haiku 5.5) Claude agreed at 0.85 or more with 371 such signatures and 370 were right; the
# wrong one was a signed contract both read as unsigned. Below 0.85 it agreed 6 times, all right, too few to judge.
LLM_AGREE_CONF = 0.85
CROP_MAX_SIDE = 1568  # pixels; an image costs about width x height / 750 tokens, and this is plenty to read ink
# A title read below this confidence is coloured on the website (LOW_CONFIDENCE in apps/backend jobs/fields.ts), so
# the second reader reads it again.
POSITION_SURE = 0.8
_LEVEL_ORDER = (Level.GREEN, Level.YELLOW, Level.RED)

# Unclassified pages carry content in a non-standard form (a pasted photo, outlined text): read them rather than skip.
_NEEDS_OCR = (PageKind.SCAN, PageKind.HYBRID, PageKind.UNCLASSIFIED)
# Scanned pages past the identity page that OCR reads at most, for a period or title the identity page lacks: each
# costs seconds of CPU, and the clause that lacks is usually on the next page (see `_read_past_identity`).
EXTRA_SCAN_PAGES = 1
# Scanned pages past the identity page that OCR reads at most for the client or work location Claude found none of on
# the identity page (`_entity_past_identity`): one vendor names it only in Pasal 12, page 3 or 4 of 5.
EXTRA_ENTITY_SCANS = 3
EXTRA_PERIOD, EXTRA_POSITION, EXTRA_ENTITY = "periode", "posisi", "entitas"
# A later page that names the client or the work location (ENTITAS): `pemberi kerja (PT ...)`, `klien PT ...`,
# `Lokasi Kerja : ...`, `Penempatan : ...`, `ditempatkan di/pada PT ...`, `perusahaan pengguna jasa ..., yaitu PT ...`.
# The word "klien" alone names nobody.
_ENTITY_NAMED = re.compile(
    r"pemberi\s+kerja\s*[:(]?\s*(?:pt|cv)\b|\bklien\s*[:(]?\s*(?:pt|cv)\b|lokasi\s+kerja\s*(?::|di\b)|penempatan\s*:"
    r"|ditempatkan\s+(?:di|pada)\s+(?:pt|cv)\b|perusahaan\s+pengguna(?:\s+jasa)?\b[^.]{0,80}?\b(?:pt|cv)\b",
    re.IGNORECASE,
)
# Scanned pages before the last that OCR reads at most, from the end backward, while no page read scores as the
# signature page (see `_select_and_read`). Native pages are always all scored: their text layer costs nothing.
EXTRA_SIGNATURE_SCANS = 3


@dataclass(frozen=True)
class _SignatureImages:
    """The signature page as the signature checks read it: `image` with any meterai's colours whitened, its pixels
    lined up with the page's word boxes; `plain` the same before whitening, for the crops sent to the extractor."""

    native: bool
    image: np.ndarray
    plain: np.ndarray
    meterai: list[Box]  # page fractions
    objects: PageObjects | None
    colour: np.ndarray | None = None  # the page in RGB before straightening, for the signature CNN
    angle: float = 0.0  # the straightening `image` got (degrees), applied to `colour`'s crops


@dataclass(frozen=True)
class _Cnn:
    """The signature CNN and what it may do (settings.signature_model), for a run with it on."""

    model: SignatureModel
    settings: SignatureModelSettings


def _signature_cnn(settings: Settings) -> _Cnn | None:
    """The signature CNN when it is on; the model file is loaded once per process (a missing one raises
    SignatureModelUnavailable, which the CLI and the website worker check on start)."""
    chosen = settings.signature_model
    if chosen.mode == "off":
        return None
    return _Cnn(load_signature_model(chosen.model_path, chosen.threads), chosen)


@dataclass(frozen=True)
class _Side:
    """Whose signature a check reads: the employee's, or the vendor signer's (owner 2026-12-08). The names of the
    FileResult and FileLog fields it writes, its confidence key, its crop task and call, and its reasons' prefix."""

    status: str
    log: str
    key: str
    task: ImageTask
    call: str
    prefix: str


_EMPLOYEE = _Side("status_ttd", "tanda_tangan", "ttd", ImageTask.SIGNATURE, "ttd", "")
_VENDOR = _Side(
    "status_ttd_vendor", "tanda_tangan_vendor", "ttd_vendor", ImageTask.VENDOR_SIGNATURE, CALL_VENDOR_SIGNATURE,
    VENDOR_REASON_PREFIX,
)


@dataclass
class _PagesRead:
    levels: dict[str, Level]
    p_id_pages: list[PageText] = field(default_factory=list)  # full-resolution text, in page order
    p_id_trusted: bool = False  # every P_id page came from a text layer or from OCR that passed quality
    p_ttd_page: PageText | None = None  # full-resolution text of the signature page
    turns: dict[int, int] = field(default_factory=dict)  # page -> clockwise turn that made a turned photo upright
    # The identity pages as the second OCR reads them, read at most once per file (see `_second_pages`).
    second: list[PageText] | None = None
    second_tried: bool = False
    # EXTRA_PERIOD/EXTRA_POSITION -> a page past the identity pages that field was read from (`_read_past_identity`).
    extra: dict[str, PageText] = field(default_factory=dict)
    # Every page between the identity and signature pages read so far, each read at most once per file: None when its
    # OCR failed the quality check (`_middle_pages`).
    middle: dict[int, PageText | None] = field(default_factory=dict)
    # Each page a signature check read, rendered once (`_signature_images`): the signature page, which both parties sign
    # on, and any earlier page the vendor's signature was looked for on (`_vendor_page`).
    signature_images: dict[int, _SignatureImages] = field(default_factory=dict)

    @property
    def extra_pages(self) -> list[PageText]:
        """The extra pages, each once, in page order."""
        return sorted({page.number: page for page in self.extra.values()}.values(), key=lambda page: page.number)


def file_id(filename: str) -> str:
    """Filenames carry employee names, so logs refer to files by a short hash only."""
    return hashlib.sha256(PurePath(filename).name.encode("utf-8")).hexdigest()[:12]


def _add_reason(result: FileResult, reason: str) -> None:
    if reason not in result.log.alasan:
        result.log.alasan.append(reason)


def _select_and_read(
    data: bytes, doc: DocumentRead, result: FileResult, employee_name: str, quality_name: str, ocr: OcrRunner | None
) -> _PagesRead:
    """Tahap 1 and 2. The first page is the identity page (owner 2026-11-10) and is read in full with the last page.
    The signature page is the page that scores best as one (owner 2026-12-07: real contracts sign on page 4 of 9 and 6
    of 8, attachments after): every native page past the first is scored from its text layer, which costs nothing, and
    only while no page read scores as the signature page are scanned pages before the last read by OCR, from the end
    backward (EXTRA_SIGNATURE_SCANS). Choosing the pages from a rough OCR of the first 3 and last 5 made a scan of 7 pages
    or more take about 27-29 s against 16 s for one of 2 pages (800 synthetic contracts, 2026-11-10)."""
    components = result.log.komponen_halaman
    numbers = doc.read_pages
    middle = [n for n in range(numbers[0] + 1, numbers[-1]) if n in doc.kinds and n not in doc.blank] if numbers else []
    middle_scans = [n for n in middle if doc.kinds[n] in _NEEDS_OCR][::-1][:EXTRA_SIGNATURE_SCANS]
    texts = [*doc.texts, *read_native_pages(data, [n for n in middle if doc.kinds[n] is PageKind.NATIVE])]
    for page in texts:
        components.setdefault(page.number, []).append("text_layer")

    to_ocr = [n for n in numbers if doc.kinds.get(n) in _NEEDS_OCR]
    if to_ocr and ocr is None:
        _add_reason(result, REASON_OCR_UNAVAILABLE)
    renderer = PageRenderer(data) if (to_ocr or middle_scans) and ocr is not None else None
    try:
        native = {page.number: page for page in texts}
        read_pages: dict[int, PageText] = {}
        passed: set[int] = set()
        engines: dict[int, str] = {}
        confidences: dict[int, float] = {}

        def read(number: int) -> None:
            passed.discard(number)
            read_pages.pop(number, None)
            if doc.kinds[number] is PageKind.NATIVE:
                engines[number], confidences[number] = "text_layer", 1.0
                read_pages[number] = native[number]
                passed.add(number)
            elif renderer is None or ocr is None:
                engines[number], confidences[number] = "none", 0.0
            else:
                # Only the identity page is reread with table borders erased when it fails the quality check. The
                # signature check was calibrated on the signature page's plain read; erasing there turned one unsigned
                # synthetic contract signed.
                identity = number == numbers[0]
                erase = identity and number != numbers[-1]
                outcome = ocr.read(renderer, number, quality_name if identity else "", erase)
                engines[number] = outcome.engine or "none"
                confidences[number] = outcome.mean_conf
                components.setdefault(number, []).append(f"{engines[number]}@{ocr.read_dpi}dpi")
                result.log.ocr_conf[number] = round(outcome.mean_conf, 3)
                if outcome.page is not None:
                    read_pages[number] = outcome.page
                if outcome.passed:
                    passed.add(number)

        for number in [*numbers, *(n for n in middle if n in native)]:
            read(number)
        selection = select_pages(list(read_pages.values()), doc.n_pages, employee_name, doc.blank)
        if selection.ambiguous and renderer is not None and ocr is not None:
            # A photo taken sideways or upside down reads as noise; only a page that failed its role is turned.
            failed = ([numbers[0]] if not selection.p_id else []) + ([numbers[-1]] if selection.p_ttd is None else [])
            turned = [
                n for n in dict.fromkeys(failed) if n in to_ocr and _turn_upright(renderer, ocr, n, read_pages, result)
            ]
            for number in turned:
                read(number)
            if turned:
                selection = select_pages(list(read_pages.values()), doc.n_pages, employee_name, doc.blank)
        if selection.p_id and renderer is not None and ocr is not None:
            for number in middle_scans:
                if selection.p_ttd is not None:
                    break
                read(number)
                selection = select_pages(list(read_pages.values()), doc.n_pages, employee_name, doc.blank)
        if renderer is not None and any(n not in passed for n in to_ocr):
            _add_reason(result, REASON_OCR_LOW_CONFIDENCE)
        result.log.p_id = selection.p_id
        result.log.p_ttd = selection.p_ttd
        result.log.halaman_sensitif = selection.sensitive_pages
        result.log.skor_halaman = {n: s.as_dict() for n, s in sorted(selection.scores.items())}
        if not selection.p_id:
            # Without the identity page nothing is read and no cloud stage runs; the file goes straight to review.
            _add_reason(result, REASON_IDENTITY_PAGE_NOT_FOUND)
            if selection.p_ttd is None:
                _add_reason(result, REASON_SIGNATURE_PAGE_NOT_FOUND)
            return _PagesRead({"page_selection": selection.level, "ocr_p_id": Level.RED})
        p_ttd = selection.p_ttd
        if p_ttd is None:
            # The identity page is still read: stopping here lost every value of 3 synthetic photos whose signature page
            # scored low. The last page is checked as the signature page all the same; the red page selection keeps
            # the file in review, and the website marks its signature for a person to look at.
            p_ttd = selection.ttd_guess
            _add_reason(result, REASON_SIGNATURE_PAGE_NOT_FOUND if p_ttd is None else REASON_SIGNATURE_PAGE_GUESSED)
            result.log.p_ttd = p_ttd

        # Identity pages read by OCR that passed; a failed one was already read once with the borders erased.
        reread = [n for n in selection.p_id if n in passed and n != p_ttd and doc.kinds[n] is not PageKind.NATIVE]
        if renderer is not None and ocr is not None and reread:
            _reveal_table_rows(renderer, ocr, selection.p_id, reread, read_pages, quality_name, result)

        result.log.ocr_p_id = engines[selection.p_id[0]]
        result.log.ocr_p_ttd = None if p_ttd is None else engines[p_ttd]
        p_id_conf = min(confidences[n] for n in selection.p_id)
        return _PagesRead(
            {"page_selection": selection.level, "ocr_p_id": ocr_level(p_id_conf)},
            [read_pages[n] for n in selection.p_id if n in read_pages],
            all(n in passed for n in selection.p_id),
            None if p_ttd is None else read_pages.get(p_ttd),
            dict(renderer.turns) if renderer is not None else {},
        )
    finally:
        if renderer is not None:
            renderer.close()


def _reveal_table_rows(
    renderer: PageRenderer,
    ocr: OcrRunner,
    p_id: list[int],
    reread: list[int],
    read_pages: dict[int, PageText],
    quality_name: str,
    result: FileResult,
) -> None:
    """A ruled table can hide whole rows from OCR on a page that passes its quality check: the NIK row, or the
    position. When the identity pages give no NIK or no position, their OCR'd pages are read again with the table
    borders erased, and that read replaces them only if it passes, finds what was missing, and loses nothing found
    before (the NIK, the position, both period dates). On 300 synthetic contracts this found 3 more NIKs, each
    confirmed by the printed birth date and gender, and 2 more positions. Erasing every identity page instead broke 4
    photos (see `OcrRunner.read`)."""
    before = [read_pages[n] for n in p_id if n in read_pages]
    nik, position = find_nik(before), find_position(before)
    if nik.log.status is not NikStatus.MISSING and position.log.status is not PositionStatus.MISSING:
        return
    erased: dict[int, PageText] = {}
    confidences: dict[int, float] = {}
    for number in reread:
        outcome = ocr.read_erased(renderer, number, quality_name)
        if not outcome.passed or outcome.page is None:
            return
        erased[number], confidences[number] = outcome.page, outcome.mean_conf
    after = [erased.get(n, read_pages[n]) for n in p_id if n in read_pages]
    if not _reveals_more(before, after, nik.log.status, position.log.status):
        return
    read_pages.update(erased)
    for number in erased:
        result.log.ocr_conf[number] = round(confidences[number], 3)
        result.log.komponen_halaman.setdefault(number, []).append(f"{ocr.primary.name}+rules_erased@{ocr.read_dpi}dpi")


def _reveals_more(before: list[PageText], after: list[PageText], nik_b: NikStatus, pos_b: PositionStatus) -> bool:
    """The erased read gives a NIK or a position the plain read lacked, and still gives everything the plain read gave.
    A NIK only counts when neither the printed birth date nor gender contradicts it."""
    nik_a, pos_a = find_nik(after).log, find_position(after).log.status
    nik_gained = (
        nik_b is NikStatus.MISSING
        and nik_a.status is NikStatus.FOUND
        and NikCheck.MISMATCH not in (nik_a.tanggal_lahir, nik_a.jenis_kelamin)
    )
    position_gained = pos_b is PositionStatus.MISSING and pos_a is PositionStatus.FOUND
    if not (nik_gained or position_gained):
        return False
    if (nik_b is NikStatus.FOUND and nik_a.status is not NikStatus.FOUND) or (
        pos_b is PositionStatus.FOUND and pos_a is not PositionStatus.FOUND
    ):
        return False
    period_b = find_period(PAGE_SEPARATOR.join(page.text for page in before))
    period_a = find_period(PAGE_SEPARATOR.join(page.text for page in after))
    had_period = period_b.tanggal_mulai and period_b.tanggal_selesai and not period_b.ambigu
    return not had_period or (period_a.tanggal_mulai, period_a.tanggal_selesai, period_a.ambigu) == (
        period_b.tanggal_mulai,
        period_b.tanggal_selesai,
        False,
    )


def _turn_upright(
    renderer: PageRenderer, ocr: OcrRunner, number: int, read_pages: dict[int, PageText], result: FileResult
) -> bool:
    """Turn a page photographed sideways or upside down, so it can be read again; a page that reads upright is never
    turned (see `OcrRunner.best_turn`). Only a page that failed its role pays for this."""
    turn = ocr.best_turn(renderer, number, read_pages.get(number))
    if not turn:
        return False
    renderer.turns[number] = turn
    result.log.putaran_halaman[number] = turn
    return True


def _read_past_identity(
    data: bytes,
    doc: DocumentRead,
    result: FileResult,
    parsed: ParsedFilename,
    pages: _PagesRead,
    ocr: OcrRunner | None,
) -> None:
    """Tahap 2b. Some contracts state the period or the title past the first page: of 12 real vendor contracts
    (2026-12-07), 3 had the period only on page 4 of 8 and 3 the title only on page 2 of 5. When the identity pages give
    no period at all (no date, no conflict, and the filename's dates not printed) or no title, the pages between the
    identity and signature pages are read in order (`_middle_pages`). The first page whose patterns read a complete
    period without a conflict, or a title, is kept for that field (`pages.extra`). Its masked text joins the text sent
    for a native file, but it is never read for the NIK, and its period never mixes with the identity pages' dates."""
    if not pages.p_id_pages or not result.log.p_id:
        return
    regex = find_period(PAGE_SEPARATOR.join(page.text for page in pages.p_id_pages))
    need_period = not (regex.tanggal_mulai or regex.tanggal_selesai or regex.ambigu) and not _filename_dates_printed(
        parsed, pages.p_id_pages
    )
    need_title = find_position(pages.p_id_pages).log.status is PositionStatus.MISSING
    if not (need_period or need_title):
        return
    with closing(_middle_pages(data, doc, result, pages, ocr, EXTRA_SCAN_PAGES)) as middle:
        for page in middle:
            if need_period and EXTRA_PERIOD not in pages.extra:
                found = find_period(page.text)
                if found.tanggal_mulai and found.tanggal_selesai and not found.ambigu:
                    pages.extra[EXTRA_PERIOD] = page
            if need_title and EXTRA_POSITION not in pages.extra:
                if find_position([page]).log.status is PositionStatus.FOUND:
                    pages.extra[EXTRA_POSITION] = page
            if (EXTRA_PERIOD in pages.extra or not need_period) and (EXTRA_POSITION in pages.extra or not need_title):
                break
    result.log.halaman_tambahan = {key: page.number for key, page in sorted(pages.extra.items())}


def _middle_pages(
    data: bytes,
    doc: DocumentRead,
    result: FileResult,
    pages: _PagesRead,
    ocr: OcrRunner | None,
    max_scans: int,
    backward: bool = False,
) -> Iterator[PageText]:
    """The pages between the identity and signature pages, in order (`backward`: from the signature page back): a
    native page from its text layer, cheaply, and a scanned page by OCR, the first `max_scans` of them in that order and
    only when it passes the quality check (a failed read could split digits that masking misses). Each page is read at
    most once per file (`pages.middle`), so a later search reuses what an earlier one read. Close the generator when
    done (`contextlib.closing`): it holds the renderer."""
    first = max(result.log.p_id) + 1
    end = result.log.p_ttd if result.log.p_ttd is not None and result.log.p_ttd >= first else doc.n_pages + 1
    middle = [n for n in range(first, end) if n in doc.kinds and n not in doc.blank]
    if backward:
        middle.reverse()
    natives = [n for n in middle if doc.kinds[n] is PageKind.NATIVE and n not in pages.middle]
    native = {page.number: page for page in read_native_pages(data, natives)} if natives else {}
    scans = [n for n in middle if doc.kinds[n] in _NEEDS_OCR][:max_scans] if ocr is not None else []
    renderer: PageRenderer | None = None
    try:
        for number in middle:
            if number not in pages.middle:
                page = native.get(number)
                if page is not None:
                    if "text_layer" not in result.log.komponen_halaman.get(number, []):
                        result.log.komponen_halaman.setdefault(number, []).append("text_layer")
                elif number in scans and ocr is not None:
                    renderer = renderer or PageRenderer(data, pages.turns)
                    outcome = ocr.read(renderer, number)
                    result.log.komponen_halaman.setdefault(number, []).append(f"{outcome.engine or 'none'}@{ocr.read_dpi}dpi")
                    result.log.ocr_conf[number] = round(outcome.mean_conf, 3)
                    page = outcome.page if outcome.passed else None
                else:
                    continue  # past the OCR budget, or no text layer: never read
                pages.middle[number] = page
            if pages.middle[number] is not None:
                yield pages.middle[number]
    finally:
        if renderer is not None:
            renderer.close()


def _sent_pages(result: FileResult) -> list[int]:
    """The pages whose masked text or image goes to the extractor: the identity pages and any extra page."""
    extra = [n for key, n in result.log.halaman_tambahan.items() if key != EXTRA_ENTITY]  # its own call: `_entity_past_identity`
    return sorted({*result.log.p_id, *extra})


def _prepare_extraction(
    result: FileResult, p_id_pages: list[PageText], max_chars_per_page: int, extra: dict[str, PageText] | None = None
) -> str | None:
    """Tahap 3, local part: regex period from the raw P_id text, then the masked payload for the extractor. An extra
    page read for the period (`_read_past_identity`) gives the regex period instead, and every extra page joins the
    payload.

    Returns the only text allowed to leave the machine, or None when masking fails closed. Nothing is sent here.
    """
    if not p_id_pages:
        return None
    extra = extra or {}
    period_source = [extra[EXTRA_PERIOD]] if EXTRA_PERIOD in extra else p_id_pages
    result.log.periode_regex = find_period(PAGE_SEPARATOR.join(page.text for page in period_source))
    sent = sorted({page.number: page for page in [*p_id_pages, *extra.values()]}.values(), key=lambda p: p.number)
    try:
        masked = mask_pages([page.text for page in sent], max_chars_per_page)
    except MaskLeakError:
        _add_reason(result, REASON_MASK_LEAK)
        return None
    result.log.pola_dimask = masked.total
    return masked.text


def _read_nik(result: FileResult, p_id_pages: list[PageText]) -> Level:
    """Tahap 3, local part: the NIK from the raw P_id text. It never joins the extractor payload or the log."""
    if not p_id_pages:  # selection ambiguous or no P_id text; that reason already explains the missing NIK
        result.log.nik = NikLog()
        return Level.YELLOW
    read = find_nik(p_id_pages)
    from_text_layer = all(page.source == "text_layer" for page in p_id_pages)
    result.nik = read.nik
    result.log.nik = read.log
    if read.confidence is not None:
        result.confidence["nik"] = round(read.confidence, 3)
    if read.log.status in _NIK_STATUS_REASONS:
        _add_reason(result, _NIK_STATUS_REASONS[read.log.status])
    if read.log.tanggal_lahir is NikCheck.MISMATCH:
        _add_reason(result, REASON_NIK_BIRTH_DATE_MISMATCH)
    if read.log.jenis_kelamin is NikCheck.MISMATCH:
        _add_reason(result, REASON_NIK_GENDER_MISMATCH)
    if read.nik and not from_text_layer:
        _add_reason(result, REASON_NIK_FROM_OCR)
    if read.log.deret_panjang:
        _add_reason(result, REASON_NIK_DIGITS_REPAIRED)
        return _worst(nik_level(read.log, from_text_layer), Level.YELLOW)
    return nik_level(read.log, from_text_layer)


def _worst(*levels: Level) -> Level:
    return max(levels, key=_LEVEL_ORDER.index)


def _png(image: np.ndarray, box: tuple[float, float, float, float]) -> bytes:
    """The part of a page image inside `box` (page fractions), as PNG; a large one is scaled down, never up."""
    height, width = image.shape[:2]
    x0, top, x1, bottom = box
    row0, col0 = int(top * height), int(x0 * width)
    crop = image[row0 : max(row0 + 1, round(bottom * height)), col0 : max(col0 + 1, round(x1 * width))]
    scale = CROP_MAX_SIDE / max(crop.shape[:2])
    if scale < 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".png", crop)
    if not ok:
        raise ValueError("png encoding failed")
    return encoded.tobytes()


def _page_image(renderer: PageRenderer, page: PageText, ocr: OcrRunner | None) -> np.ndarray | None:
    """The page as gray pixels in the frame its word boxes use: a text layer rendered like the signature page, an
    OCR'd page straightened exactly as OCR saw it. None when an OCR'd page cannot be rebuilt."""
    if page.source == "text_layer":
        return renderer.render_gray(page.number, SIGNATURE_DPI)
    if ocr is None:
        return None
    return straighten(renderer.render_gray(page.number, ocr.read_dpi))[0]


def _needs_second_nik(result: FileResult) -> bool:
    """A NIK the website colours only because OCR may have misread a digit: read from a scan without the printed birth
    date and gender both confirming it, or picked from a longer run of digits. A missing, invalid, contradicted or
    conflicting NIK is not a reading the second reader can confirm."""
    log = result.log.nik
    if log is None or result.nik is None or log.status is not NikStatus.FOUND:
        return False
    checks = (log.tanggal_lahir, log.jenis_kelamin)
    if NikCheck.MISMATCH in checks:
        return False
    unconfirmed = REASON_NIK_FROM_OCR in result.log.alasan and checks != (NikCheck.MATCH, NikCheck.MATCH)
    return unconfirmed or log.deret_panjang


def _needs_second_position(result: FileResult) -> bool:
    """A title the patterns read from a scan with low confidence, which the website colours; never the extractor's."""
    log, confidence = result.log.posisi, result.confidence.get("posisi")
    if result.posisi is None or log is None or log.sumber is PositionSource.LLM or log.cocok_llm is not None:
        return False
    if EXTRA_POSITION in result.log.halaman_tambahan:
        return False  # read from a page past the identity pages, which the second reader does not read
    return confidence is not None and confidence < POSITION_SURE


def _same_title(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and " ".join(a.split()) == " ".join(b.split())


def _second_pages(data: bytes, result: FileResult, pages: _PagesRead, ocr: OcrRunner | None) -> list[PageText] | None:
    """The identity pages as the second OCR (RapidOCR) reads them: each scanned page read again, a text-layer page as
    it is. Read at most once per file, whichever field asks first. None without a second reader or a scanned identity
    page, or when a read failed, since a failed read confirms nothing."""
    if pages.second_tried:
        return pages.second
    pages.second_tried = True
    if ocr is None or ocr.second is None or not pages.p_id_pages:
        return None
    scanned = [page.number for page in pages.p_id_pages if page.source.startswith("ocr:")]
    if not scanned:
        return None
    with PageRenderer(data, pages.turns) as renderer:  # a turned photo is read upright, as Tesseract read it
        again = {number: ocr.second_read(renderer, number) for number in scanned}
    for number in scanned:
        result.log.komponen_halaman.setdefault(number, []).append(f"{ocr.second.name}@{ocr.read_dpi}dpi:pembaca_kedua")
    if any(page is None for page in again.values()):
        return None
    pages.second = [again.get(page.number) or page for page in pages.p_id_pages]
    return pages.second


def _second_period(data: bytes, result: FileResult, parsed: ParsedFilename, pages: _PagesRead, ocr: OcrRunner | None) -> None:
    """Tahap 3, second local reader for the period: when Tesseract's text gave the regex no clear period (a date
    missing, nothing contradicting the filename) and the filename's dates are not printed in it either, the regex runs
    on the second OCR's reading too (`log.periode_pembaca_kedua`); `_check_without_extractor` decides with it.

    Only a missing date: a different date is the document disagreeing with the filename, which a second reading cannot
    settle, and several periods are a contradiction. On the 473 synthetic scans and photos (2026-11-09) Tesseract's
    text missed 22 start and 27 end dates, mostly a date broken over a line with OCR noise in between (`s.d 30` /
    `Novemb vember 2044`); in the 2026-11-07 benchmark RapidOCR read 14 of 18 and 19 of 25 such yellow dates right,
    and none wrong."""
    regex = result.log.periode_regex
    if regex is None or regex.ambigu or not (parsed.start and parsed.end) or parsed.flags:
        return
    start, end = regex.tanggal_mulai, regex.tanggal_selesai
    if (start and end) or start not in (None, parsed.start) or end not in (None, parsed.end):
        return
    if _filename_dates_printed(parsed, pages.p_id_pages):
        return  # Tesseract's text confirms it already
    second = _second_pages(data, result, pages, ocr)
    if second is not None:
        result.log.periode_pembaca_kedua = find_period(PAGE_SEPARATOR.join(page.text for page in second))


def _second_confirms_period(
    result: FileResult, parsed: ParsedFilename, start: object, end: object, second_pages: list[PageText] | None
) -> bool:
    """The second OCR's reading fills the dates Tesseract's text missed with the filename's own, and contradicts
    nothing: its regex reads no other date and no second period, and either completes the period or, where it read no
    clear period either, prints both of the filename's dates (the same lookup as on Tesseract's text)."""
    second = result.log.periode_pembaca_kedua
    if second is None or second.ambigu:
        return False
    s_start, s_end = second.tanggal_mulai, second.tanggal_selesai
    if s_start not in (None, parsed.start) or s_end not in (None, parsed.end):
        return False
    if (start or s_start, end or s_end) == (parsed.start, parsed.end):
        return True
    return second_pages is not None and _filename_dates_printed(parsed, second_pages)


def _second_read(
    data: bytes, result: FileResult, pages: _PagesRead, ocr: OcrRunner | None, level: Level, title: bool = True
) -> Level:
    """Tahap 3, second local reader: when the NIK or the position Tesseract read from a scan is unsure, the second OCR
    (RapidOCR) reads the identity pages again and the same patterns run on its text. The same value from both engines
    makes it green; anything else leaves it as it was, for the NIK crop or a person. Returns the NIK's level.

    On 800 synthetic contracts (benchmark, 2026-11-07) the two engines read the same value in 269 of the 317 text cells
    Tesseract left yellow, all 269 right; where they differed, RapidOCR was right in 46 of 48 and Tesseract in none,
    so a difference is never settled locally: two of those 48 had both wrong."""
    nik, position = _needs_second_nik(result), title and _needs_second_position(result)
    if not (nik or position):
        return level
    second = _second_pages(data, result, pages, ocr)
    if second is None:
        return level
    if nik and result.log.nik is not None:
        other = find_nik(second).nik
        result.log.nik.pembaca_kedua = "tidak_terbaca" if other is None else "sama" if other == result.nik else "beda"
        if other == result.nik:
            result.log.alasan = [r for r in result.log.alasan if r not in (REASON_NIK_FROM_OCR, REASON_NIK_DIGITS_REPAIRED)]
            level = nik_level(result.log.nik, True)  # two engines agree on every digit
    if position and result.log.posisi is not None:
        other_title = find_position(second).posisi
        same = _same_title(other_title, result.posisi)
        result.log.posisi.pembaca_kedua = "tidak_terbaca" if other_title is None else "sama" if same else "beda"
    return level


def _read_position(result: FileResult, p_id_pages: list[PageText], extra_page: PageText | None = None) -> None:
    """The employee's position from the raw P_id text, or from the extra page read for it when the identity pages
    give none (`_read_past_identity`); an extra output that does not gate the decision."""
    if not p_id_pages:
        result.log.posisi = PositionLog()
        return
    read = find_position(p_id_pages)
    if read.log.status is PositionStatus.MISSING and extra_page is not None:
        read = find_position([extra_page])
    result.posisi = read.posisi
    result.log.posisi = read.log
    if read.confidence is not None:
        result.confidence["posisi"] = round(read.confidence, 3)


def _filename_level(result: FileResult, parsed: ParsedFilename) -> Level:
    """Tahap 5a: compare the extracted name and period with the filename `Nama Karyawan - Masa Kontrak`."""
    if FLAG_NONSTANDARD in parsed.flags:
        return Level.YELLOW  # the whole stem is treated as the name, so a comparison would mean nothing
    name_match = compare_name(parsed.name, result.nama_karyawan or "")
    period_match = compare_period(parsed, result.tanggal_mulai, result.tanggal_selesai, result.durasi_bulan)
    result.log.validasi_nama_file = {"nama": name_match.value}
    if period_match is not None:
        result.log.validasi_nama_file["periode"] = period_match.value
    return filename_level(name_match, period_match, parsed.flags)


def _name_on_page(result: FileResult, parsed: ParsedFilename, p_id_pages: list[PageText]) -> bool | None:
    """Whether a standard filename's name is printed on the identity page; None when there is no name to look for."""
    if FLAG_NONSTANDARD in parsed.flags or FLAG_UNPARSED in parsed.flags or not parsed.name:
        return None
    name_norm = normalize_name(parsed.name)
    found = any(name_printed(name_norm, line.text) for page in p_id_pages for line in page.lines)
    result.log.validasi_nama_file["nama"] = (Match.COCOK if found else Match.TIDAK_COCOK).value
    return found


def _name_on_signature_page(
    result: FileResult, parsed: ParsedFilename, p_id_pages: list[PageText], p_ttd_page: PageText | None
) -> bool:
    """A standard filename's name the identity page does not show, looked for in the employee's column of the
    signature block (`employee_name_printed`). Only on a signature page apart from the identity pages, which were
    searched already."""
    if p_ttd_page is None or result.log.p_ttd is None or result.log.p_ttd in result.log.p_id:
        return False
    labels = employee_labels(PAGE_SEPARATOR.join(page.text for page in p_id_pages))
    if not employee_name_printed(p_ttd_page, parsed.name, labels):
        return False
    result.log.validasi_nama_file["nama"] = Match.COCOK.value
    result.log.validasi_nama_file[NAME_PAGE_KEY] = NAME_PAGE_SIGNATURE
    return True


def _filename_dates_printed(parsed: ParsedFilename, p_id_pages: list[PageText]) -> bool:
    """Both of the filename's dates are written somewhere on the identity page, in any date format."""
    if not (parsed.start and parsed.end):
        return False
    printed = dates_in_text(PAGE_SEPARATOR.join(page.text for page in p_id_pages))
    return parsed.start in printed and parsed.end in printed


def _check_without_extractor(
    result: FileResult,
    parsed: ParsedFilename,
    p_id_pages: list[PageText],
    p_ttd_page: PageText | None = None,
    second_pages: list[PageText] | None = None,
) -> Level:
    """Pattern mode: the filename's name and period count once the document text confirms them on its own.

    Checking a known value is safer than reading one: the name from a standard filename must be printed on the
    identity page, and so must the filename's period, either as the period the local regex reads or, where the regex
    read no clear period, as both of the filename's dates written on the page. The regex still vetoes: several
    periods, or a whole different one, is a contradiction. Then the filename's values fill the output fields and the
    extraction is green; a missing piece is yellow, a contradiction red. On 300 synthetic contracts the date lookup
    confirmed 5 more periods than the regex alone and confirmed no wrong period: not another contract's, and not one
    a month off.

    Where Tesseract's text left a date unread, the second OCR's reading of the identity pages may complete the period
    (`_second_confirms_period`), never change it. A name the identity page does not show may still be confirmed in the employee's column of the signature page, but
    only once the identity page confirmed the period: a name missing there with no period either may mean the wrong
    page was taken for the identity page.
    """
    result.log.pembaca = Reader.PATTERN
    name_found = _name_on_page(result, parsed, p_id_pages)
    if name_found is None:
        return Level.YELLOW  # nothing trustworthy to confirm
    regex = result.log.periode_regex
    start, end = (regex.tanggal_mulai, regex.tanggal_selesai) if regex else (None, None)
    regex_agrees_so_far = not (regex and regex.ambigu) and start in (None, parsed.start) and end in (None, parsed.end)
    if not (start and end) and regex_agrees_so_far and _filename_dates_printed(parsed, p_id_pages):
        start, end = parsed.start, parsed.end  # the regex missed the clause; the dates are printed all the same
    elif not (start and end) and regex_agrees_so_far and _second_confirms_period(result, parsed, start, end, second_pages):
        start, end = parsed.start, parsed.end
        result.log.validasi_nama_file[PERIOD_FROM_KEY] = PERIOD_FROM_SECOND
    period = compare_period(parsed, start, end, regex.durasi_bulan if regex else None)
    if period is not None and (period is not Match.TIDAK_COCOK or (start and end)):
        result.log.validasi_nama_file["periode"] = period.value  # the website shows it next to the dates
    if not name_found and period is Match.COCOK and not (regex and regex.ambigu):
        name_found = _name_on_signature_page(result, parsed, p_id_pages, p_ttd_page)

    level = Level.GREEN
    if not name_found:
        _add_reason(result, REASON_NAME_NOT_IN_SOURCE)
        level = Level.YELLOW
    if regex is not None and regex.ambigu:
        _add_reason(result, REASON_PERIOD_CONFLICT)
        return Level.RED
    if period is Match.TIDAK_COCOK and start and end:
        result.flags.append(FLAG_FILENAME_MISMATCH)  # the document states another period than the filename
        return Level.RED
    if not (start and end):
        _add_reason(result, REASON_PERIOD_NOT_IN_SOURCE)
        level = Level.YELLOW
    elif period is not Match.COCOK:  # a few days apart: close, but a person decides
        level = Level.YELLOW
    if level is Level.GREEN:
        result.nama_karyawan = parsed.name
        result.tanggal_mulai, result.tanggal_selesai = start, end
        result.durasi_bulan = (regex.durasi_bulan if regex else None) or months_between(start, end)
    return level


def _count_call(result: FileResult, extractor: Extractor, call: str, usage: TokenUsage | None) -> None:
    """One more extractor call for this file, and its tokens added to the file's total."""
    result.log.extractor = extractor.name
    result.log.panggilan_llm.append(call)
    result.log.token_panggilan.append(usage)
    if usage is not None:
        result.log.token_llm = usage if result.log.token_llm is None else result.log.token_llm.plus(usage)


def _extract(
    result: FileResult,
    payload: str | None,
    trusted: bool,
    parsed: ParsedFilename,
    extractor: Extractor | None,
    p_id_pages: list[PageText],
    assist: bool = False,
    p_ttd_page: PageText | None = None,
    second_pages: list[PageText] | None = None,
    context: FileContext | None = None,
    claude_title: bool = False,
) -> dict[str, Level]:
    """Tahap 3, cloud part: send the masked payload and verify the answer locally. Whenever nothing is sent or the
    call fails, the file is read the local way (pattern mode), so the extractor never leaves a file worse off.

    `assist` is the website's flow, where the local reading is the main one and the extractor only a fallback (owner
    2026-11-11). The patterns check the name and period first, and both local OCR engines have read the position;
    the masked text goes out only when something the text call reads is still unsure: the name or period not confirmed
    (yellow), the title unsure (`_position_unsure`), or the vendor folder not printed on the pages read. The answer
    then fills only those fields: the name and period when the patterns left them yellow, the title when the local one
    is unsure, and the employer company for the vendor check (`_check_vendor`). On the 800 synthetic v2 contracts with
    the reader of 2026-11-10, 31 files had such a field, against a text call for every file before."""
    if payload is None:  # selection ambiguous, mask_leak, or no P_id text: nothing to send
        return {"extraction": Level.RED}
    if extractor is None:
        _add_reason(result, REASON_EXTRACTOR_DISABLED)
        return {"extraction": _check_without_extractor(result, parsed, p_id_pages, p_ttd_page, second_pages)}
    if not trusted:
        # Low-quality OCR can split a NIK into short digit runs that masking misses, so the text stays local.
        _add_reason(result, REASON_EXTRACTOR_NOT_SENT)
        return {"extraction": _check_without_extractor(result, parsed, p_id_pages, p_ttd_page, second_pages)}
    pattern_level = _check_without_extractor(result, parsed, p_id_pages, p_ttd_page, second_pages) if assist else None
    title_unsure = assist and _position_unsure(result)
    if assist and pattern_level is not Level.YELLOW and not title_unsure:
        if _vendor_printed(result, p_id_pages, p_ttd_page) is not False:
            _add_reason(result, REASON_EXTRACTOR_NOT_NEEDED)
            return {"extraction": pattern_level}

    result.log.teks_keluar_karakter = len(payload)  # counted on send: a failed call may still have delivered it
    for number in _sent_pages(result):
        result.log.komponen_halaman.setdefault(number, []).append(f"{extractor.name}:masked")
    try:
        extraction = extractor.extract(payload, context) if context else extractor.extract(payload)
    except ExtractorError as exc:
        _count_call(result, extractor, "teks", exc.usage)
        _add_reason(result, f"{REASON_EXTRACTOR_ERROR}:{exc.kind}")
        level = pattern_level or _check_without_extractor(result, parsed, p_id_pages, p_ttd_page, second_pages)
        return {"extraction": level}
    _count_call(result, extractor, "teks", extraction.usage)
    if context:
        _keep_signer(result, extraction)
    verified = verify_extraction(extraction, payload, result.log.periode_regex)
    result.vendor_dokumen = verified.vendor  # decides only a vendor folder the pages do not print (`_check_vendor`)
    if not assist or title_unsure:
        _merge_position(result, verified, cross_check=not claude_title)
    if pattern_level is not None and pattern_level is not Level.YELLOW:
        return {"extraction": pattern_level}
    if pattern_level is not None:
        # The extractor's reading replaces the patterns' answer, and its verification adds its own reasons.
        result.log.alasan = [r for r in result.log.alasan if r not in _PATTERN_REASONS]
        result.log.validasi_nama_file = {}
        result.log.llm_cadangan = True
    levels = _use_extraction(result, verified, extraction, parsed, p_id_pages)
    return _use_filename_check(result, extraction.nama_file, levels) if context and extraction.nama_file else levels


def _keep_signer(result: FileResult, answer: ExtractionResult) -> None:
    """The vendor signer's name Claude read, kept in memory only, to find the vendor's signature (`_vendor_signature`)."""
    signer = answer.penandatangan_vendor.nilai
    result._penandatangan_vendor = signer.strip() if signer and signer.strip() else None


def _use_extraction(
    result: FileResult,
    verified: VerifiedExtraction,
    extraction: ExtractionResult,
    parsed: ParsedFilename,
    p_id_pages: list[PageText],
) -> dict[str, Level]:
    """The extractor's name and period, verified, become the file's."""
    result.log.pembaca = Reader.LLM
    written_end = verified.end if verified.end == extraction.tanggal_selesai.nilai else None
    result.log.periode_llm = LlmPeriod(
        tanggal_mulai=verified.start, tanggal_selesai=written_end, durasi_bulan=verified.written_months
    )
    result.nama_karyawan = verified.name
    result.tanggal_mulai, result.tanggal_selesai = verified.start, verified.end
    result.durasi_bulan = verified.duration_months
    result.confidence["nama"] = verified.confidence["nama"]
    result.confidence["periode"] = verified.confidence["periode"]
    for reason in verified.reasons:
        _add_reason(result, reason)

    levels: dict[str, Level] = {}
    if verified.name:
        levels[COMPONENT_FILENAME] = _filename_level(result, parsed)
    else:  # nothing to compare; still say whether the filename's name is printed, as pattern mode does
        _name_on_page(result, parsed, p_id_pages)
    standard = FLAG_NONSTANDARD not in parsed.flags and FLAG_UNPARSED not in parsed.flags
    period_match = (
        compare_period(parsed, verified.start, verified.end, verified.duration_months) if standard else None
    )
    levels["extraction"] = extraction_level(verified, period_match)
    return levels


def _text_layer_identity(p_id_pages: list[PageText]) -> bool:
    """Every identity page was read from the PDF's own text layer (a native page), so no image is needed."""
    return bool(p_id_pages) and all(page.source == "text_layer" for page in p_id_pages)


def _read_identity_image(
    data: bytes,
    result: FileResult,
    pages: _PagesRead,
    parsed: ParsedFilename,
    extractor: Extractor | None,
    ocr: OcrRunner | None,
    context: FileContext | None = None,
) -> dict[str, Level] | None:
    """Tahap 3 in the website's flow (owner 2026-11-16, its only mode since 2026-12-10): Claude reads the name, period, title and employer from
    the identity page image with the NIK blacked out (`identity_page`), in place of the patterns and the masked text.
    None when nothing could be read this way: no extractor, the NIK not located (so the image is never sent), or the
    call failed. The caller then sends the masked text of what the patterns leave unsure, so a file is never left worse off."""
    if extractor is None or not pages.p_id_pages:
        return None
    # An extra page (`_read_past_identity`) is never sent as an image: a page past the identity page may hold the
    # salary, which masked text loses line by line but an image would show. Its local reading fills what Claude leaves.
    with PageRenderer(data, pages.turns) as renderer:
        jpegs = masked_jpegs(pages.p_id_pages, lambda page: _page_image(renderer, page, ocr))
    if jpegs is None:
        _add_reason(result, REASON_IDENTITY_IMAGE_NOT_SENT)
        return None
    for number in result.log.p_id:
        result.log.komponen_halaman.setdefault(number, []).append(f"{extractor.name}:{CALL_IDENTITY_PAGE}")
    try:
        answer = extractor.read_page(jpegs, context) if context else extractor.read_page(jpegs)
    except ExtractorError as exc:
        _count_call(result, extractor, CALL_IDENTITY_PAGE, exc.usage)
        _add_reason(result, f"{REASON_EXTRACTOR_ERROR}:{exc.kind}")
        return None
    _count_call(result, extractor, CALL_IDENTITY_PAGE, answer.usage)
    _add_reason(result, REASON_IDENTITY_IMAGE)
    if context:
        _keep_signer(result, answer)
    levels = _use_page_answer(result, answer, parsed)
    return _use_filename_check(result, answer.nama_file, levels) if context and answer.nama_file else levels


def _use_page_answer(result: FileResult, answer: ExtractionResult, parsed: ParsedFilename) -> dict[str, Level]:
    """Claude's reading of the identity page becomes the file's name, period and title. The name and period are green
    when Claude is sure of them and a second, independent source reads the same period: a standard filename, or the
    local regex on the OCR text. There is no text sent to find quotes in, so nothing else is verified."""
    result.log.pembaca = Reader.LLM
    name, start, end = answer.nama_karyawan.nilai, answer.tanggal_mulai.nilai, answer.tanggal_selesai.nilai
    if start and end and end <= start:
        start = end = None  # not a period; a person reads it from the page
    written = answer.durasi_bulan.nilai
    result.log.periode_llm = LlmPeriod(tanggal_mulai=start, tanggal_selesai=end, durasi_bulan=written)
    sure_of_dates = min(answer.tanggal_mulai.confidence, answer.tanggal_selesai.confidence)
    regex = result.log.periode_regex
    from_extra = False
    if not (start or end) and EXTRA_PERIOD in result.log.halaman_tambahan and regex is not None:
        # The identity page shows no period; the extra page's regex read one (`_read_past_identity`). Green needs the
        # filename to agree too, since the regex is then the only reader.
        start, end, written, sure_of_dates, from_extra = regex.tanggal_mulai, regex.tanggal_selesai, regex.durasi_bulan, 1.0, True
    result.nama_karyawan = name
    result.tanggal_mulai, result.tanggal_selesai = start, end
    result.durasi_bulan = written or (months_between(start, end) if start and end else None)
    result.confidence["nama"] = round(answer.nama_karyawan.confidence, 3) if name else 0.0
    result.confidence["periode"] = round(sure_of_dates, 3) if start and end else 0.0
    result.vendor_dokumen = answer.vendor.nilai  # decides only a vendor folder the pages do not print
    if answer.posisi.nilai:
        result.posisi = answer.posisi.nilai
        result.log.posisi = PositionLog(status=PositionStatus.FOUND, sumber=PositionSource.LLM)
        result.confidence["posisi"] = round(answer.posisi.confidence, 3)

    levels: dict[str, Level] = {}
    if name:
        levels[COMPONENT_FILENAME] = _filename_level(result, parsed)
    if not (name and start and end):
        levels["extraction"] = Level.YELLOW
        return levels
    standard = FLAG_NONSTANDARD not in parsed.flags and FLAG_UNPARSED not in parsed.flags
    filename_agrees = standard and compare_period(parsed, start, end, written) is Match.COCOK
    regex_agrees = (
        not from_extra
        and regex is not None
        and not regex.ambigu
        and (regex.tanggal_mulai, regex.tanggal_selesai) == (start, end)
    )
    sure = min(result.confidence["nama"], result.confidence["periode"]) >= SURE
    levels["extraction"] = Level.GREEN if sure and (filename_agrees or regex_agrees) else Level.YELLOW
    return levels


def _entity_past_identity(
    data: bytes,
    doc: DocumentRead,
    result: FileResult,
    pages: _PagesRead,
    ocr: OcrRunner | None,
    extractor: Extractor,
    filename: str,
    max_chars: int,
) -> None:
    """The 'claude_page' mode, after Claude read the identity page with the file name (owner 2026-12-07, 2026-12-08):
    when it found no client or work location there, the first later page naming one (`_ENTITY_NAMED`, before the
    signature page) goes to Claude in a call of its own, as text with every number masked, since such a page may hold
    the salary. Searching only now spares the OCR of later pages whenever page 1 names it: on the 973-scan benchmark of
    2026-12-07 the search ran before the call and read 1.1 more pages per file, 43% of them for a client page 1 named.
    Of Claude's answer only the document's ENTITAS and its verdict are used."""
    if result.entitas_dokumen or not pages.p_id_pages or not result.log.p_id:
        return
    with closing(_middle_pages(data, doc, result, pages, ocr, EXTRA_ENTITY_SCANS)) as middle:
        page = next((page for page in middle if _ENTITY_NAMED.search(page.text)), None)
    if page is None:
        return
    context = _file_context(filename, result.vendor)
    try:
        text = mask_all_numbers(page.text)[:max_chars]  # masked first, so a cut never leaves part of a number
    except MaskLeakError:
        return
    if context is None:
        return
    result.log.halaman_tambahan[EXTRA_ENTITY] = page.number
    result.log.komponen_halaman.setdefault(page.number, []).append(f"{extractor.name}:{CALL_ENTITY}")
    try:
        answer = extractor.extract(text, context)
    except ExtractorError as exc:
        _count_call(result, extractor, CALL_ENTITY, exc.usage)
        _add_reason(result, f"{REASON_EXTRACTOR_ERROR}:{exc.kind}")
        return
    _count_call(result, extractor, CALL_ENTITY, answer.usage)
    if answer.nama_file is not None:
        _use_entity(result, answer.nama_file.entitas_dokumen, answer.nama_file.entitas_cocok)


def _use_entity(result: FileResult, printed: str | None, verdict: str) -> None:
    """The client or work location the document prints, the one the file name's ENTITAS names (owner 2026-12-07); the
    ENTITAS found in it counts as a match whatever Claude's verdict, as with the vendor."""
    result.entitas_dokumen = printed
    if result.entitas and printed:
        same = verdict == "cocok" or vendor_in_text(result.entitas, printed)
        result.log.validasi_entitas = (Match.COCOK if same else Match.TIDAK_COCOK).value


def _file_context(filename: str, vendor: str | None) -> FileContext | None:
    """The file name and vendor folder for the 'claude_page' call, masked as the page text is (owner 2026-12-07: Claude
    splits the file name and judges it against the document). None when masking fails closed: then nothing of the
    name is sent, and the local filename checks run instead."""
    try:
        name = mask_text(PurePath(filename).stem).text
        folder = mask_text(vendor).text if vendor else None
    except MaskLeakError:
        return None
    return FileContext(filename=name, vendor_folder=folder)


def _use_filename_check(result: FileResult, check: FilenameCheck, levels: dict[str, Level]) -> dict[str, Level]:
    """The 'claude_page' mode with the file name sent (owner 2026-12-07): Claude's reading of the file name and its
    verdicts replace the local filename parse and checks, the ENTITAS, and the vendor check. The name and period are
    green only when Claude read both from the document surely and says the file name names the same; a different
    period is red, as with the local check; anything else yellow."""
    result.nama_file = FilenameRead(
        nama=check.nama, tanggal_mulai=check.tanggal_mulai, tanggal_selesai=check.tanggal_selesai, entitas=check.entitas
    )
    result.entitas = check.entitas
    _use_entity(result, check.entitas_dokumen, check.entitas_cocok)
    local_flags =(FLAG_NONSTANDARD, FLAG_UNPARSED, FLAG_FILENAME_MISMATCH)
    result.flags = [f for f in result.flags if f not in local_flags] + ([] if check.nama else [FLAG_UNPARSED])
    result.log.alasan = [r for r in result.log.alasan if r not in _PATTERN_REASONS]
    result.log.validasi_nama_file = {
        key: verdict
        for key, verdict in (("nama", check.nama_cocok), ("periode", check.periode_cocok))
        if verdict != "tidak_ada"
    }
    result.log.validasi_nama_file[FILENAME_FROM_KEY] = FILENAME_FROM_LLM

    levels = dict(levels)
    verdicts = (check.nama_cocok, check.periode_cocok)
    period_read = bool(result.tanggal_mulai and result.tanggal_selesai)
    sure = min(result.confidence.get("nama", 0.0), result.confidence.get("periode", 0.0)) >= SURE
    if "tidak_cocok" in verdicts:
        levels[COMPONENT_FILENAME] = Level.RED
    else:
        levels[COMPONENT_FILENAME] = Level.GREEN if verdicts == ("cocok", "cocok") else Level.YELLOW
    if check.periode_cocok == "tidak_cocok" and period_read:
        result.flags.append(FLAG_FILENAME_MISMATCH)  # the document states another period than the file name
        levels["extraction"] = Level.RED
    elif result.nama_karyawan and period_read and sure and verdicts == ("cocok", "cocok"):
        levels["extraction"] = Level.GREEN
    else:
        levels["extraction"] = Level.YELLOW

    if result.vendor and check.vendor_cocok != "tidak_ada":  # otherwise the local lookup still runs
        # The folder printed in the employer name Claude read is a match whatever its verdict: a folder holding one
        # word of the name (`Tridaya` for `PT Tridaya ...`) came back unsure on the real contracts (owner 2026-12-07).
        in_name = bool(result.vendor_dokumen) and vendor_in_text(result.vendor, result.vendor_dokumen or "")
        same = check.vendor_cocok == "cocok" or in_name
        result.log.validasi_vendor = (Match.COCOK if same else Match.TIDAK_COCOK).value
        result.log.vendor_dari = "llm"
        if not same:
            _add_reason(result, REASON_VENDOR_MISMATCH)
        levels[COMPONENT_VENDOR] = Level.GREEN if same else Level.YELLOW
    return levels


def _merge_position(result: FileResult, verified: VerifiedExtraction, cross_check: bool = True) -> None:
    """The extractor's verified title wins, since it tells the employee's title from a placement or a department; the
    local reading stays only as a check. Without a verified title from the extractor, the local reading is kept.
    Without `cross_check` (the 'claude_page' mode, owner 2026-12-07) Claude alone judges the title: the local reading
    no longer marks it, and only fills a title Claude did not give."""
    title = verified.position
    if title is None:
        return
    local = result.log.posisi or PositionLog()
    if not cross_check:
        local = PositionLog(sumber=PositionSource.LLM)
    elif result.posisi is not None:
        local.cocok_llm = fuzz.token_set_ratio(result.posisi.casefold(), title.casefold()) >= SAME_POSITION
        local.ocr_ragu = _unclear_scan_title(result)
    elif local.status is PositionStatus.CONFLICT:
        local.cocok_llm = False  # the local reading found two titles; the extractor picked one of them
    else:
        local.sumber = PositionSource.LLM
    local.status = PositionStatus.FOUND
    local.koreksi_llm = verified.position_fixed
    result.posisi = title
    result.log.posisi = local
    result.confidence["posisi"] = round(verified.confidence["posisi"], 3)


def _position_unsure(result: FileResult) -> bool:
    """Whether the website colours the local title (backend `fields.ts`, `position`): none read, two different titles,
    or a title read from a scan with low confidence that the second OCR did not read the same."""
    log = result.log.posisi
    if result.posisi is None or log is None or log.status is PositionStatus.CONFLICT:
        return True
    return _unclear_scan_title(result)


def _unclear_scan_title(result: FileResult) -> bool:
    """A local title read from a scan with low confidence that the second OCR did not read the same.

    The extractor reads the same OCR text, so its agreement does not confirm such a title (`log.posisi.ocr_ragu`). On
    the 2026-11-11 v2 run (800 synthetic contracts, Claude as fallback) it agreed with 5 of them: 4 right and
    `Cleaning Service 1`, which went green."""
    log, confidence = result.log.posisi, result.confidence.get("posisi")
    return log is not None and confidence is not None and confidence < POSITION_SURE and log.pembaca_kedua != "sama"


def _vendor_printed(result: FileResult, p_id_pages: list[PageText], p_ttd_page: PageText | None) -> bool | None:
    """Whether the vendor folder's name is printed on the identity or signature page; None when there is no vendor
    folder or no page text."""
    if not result.vendor or not p_id_pages:
        return None
    texts = [page.text for page in p_id_pages] + ([p_ttd_page.text] if p_ttd_page else [])
    return vendor_in_text(result.vendor, PAGE_SEPARATOR.join(texts))


def _check_vendor(result: FileResult, pages: _PagesRead) -> Level | None:
    """The vendor folder against the document, all local: the folder's name looked up in the identity and signature
    pages' text first, then, when it is not printed there, the employer company the extractor read. Not finding it is
    yellow, since a folder may be named by an abbreviation; None when there is no vendor folder or no page text.

    The lookup goes first because it checks a known value: on 300 synthetic contracts it confirmed 259 of 259 vendor
    folders and matched no wrong one. The extractor's employer only decides a file the lookup could not confirm."""
    printed = _vendor_printed(result, pages.p_id_pages, pages.p_ttd_page)
    if printed is None:
        return None
    same, reason = printed, REASON_VENDOR_NOT_IN_SOURCE
    result.log.vendor_dari = "teks"
    if not same and result.vendor_dokumen:
        same, reason = vendor_in_text(result.vendor, result.vendor_dokumen), REASON_VENDOR_MISMATCH
        result.log.vendor_dari = "llm"
    result.log.validasi_vendor = (Match.COCOK if same else Match.TIDAK_COCOK).value
    if same:
        return Level.GREEN
    _add_reason(result, reason)
    return Level.YELLOW


def _signature_crop(
    result: FileResult,
    extractor: Extractor,
    image: np.ndarray,
    roi: tuple[float, float, float, float],
    number: int,
    side: _Side = _EMPLOYEE,
) -> SignatureStatus | None:
    """The extractor's look at the signature area, a little wider and taller than the ROI so a large signature fits;
    never the page. Returns the status it decides (see `_signature`), or None to keep the local one."""
    result.log.komponen_halaman.setdefault(number, []).append(f"{extractor.name}:potongan_{side.call}")
    try:
        answer = extractor.read_image(side.task, _png(image, _crop_box(roi)))
    except ExtractorError as exc:
        _count_call(result, extractor, side.call, exc.usage)
        _add_reason(result, f"{REASON_EXTRACTOR_ERROR}:{exc.kind}")
        return None
    _count_call(result, extractor, side.call, answer.usage)
    look: SignatureLog | None = getattr(result.log, side.log)
    if look is not None:
        look.llm, look.llm_conf = answer.status, round(answer.confidence, 3)
    status: SignatureStatus | None = getattr(result, side.status)
    signed = answer.status == "signed" and answer.confidence >= LLM_SIGNED_CONF
    unsigned = answer.status == "unsigned" and answer.confidence >= LLM_UNSIGNED_CONF
    if status is SignatureStatus.UNCERTAIN:
        return SignatureStatus.SIGNED if signed else SignatureStatus.UNSIGNED if unsigned else None
    if status is SignatureStatus.SIGNED:
        # A wrong "signed" lets an unsigned contract through, so any "unsigned" sends it to a person, however unsure.
        return SignatureStatus.UNCERTAIN if answer.status == "unsigned" else None
    differs = answer.status == "signed" and answer.confidence >= LLM_SIGNED_DIFFERS_CONF
    return SignatureStatus.UNCERTAIN if differs else None  # read unsigned locally: two readers disagree


def _crop_box(roi: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """The signature area a crop shows (page fractions): the ROI a little wider and taller, so a large signature fits.
    The extractor's crop and the signature CNN's are the same box; the CNN was trained on crops cut this way."""
    x0, top, x1, bottom = roi
    width, height = x1 - x0, bottom - top
    return max(0.0, x0 - 0.1 * width), max(0.0, top - 0.3 * height), min(1.0, x1 + 0.1 * width), min(1.0, bottom + 0.05 * height)


def _colour_crop(images: _SignatureImages, roi: tuple[float, float, float, float]) -> np.ndarray:
    """The crop box of the colour page, straightened as the grey page was, cut as `_png` cuts it."""
    assert images.colour is not None
    height, width = images.colour.shape[:2]
    x0, top, x1, bottom = _crop_box(roi)
    row0, col0 = int(top * height), int(x0 * width)
    row1, col1 = max(row0 + 1, round(bottom * height)), max(col0 + 1, round(x1 * width))
    return np.ascontiguousarray(deskew_region(images.colour, images.angle, col0, row0, col1, row1))


def _cnn_guess(
    result: FileResult, cnn: _Cnn | None, images: _SignatureImages, found: SignatureResult, side: _Side
) -> tuple[float, tuple[float, float, float, float]] | None:
    """The signature CNN's chance the signing space is signed, and the area it read, written to the side's log with
    the local check's own status whenever it runs; None when it is off or failed. Runs on this machine only.

    In CNN-first mode the detector offers every area the layout gives (`found.areas`, owner 2026-12-11): the CNN reads
    each and the most signature-like one counts, since the signature is in one of them. Sure signed there is signed;
    every area sure empty is unsigned; anything else is unsure, and that area is the one the extractor's crop shows."""
    look: SignatureLog | None = getattr(result.log, side.log)
    areas = found.areas or ((found.roi,) if found.roi is not None else ())
    if cnn is None or look is None or not found.anchor_found or not areas or images.colour is None:
        return None
    try:
        guesses = [cnn.model.guess(_colour_crop(images, area)) for area in areas]
    except Exception as exc:  # a failure leaves the local reading to decide, as with the CNN off
        log.warning("signature model failed: %s", type(exc).__name__)
        return None
    best = max(range(len(guesses)), key=lambda i: guesses[i].signed)
    look.cnn, look.cnn_warna, look.lokal = round(guesses[best].signed, 4), guesses[best].colour, found.status.value
    if len(guesses) > 1:
        look.cnn_area = [round(g.signed, 4) for g in guesses]
        look.roi = tuple(round(v, 4) for v in areas[best])  # type: ignore[assignment]
    return guesses[best].signed, areas[best]


def _cnn_sure(chosen: SignatureModelSettings, signed: float) -> SignatureStatus | None:
    """The status the CNN is sure of: `signed_at` or more, `unsigned_at` or less; None between."""
    if signed >= chosen.signed_at:
        return SignatureStatus.SIGNED
    if signed <= chosen.unsigned_at:
        return SignatureStatus.UNSIGNED
    return None


def _cnn_decides(
    result: FileResult,
    found: SignatureResult,
    images: _SignatureImages,
    number: int,
    extractor: Extractor | None,
    side: _Side,
    cnn: _Cnn,
    signed: float | None,
) -> Level:
    """CNN-first mode (owner 2026-12-10): the CNN decides the signing space; the local ink check's verdict plays no
    part (owner 2026-12-11), it is only logged (`lokal`).

    Sure of itself, the CNN decides. Not sure, or unable to run (`signed` None: no colour crop, or the model failed), it
    sends the crop to the extractor when there is one, else leaves the signature undecided (yellow). Only called with a
    signing space found; a signed signature field (`SOURCE_DIGITAL`) never comes here and stays signed whatever the CNN
    sees, since it can be invisible on the page."""
    uncertain, not_clear = side.prefix + REASON_SIGNATURE_UNCERTAIN, side.prefix + REASON_SIGNATURE_NOT_CLEAR
    result.log.alasan = [r for r in result.log.alasan if r not in (uncertain, not_clear)]  # the ink rules don't decide
    sure = _cnn_sure(cnn.settings, signed) if signed is not None else None
    if sure is not None:
        setattr(result, side.status, sure)
        result.confidence[side.key] = round(signed if sure is SignatureStatus.SIGNED else 1 - signed, 4)
        _add_reason(result, side.prefix + REASON_SIGNATURE_BY_CNN)
        return Level.GREEN
    setattr(result, side.status, SignatureStatus.UNCERTAIN)
    result.confidence[side.key] = 0.5
    doubt = side.prefix + (REASON_SIGNATURE_CNN_UNSURE if signed is not None else REASON_SIGNATURE_UNCERTAIN)
    _add_reason(result, doubt)
    if extractor is None or found.roi is None:
        return Level.YELLOW
    decided = _signature_crop(result, extractor, images.plain, found.roi, number, side)
    if decided is None:
        return Level.YELLOW
    setattr(result, side.status, decided)
    result.log.alasan = [r for r in result.log.alasan if r != doubt]
    _add_reason(result, side.prefix + REASON_SIGNATURE_FROM_LLM)
    look: SignatureLog | None = getattr(result.log, side.log)
    if look is not None and look.llm_conf is not None:
        result.confidence[side.key] = look.llm_conf
    return Level.GREEN


def _agreement_settles(result: FileResult, side: _Side = _EMPLOYEE) -> bool:
    """A local signed or unsigned the ink check called not clear (`REASON_SIGNATURE_NOT_CLEAR`) turns sure when the
    extractor's look at the crop said the same at `LLM_AGREE_CONF` or more (`REASON_SIGNATURE_LLM_AGREES`). Returns
    whether it did; anything else leaves the result as it was."""
    look: SignatureLog | None = getattr(result.log, side.log)
    not_clear = side.prefix + REASON_SIGNATURE_NOT_CLEAR
    if not_clear not in result.log.alasan or look is None or look.llm_conf is None:
        return False
    status: SignatureStatus | None = getattr(result, side.status)
    if look.llm not in ("signed", "unsigned") or status is None or look.llm != status.value or look.llm_conf < LLM_AGREE_CONF:
        return False
    result.log.alasan = [r for r in result.log.alasan if r != not_clear]
    _add_reason(result, side.prefix + REASON_SIGNATURE_LLM_AGREES)
    result.confidence[side.key] = look.llm_conf
    return True


def _signature_images(data: bytes, doc: DocumentRead, pages: _PagesRead, number: int, ocr: OcrRunner | None) -> _SignatureImages:
    """A page rendered for the signature checks, once per file: the signature page, which both parties sign on, or an
    earlier one the vendor's signature is looked for on."""
    if number in pages.signature_images:
        return pages.signature_images[number]
    native = doc.kinds[number] is PageKind.NATIVE
    dpi = SIGNATURE_DPI if native or ocr is None else ocr.read_dpi
    with PageRenderer(data, pages.turns) as renderer:  # a turned photo is read upright, as OCR read it
        image = renderer.render_gray(number, dpi)
        colour = renderer.render_rgb(number, dpi)
    stamps, whiten = find_meterai(colour, image)
    angle = 0.0
    if not native:
        image, angle = straighten(image)  # the same transform OCR saw, so its word boxes line up with these pixels
        whiten = deskew((~whiten).astype(np.uint8) * 255, angle) < 128  # white border = nothing to whiten
    plain = image  # a signature across the meterai is still a signature to the extractor
    image = np.where(whiten, np.uint8(255), image)
    height, width = colour.shape[:2]
    meterai = [Box(x0 / width, y0 / height, x1 / width, y1 / height) for x0, y0, x1, y1 in stamps]
    images = _SignatureImages(native, image, plain, meterai, read_page_objects(data, number), colour, angle)
    pages.signature_images[number] = images
    return images


def _signature(
    data: bytes,
    doc: DocumentRead,
    result: FileResult,
    pages: _PagesRead,
    parsed: ParsedFilename,
    ocr: OcrRunner | None,
    extractor: Extractor | None = None,
    cnn: _Cnn | None = None,
) -> Level:
    """Tahap 4, local first. With `extractor` (the website's flow), a crop of the signature area goes to it only when the
    local check is unsure: undecided, not clear on a scan or photo, or unsigned on a text-layer PDF (an e-signature can
    look like no ink). Sure enough, it decides an unsure status. When it disagrees with a local signed or unsigned, the
    status becomes uncertain; when it agrees or is unsure itself, the local status stays, and an agreement sure enough
    also settles a local status the ink check called not clear (`_agreement_settles`)."""
    page = pages.p_ttd_page
    number = result.log.p_ttd
    if page is None or number is None:
        result.status_ttd = SignatureStatus.UNCERTAIN
        if not any(r in result.log.alasan for r in _PAGE_NOT_FOUND):  # that reason already explains it
            _add_reason(result, REASON_SIGNATURE_PAGE_UNREADABLE)
        return Level.RED

    images = _signature_images(data, doc, pages, number, ocr)
    dpi = SIGNATURE_DPI if images.native or ocr is None else ocr.read_dpi
    result.log.komponen_halaman.setdefault(number, []).append(f"signature@{dpi}dpi")

    labels = employee_labels(PAGE_SEPARATOR.join(p.text for p in pages.p_id_pages))
    found = detect_signature(
        page, images.native, images.image, images.objects, _employee_name(result, parsed), labels, images.meterai,
        ink_free=_ink_free(cnn),
    )
    return _judge_side(result, found, images, number, extractor, _EMPLOYEE, cnn)


def _ink_free(cnn: _Cnn | None) -> bool:
    """CNN-first mode: the ink check neither decides a signature nor chooses its area (owner 2026-12-11)."""
    return cnn is not None and cnn.settings.mode == "first"


def _employee_name(result: FileResult, parsed: ParsedFilename) -> str | None:
    """The name the employee signs above: the verified extracted name, else a standard filename's name."""
    return result.nama_karyawan or (None if FLAG_NONSTANDARD in parsed.flags else parsed.name) or None


def _vendor_signature(
    data: bytes,
    doc: DocumentRead,
    result: FileResult,
    pages: _PagesRead,
    parsed: ParsedFilename,
    ocr: OcrRunner | None,
    extractor: Extractor | None = None,
    cnn: _Cnn | None = None,
) -> Level:
    """The vendor's signature (owner 2026-12-08), read as the employee's is: above the printed name of the person who
    signs for the vendor, which Claude read in the 'claude_page' mode (`_keep_signer`), else by the vendor's label or
    heading, its folder's or document's company name among them (`detect_vendor_signature`), with the same crop to the extractor when unsure. A signer whose name is the employee's
    is a misreading and is dropped, so the employee's signature is never read as the vendor's. It is read on the
    signature page, or on an earlier one when the signature page holds no vendor block (`_vendor_page`).

    Its level is returned for the caller to keep apart: the auto/review decision is not changed by it yet."""
    page, number = pages.p_ttd_page, result.log.p_ttd
    if page is None or number is None:
        result.status_ttd_vendor = SignatureStatus.UNCERTAIN  # the employee's check already gave the page's reason
        return Level.RED
    images = _signature_images(data, doc, pages, number, ocr)
    signer = result._penandatangan_vendor
    employee = normalize_name(result.nama_karyawan or "").split()
    if signer and employee and same_name(normalize_name(signer).split(), employee):
        signer = None
    labels = employee_labels(PAGE_SEPARATOR.join(p.text for p in pages.p_id_pages))
    company = (result.vendor, result.vendor_dokumen)
    found = detect_vendor_signature(
        page, images.native, images.image, images.objects, signer, labels, images.meterai, company, _ink_free(cnn)
    )
    if not found.anchor_found:
        earlier = _vendor_page(
            data, doc, result, pages, ocr, signer, labels, _employee_name(result, parsed), _ink_free(cnn)
        )
        if earlier is not None:
            number, images, found = earlier
            dpi = SIGNATURE_DPI if images.native or ocr is None else ocr.read_dpi
            result.log.komponen_halaman.setdefault(number, []).append(f"signature_vendor@{dpi}dpi")
    result.log.p_ttd_vendor = number
    return _judge_side(result, found, images, number, extractor, _VENDOR, cnn)


def _vendor_page(
    data: bytes,
    doc: DocumentRead,
    result: FileResult,
    pages: _PagesRead,
    ocr: OcrRunner | None,
    signer: str | None,
    labels: tuple[str, ...],
    employee: str | None,
    ink_free: bool = False,
) -> tuple[int, _SignatureImages, SignatureResult] | None:
    """An earlier page with the vendor's signature block, for a signature page that holds none (2026-12-08: a scanned
    contract both parties sign on page 6 of 8 ends with a statement only the employee signs, and the signature page
    search stops at that last page). Of the pages before the signature page (native ones from their text layer, scanned
    ones by OCR from the signature page backward, at most EXTRA_SIGNATURE_SCANS of them), the best-scoring signature
    page that shows the vendor's signer name or heading in its signing block, scored as in the page selection with the
    employee's name (`employee`), the later on a tie: an attachment both names are printed on scores below the page both
    parties sign the contract on (run 38: such a page 7 was taken over page 6 when the first page found won). None when
    there is no such page."""
    if not result.log.p_id or result.log.p_ttd is None or result.log.p_ttd <= max(result.log.p_id) + 1:
        return None
    name = normalize_name(employee or "")
    with closing(_middle_pages(data, doc, result, pages, ocr, EXTRA_SIGNATURE_SCANS, backward=True)) as middle:
        scored = [(score_page(page, name).signature, page) for page in middle]
    for score, page in sorted(scored, key=lambda item: (item[0], item[1].number), reverse=True):
        if score < SIGNATURE_THRESHOLD:
            break  # a body page that names PIHAK PERTAMA is not where anyone signs
        images = _signature_images(data, doc, pages, page.number, ocr)
        company = (result.vendor, result.vendor_dokumen)
        found = detect_vendor_signature(
            page, images.native, images.image, images.objects, signer, labels, images.meterai, company, ink_free
        )
        if found.anchor_found:
            return page.number, images, found
    return None


def _judge_side(
    result: FileResult,
    found: SignatureResult,
    images: _SignatureImages,
    number: int,
    extractor: Extractor | None,
    side: _Side,
    cnn: _Cnn | None = None,
) -> Level:
    """One party's local verdict onto the result, then the signature CNN's look when it is on (`_cnn_guess`), then the
    extractor's look at a crop of its area when the website's flow sends one (see `_signature`).

    In CNN-first mode the CNN decides instead of the local verdict (`_cnn_decides`), except for a signed signature field.

    In assist mode the CNN settles a local reading that is not sure when it is sure itself, before any crop would go to
    the extractor: it decides one that is undecided, and confirms one it agrees with (not clear, or unsigned on a
    text-layer page). Unlike the extractor's crop, which costs a call and so goes only for what is unsure (see below),
    it also confirms a text-layer page's signed reading that is not clear. It never overrules a local signed or
    unsigned: when it disagrees, the extractor's crop goes as before, or without the extractor the local level stays."""
    setattr(result, side.status, found.status)
    result.confidence[side.key] = found.confidence
    setattr(
        result.log,
        side.log,
        SignatureLog(
            sumber=found.source,
            jangkar=found.anchor,
            roi=tuple(round(v, 4) for v in found.roi) if found.roi else None,  # type: ignore[arg-type]
            rasio_tinta=round(found.features.ink_ratio, 4) if found.features else None,
            komponen_tertinggi=round(found.features.tallest, 2) if found.features else None,
            anotasi_di_luar_roi=found.annotations_outside_roi,
            kandidat_roi=found.candidates,
            meterai=found.meterai,
        ),
    )
    uncertain, not_clear = side.prefix + REASON_SIGNATURE_UNCERTAIN, side.prefix + REASON_SIGNATURE_NOT_CLEAR
    if not found.anchor_found:
        _add_reason(result, side.prefix + REASON_SIGNATURE_ANCHOR_NOT_FOUND)
    elif found.status is SignatureStatus.UNCERTAIN:
        _add_reason(result, uncertain)
    elif not found.clear_margin:
        _add_reason(result, not_clear)
    level = signature_level(found.status, found.anchor_found, found.clear_margin)

    # The crop goes only when the local reading is unsure (owner 2026-12-09): undecided, or not clear for a scan or photo,
    # or unsigned on a native page, where an e-signature can look like no ink (a native page that reads signed has a drawn
    # signature on it, and the ink check agreed). Sending every scan's and photo's crop as before cost 962 calls on the
    # 973 synthetic scans and photos (2026-12-08 run), 497 of them on a clear local reading: Claude changed nothing in 496,
    # and the other was a signed contract read clearly unsigned (a wrong NO, now green). About 8 s and 2,900 tokens each.
    native = images.native
    if native:
        unsure = found.status in (SignatureStatus.UNCERTAIN, SignatureStatus.UNSIGNED)
    else:
        unsure = found.status is SignatureStatus.UNCERTAIN or not found.clear_margin
    guess = _cnn_guess(result, cnn, images, found, side)
    signed = guess[0] if guess is not None else None
    if cnn is not None and cnn.settings.mode == "first" and found.anchor_found and found.source != SOURCE_DIGITAL:
        read = replace(found, roi=guess[1]) if guess is not None else found  # the crop shows the area the CNN read
        return _cnn_decides(result, read, images, number, extractor, side, cnn, signed)
    guessed = _cnn_sure(cnn.settings, signed) if signed is not None and cnn is not None and cnn.settings.mode == "assist" else None
    settles = unsure or not found.clear_margin
    if guessed is not None and settles and found.status in (SignatureStatus.UNCERTAIN, guessed):
        undecided = found.status is SignatureStatus.UNCERTAIN
        setattr(result, side.status, guessed)
        result.log.alasan = [r for r in result.log.alasan if r not in (uncertain, not_clear)]
        _add_reason(result, side.prefix + (REASON_SIGNATURE_FROM_CNN if undecided else REASON_SIGNATURE_CNN_AGREES))
        seen: SignatureLog | None = getattr(result.log, side.log)
        if seen is not None and seen.cnn is not None:
            result.confidence[side.key] = seen.cnn if guessed is SignatureStatus.SIGNED else round(1 - seen.cnn, 4)
        return Level.GREEN
    if extractor is None or not found.anchor_found or found.roi is None or not unsure:
        return level
    decided = _signature_crop(result, extractor, images.plain, found.roi, number, side)
    if decided is None:
        return Level.GREEN if _agreement_settles(result, side) else level
    setattr(result, side.status, decided)
    result.log.alasan = [r for r in result.log.alasan if r not in (uncertain, not_clear)]
    if decided is SignatureStatus.UNCERTAIN:
        sees_none = found.status is SignatureStatus.SIGNED
        _add_reason(result, side.prefix + (REASON_SIGNATURE_LLM_SEES_NONE if sees_none else REASON_SIGNATURE_LLM_DIFFERS))
        return Level.YELLOW
    _add_reason(result, side.prefix + REASON_SIGNATURE_FROM_LLM)
    look: SignatureLog | None = getattr(result.log, side.log)
    if look is not None and look.llm_conf is not None:
        result.confidence[side.key] = look.llm_conf
    return Level.GREEN


def _confirm_page_selection(result: FileResult, levels: dict[str, Level]) -> None:
    """A close page score matters less once both chosen pages proved right by what they hold: the identity page
    confirmed the name and period, and the signature block printed the employee's name. Red is never lifted."""
    if levels.get("page_selection") is not Level.YELLOW:
        return
    signature = result.log.tanda_tangan
    if levels.get("extraction") is Level.GREEN and signature is not None and signature.jangkar == ANCHOR_NAME:
        levels["page_selection"] = Level.GREEN
    else:
        _add_reason(result, REASON_PAGE_SELECTION_LOW_MARGIN)


def process_file(
    path: Path,
    settings: Settings,
    ocr: OcrRunner | None = None,
    extractor: Extractor | None = None,
    vendor: str | None = None,
) -> FileResult:
    """`ocr=None` means local OCR is not available; scan and hybrid pages are then flagged, not guessed.
    `extractor=None` means no text leaves the machine; extraction then counts as red. `vendor` is the vendor folder
    the file sits in (`root/<vendor>/...`), checked against the document; None skips that check.

    With `settings.extractor.assist` (the website's flow) and an extractor, Claude reads the name, period and title from
    the identity page image with the NIK blacked out, a native identity page from its masked text layer; the masked
    text goes instead only when the image cannot be sent or read. The OCR mode, where Claude was only sent the masked
    text of what the patterns left unsure, was removed 2026-12-10 (owner). Without `assist` (the CLI), an enabled
    extractor gets the masked text of every file."""

    def load() -> bytes:
        validate_pdf_file(path, _max_bytes(settings))
        return path.read_bytes()

    return _process(path.name, load, settings, ocr, extractor, vendor)


def process_bytes(
    data: bytes,
    filename: str,
    settings: Settings,
    ocr: OcrRunner | None = None,
    extractor: Extractor | None = None,
    vendor: str | None = None,
) -> FileResult:
    """`process_file` for a PDF already in memory, such as one streamed from SharePoint; it is never written to
    disk. `filename` is only used for the filename checks and the result, never opened."""

    def load() -> bytes:
        validate_pdf_bytes(data, filename, _max_bytes(settings))
        return data

    return _process(filename, load, settings, ocr, extractor, vendor)


def _max_bytes(settings: Settings) -> int:
    return settings.input.max_file_mb * 1024 * 1024


def _process(
    filename: str,
    load: Callable[[], bytes],
    settings: Settings,
    ocr: OcrRunner | None,
    extractor: Extractor | None,
    vendor: str | None = None,
) -> FileResult:
    result = FileResult(file=filename, vendor=" ".join((vendor or "").split()) or None)
    fid = file_id(filename)
    try:
        parsed = parse_filename(filename)
        result.entitas = parsed.entity  # copied from the filename, so an unreadable PDF still keeps it
        data = load()
        doc = read_document(data, settings.input.max_pages, settings.page_selection.economy_mode)
        result.log.n_halaman = doc.n_pages
        result.log.jenis_halaman = doc.kinds
        result.log.format_halaman = doc.issues
        result.catatan_vendor = vendor_note(doc.issues)
        if doc.issues:
            result.flags.append(FLAG_FORMAT_NONSTANDARD)

        result.flags.extend(parsed.flags)
        # A nonstandard filename's "name" may include period text, so it cannot vouch for OCR quality.
        quality_name = "" if FLAG_NONSTANDARD in parsed.flags else normalize_name(parsed.name)

        pages = _select_and_read(data, doc, result, parsed.name, quality_name, ocr)
        levels = dict(pages.levels)
        if doc.issues:
            levels[COMPONENT_FORMAT] = Level.YELLOW  # read by OCR, but a person checks every non-standard file
        assist = settings.extractor.assist
        claude_reads = assist and extractor is not None  # Claude reads the identity page, period, title, file name
        _read_past_identity(data, doc, result, parsed, pages, ocr)
        payload = _prepare_extraction(result, pages.p_id_pages, settings.extractor.max_chars_per_page, pages.extra)
        if not claude_reads:
            _second_period(data, result, parsed, pages, ocr)
        levels[COMPONENT_NIK] = _read_nik(result, pages.p_id_pages)
        _read_position(result, pages.p_id_pages, pages.extra.get(EXTRA_POSITION))
        # Both local OCR engines before the extractor: in the website's flow it is only asked what they leave unsure.
        levels[COMPONENT_NIK] = _second_read(data, result, pages, ocr, levels[COMPONENT_NIK], not claude_reads)
        native_identity = _text_layer_identity(pages.p_id_pages)
        context = None
        if claude_reads:
            context = _file_context(filename, result.vendor)
        read = None
        if claude_reads and native_identity:
            # A native identity page goes as its masked text layer, not an image (owner 2026-11-18): the text is exact,
            # and Claude reads the name, period, title and employer from it for every file, as the CLI's extractor
            # mode does, its answer checked against that text.
            read = _extract(
                result, payload, pages.p_id_trusted, parsed, extractor, pages.p_id_pages, False, pages.p_ttd_page,
                pages.second, context, claude_title=True,
            )
            if result.log.pembaca is Reader.LLM:
                _add_reason(result, REASON_IDENTITY_TEXT)
        elif claude_reads:
            read = _read_identity_image(data, result, pages, parsed, extractor, ocr, context)
        if read is None:  # Claude off, the CLI's text mode, or the page image could not be sent or read
            read = _extract(
                result, payload, pages.p_id_trusted, parsed, extractor, pages.p_id_pages, assist, pages.p_ttd_page,
                pages.second,
            )
        levels.update(read)
        if claude_reads and extractor is not None and result.log.validasi_nama_file.get(FILENAME_FROM_KEY) == FILENAME_FROM_LLM:
            _entity_past_identity(
                data, doc, result, pages, ocr, extractor, filename, settings.extractor.max_chars_per_page
            )
        # The NIK is read locally only (owner 2026-12-11): an unsure local reading stays for a person to check; no crop
        # of the NIK line goes to the extractor (until then it did, as `nik_from_llm` / `nik_llm_differs`).
        vendor_level = None if COMPONENT_VENDOR in read else _check_vendor(result, pages)
        if vendor_level is not None:
            levels[COMPONENT_VENDOR] = vendor_level
        cnn = _signature_cnn(settings)
        levels["signature"] = _signature(data, doc, result, pages, parsed, ocr, extractor if assist else None, cnn)
        _vendor_signature(data, doc, result, pages, parsed, ocr, extractor if assist else None, cnn)
        _confirm_page_selection(result, levels)

        result.keputusan, extra_flags = decide(levels)
        result.flags.extend(extra_flags)
        if result.keputusan is Decision.AUTO and not settings.decision.allow_auto:
            result.keputusan = Decision.REVIEW
            result.flags.append(FLAG_AUTO_DISABLED)
    except InputRejected as exc:
        result.flags.append(FLAG_INPUT_REJECTED)
        result.log.alasan.append(exc.reason)
        log.warning("file %s rejected: %s", fid, exc.reason)
    except Exception as exc:  # FR-1: isolate every per-file failure; record the type only, never the message
        result.flags.append(FLAG_PROCESSING_ERROR)
        result.log.alasan.append(f"error:{type(exc).__name__}")
        log.error("file %s failed: %s", fid, type(exc).__name__)
    return result


def collect_inputs(input_path: Path, recursive: bool = False) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    pattern = "**/*" if recursive else "*"
    return sorted(
        p for p in input_path.glob(pattern) if p.suffix.lower() == ".pdf" and p.is_file() and not p.is_symlink()
    )


def process_path(
    input_path: Path,
    settings: Settings,
    recursive: bool = False,
    ocr: OcrRunner | None = None,
    extractor: Extractor | None = None,
    vendor_folders: bool = False,
) -> list[FileResult]:
    """`vendor_folders`: the input folder is laid out like the website's root, `<vendor>/<masa kontrak>/<pdf>`, so the
    first folder under it is each file's vendor and is checked against the document. Off for any other layout."""
    files = collect_inputs(input_path, recursive)
    log.info("processing %d file(s)", len(files))
    root = input_path if input_path.is_dir() else input_path.parent
    results = []
    for path in files:
        parts = path.relative_to(root).parts
        vendor = parts[0] if vendor_folders and len(parts) > 1 else None
        result = process_file(path, settings, ocr, extractor, vendor)
        # Subfolders can hold files with the same name; the relative path keeps every output row traceable.
        result.file = path.relative_to(root).as_posix()
        results.append(result)
    return results
