"""Every probability and range the generator draws from, in one place.

Lengths are in points (1/72 inch), as on a contract page; the scene is drawn at a random resolution (`dpi`).
"""

from __future__ import annotations

from dataclasses import dataclass, field

CM = 72 / 2.54  # points per centimetre


@dataclass(frozen=True)
class GeneratorConfig:
    # --- Resolution: the pipeline renders scans at 300 dpi; phone photos land anywhere from soft to sharp.
    dpi: tuple[int, int] = (150, 400)

    # --- Which party's signing space the crop is about. Their marks differ: a vendor stamps, an employee adds a meterai.
    p_vendor: float = 0.5
    p_signed: dict[str, float] = field(default_factory=lambda: {"vendor": 0.6, "employee": 0.6})
    p_neighbour_signed: float = 0.85  # the other party's column, beside the target

    # --- Signature styles (the contract generator: ink 0.50, script font 0.35, e-sign 0.15), widened.
    style_weights: dict[str, float] = field(
        default_factory=lambda: {
            "cursive": 0.30,  # procedural loops with pen pressure (the generator's "ink")
            "script_font": 0.22,  # the signer's name in a handwriting font
            "scrawl": 0.12,  # a fast zigzag, little more than a line
            "loops": 0.14,  # big overlapping loops and a stroke through them, common in Indonesian signatures
            "initials": 0.10,  # one to three large letters
            "esign": 0.12,  # a clean, even line placed by an e-signature tool
        }
    )
    p_faint: float = 0.10  # light pressure or a dry pen (never on a black-and-white scan, where it would vanish)
    p_skips: float = 0.25  # a ballpoint skipping: gaps along the stroke
    signature_width_cm: tuple[float, float] = (2.0, 5.5)
    p_signature_over_name: float = 0.30  # the signature dips through the printed name
    p_signature_above_space: float = 0.15  # it rises into the heading
    p_esign_caption: float = 0.30

    # --- Pen and stamp colours. Owner (2026-12-10): in real contracts the pen and the stamp are always different
    # colours, so a stamp's colour is drawn until it is at least STAMP_PEN_DELTA_E (Lab) from the pen's.
    stamp_pen_delta_e: float = 30.0
    p_same_colour: float = 0.0  # raise to train on a pen and stamp of one colour, which real contracts do not show

    # --- Company stamp: mostly the vendor's; it lies over or under the signature, or alone on an unsigned block.
    p_stamp: dict[str, float] = field(default_factory=lambda: {"vendor": 0.55, "employee": 0.03})
    stamp_shapes: dict[str, float] = field(default_factory=lambda: {"round": 0.72, "oval": 0.08, "rect": 0.20})
    stamp_size_cm: tuple[float, float] = (2.2, 3.6)
    p_stamp_under: float = 0.4  # drawn first, the signature on top of it

    # --- Meterai: mostly the employee's, often signed across.
    p_meterai: dict[str, float] = field(default_factory=lambda: {"vendor": 0.05, "employee": 0.25})
    p_signature_over_meterai: float = 0.7

    # --- Printed lines in a party's signing space, signed or not: people sign over them. On 1,200 crops (2026-12-10)
    # they were drawn on unsigned spaces only (161 against 0), which let a model read the label off the line.
    space_marks: dict[str, float] = field(
        default_factory=lambda: {"none": 0.6, "dotted_line": 0.2, "dots_in_brackets": 0.1, "signing_line": 0.1}
    )

    # --- Layout of the signing block.
    space_height_cm: tuple[float, float] = (1.8, 3.4)
    font_pt: tuple[float, float] = (8.5, 12.5)
    p_closing_text: float = 0.7
    p_date_line: float = 0.6
    p_signing_line: float = 0.2
    p_name_underline: float = 0.5
    p_name_brackets: float = 0.12
    p_title: float = 0.85

    # --- How the page reached us: the scene is damaged before it is cropped, so the crop's edges match its inside.
    mode_weights: dict[str, float] = field(
        default_factory=lambda: {"digital": 0.08, "scan_color": 0.22, "scan_gray": 0.22, "scan_bw": 0.10, "photo": 0.38}
    )
    # How a black-and-white copier turns grey into black and white: a plain threshold (a meterai or a dark stamp goes
    # solid black), error diffusion (grey becomes scattered dots), or an ordered halftone (a regular dot grid).
    bw_methods: dict[str, float] = field(default_factory=lambda: {"threshold": 0.5, "diffusion": 0.3, "ordered": 0.2})

    # --- The crop: the pipeline finds the signing space from printed text, and it is often off. The ideal crop is the
    # one sent to Claude: the space plus 10% on each side, 30% above and 5% below.
    crop_kinds: dict[str, float] = field(
        default_factory=lambda: {
            "good": 0.42,  # close to the ideal crop
            "jitter": 0.18,  # shifted and resized more
            "shift_down": 0.09,  # anchored on the title under the name: the signature's top is cut
            "shift_up": 0.07,  # anchored too high: the heading in, the signature's bottom cut
            "narrow": 0.09,  # too narrow: one side of the signature cut
            "short": 0.05,  # a thin strip, as when a stamp's word bounded the space
            "wide": 0.05,  # reaching into the margins and towards the other column
            "tall": 0.05,  # reaching far above and below
        }
    )
    # A signed crop must still show this share of the signature's ink; a cut that leaves less is redrawn, since no one
    # could say from the crop that it is signed.
    min_visible_ink: float = 0.25
    # A crop may show at most this share of the other party's signature. An unsigned crop showing more would contradict
    # its label; a signed one would teach that two signatures mean signed (19 of 665 signed crops did, 2026-12-10), and a
    # wide crop of an unsigned block that catches the other party's signature would then read signed.
    max_neighbour_ink: float = 0.02
    crop_tries: int = 8
    # The kind tried when `crop_tries` boxes of the drawn kind cannot keep the label; None redraws the sample instead,
    # so a run of one kind (such as `--crop-kinds above_name=1 --no-fallback`) holds no other kind.
    fallback_kind: str | None = "good"
    max_side_px: int = 512  # saved crops are shrunk to this; the model reads 128 x 384 (768 took 3 GB per 20,000)
