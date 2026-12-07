"""Interface extractor LLM dan skema keluarannya (Bagian 10 PRD)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, field_validator

from contract_extractor.common.models import TokenUsage

MAX_TEXT = 200  # longer than any name or job title; a longer value is not one
MAX_QUOTE = 400


class _Answer(BaseModel):
    """One field of the answer: a quote copied from the source text, the value read from it, and how sure the model
    is. Out-of-range values become null instead of failing the whole answer, so one bad field costs only itself."""

    kutipan: str | None = None
    confidence: float = 0.0

    @field_validator("kutipan", mode="before")
    @classmethod
    def _quote(cls, value: Any) -> Any:
        return value if not isinstance(value, str) or len(value) <= MAX_QUOTE else None

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp(cls, value: Any) -> Any:
        return min(max(value, 0.0), 1.0) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


class TextAnswer(_Answer):
    nilai: str | None = None

    @field_validator("nilai", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = " ".join(value.split())
            return value if 0 < len(value) <= MAX_TEXT else None
        return value


class DateAnswer(_Answer):
    nilai: date | None = None


class MonthsAnswer(_Answer):
    nilai: int | None = None

    @field_validator("nilai", mode="before")
    @classmethod
    def _months(cls, value: Any) -> Any:
        return value if not isinstance(value, int) or 1 <= value <= 120 else None


Verdict = Literal["cocok", "mirip", "tidak_cocok", "tidak_ada"]
_VERDICTS = ("cocok", "mirip", "tidak_cocok", "tidak_ada")


@dataclass(frozen=True)
class FileContext:
    """What the 'claude_page' mode sends beside the document (owner 2026-12-07): the PDF's file name, digit runs
    masked, and the vendor folder it sits in. Claude splits the file name and judges it against the document. With
    `entity_page`, the text of a later page naming the client or work location, every number masked (`mask_all_numbers`)."""

    filename: str
    vendor_folder: str | None = None
    entity_page: str | None = None


class FilenameCheck(BaseModel):
    """Claude's reading of the file name and its verdicts against the document. The values are the file name's own,
    except `entitas_dokumen`: the client or work location the document prints, the one the file name's ENTITAS names
    (owner 2026-12-07). A verdict Claude did not give, or gave outside the list, is `tidak_ada`."""

    nama: str | None = None
    tanggal_mulai: date | None = None
    tanggal_selesai: date | None = None
    entitas: str | None = None
    entitas_dokumen: str | None = None
    nama_cocok: Verdict = "tidak_ada"
    periode_cocok: Verdict = "tidak_ada"
    vendor_cocok: Verdict = "tidak_ada"
    entitas_cocok: Verdict = "tidak_ada"

    @field_validator("nama", "entitas", "entitas_dokumen", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = " ".join(value.split())
            return value if 0 < len(value) <= MAX_TEXT else None
        return value

    @field_validator("tanggal_mulai", "tanggal_selesai", mode="before")
    @classmethod
    def _date(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except ValueError:
                return None  # one unreadable date costs only itself
        return value

    @field_validator("nama_cocok", "periode_cocok", "vendor_cocok", "entitas_cocok", mode="before")
    @classmethod
    def _verdict(cls, value: Any) -> Any:
        return value if value in _VERDICTS else "tidak_ada"


class ExtractionResult(BaseModel):
    nama_karyawan: TextAnswer = Field(default_factory=TextAnswer)
    posisi: TextAnswer = Field(default_factory=TextAnswer)
    tanggal_mulai: DateAnswer = Field(default_factory=DateAnswer)
    tanggal_selesai: DateAnswer = Field(default_factory=DateAnswer)
    durasi_bulan: MonthsAnswer = Field(default_factory=MonthsAnswer)
    vendor: TextAnswer = Field(default_factory=TextAnswer)  # the employer company; checked against the vendor folder
    nama_file: FilenameCheck | None = None  # only when the call was sent a FileContext
    usage: TokenUsage | None = None  # set by the extractor from its provider's report; not part of the model's answer


class ImageTask(str, Enum):
    """A crop the laptop could not settle: the line holding the NIK, or the signature area above the employee's name."""

    NIK = "nik"
    SIGNATURE = "ttd"


class ImageAnswer(BaseModel):
    """What the extractor read from one crop. `nik` for the NIK line (16 digits, else null), `status` for the
    signature area; whatever the task did not ask for stays null."""

    nik: str | None = None
    status: Literal["signed", "unsigned", "unclear"] | None = None
    confidence: float = 0.0
    usage: TokenUsage | None = None  # set by the extractor from its provider's report

    @field_validator("nik", mode="before")
    @classmethod
    def _digits(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = "".join(value.split())
            return value if len(value) == 16 and value.isdigit() else None
        return value

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp(cls, value: Any) -> Any:
        return min(max(value, 0.0), 1.0) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


class ExtractorError(Exception):
    """A failed extraction call. `kind` is safe to log; it never holds document text or API messages. `usage` is what
    the call still used when the provider answered, e.g. with a truncated or invalid reply."""

    def __init__(self, kind: str, usage: TokenUsage | None = None) -> None:
        super().__init__(kind)
        self.kind, self.usage = kind, usage


class ExtractorUnavailable(Exception):
    """The configured extractor cannot run (credentials, model, or settings); raised before any file is read."""


class Extractor(Protocol):
    name: str

    def extract(self, masked_text: str, context: FileContext | None = None) -> ExtractionResult:
        """Receives only masked P_id text that already passed assert_no_leak; with `context` (the 'claude_page'
        mode), also the masked file name and vendor folder, and the answer then carries `nama_file`."""
        ...

    def read_image(self, task: ImageTask, png: bytes) -> ImageAnswer:
        """Receives one small crop: the NIK line, or the signature area. Never a whole page."""
        ...

    def read_page(self, jpegs: list[bytes], context: FileContext | None = None) -> ExtractionResult:
        """The 'claude_page' mode only: the identity page(s) as JPEG images with the NIK blacked out, for the fields
        the text call reads (no quotes), and with `context` the file name check too. Never called in the OCR mode."""
        ...
