"""Label jobs for Zebra printers (ZPL II and EPL2), plus one entry point
that builds the job for any label language.

Zebra desktop printers (LP 2824 Plus, GK420, ZD220...) take neither TSPL
nor ESC/POS: a TSPL job leaves them paused with nothing printed. The label
is the same 1-bit bitmap the TSPL path prints (rendered by us, so printer
fonts and code pages do not matter); only the framing differs.

Polarity:
- PIL "1" mode packs MSB-first with 1 = white.
- ZPL `^GF` takes bit 1 = black, so every byte is inverted.
- EPL2 `GW` takes bit 0 = black (Zebra drivers and libraries send it that
  way; the EPL2 guide does not say), so the PIL bytes go verbatim. To be
  confirmed on the first real print.

Geometry is in dots at 203 dpi (8 dots/mm), the pitch `dots_for` uses.
A gap of 0 means continuous stock (a receipt on a label printer). A label
wider than the print head (448 dots on an LP 2824) is scaled down to it.
"""

from __future__ import annotations

import logging
from typing import Optional

from PIL import Image

from src.services.bitmap_render import dots_for
from src.services.tspl_render import image_to_tspl_bitmap

logger = logging.getLogger(__name__)

DOTS_PER_MM = 8
# A Zebra whose head width is not known gets the narrow 2-inch head
# (LP 2824 class): 448 dots at 203 dpi.
DEFAULT_HEAD_DOTS = 448
# Same threshold `/print/label` binarizes with: antialiased edges stay black.
_BLACK_BELOW = 180
# EPL2 accepts a gap of 16-240 dots in gap mode (EPL2 guide, `Q` command).
_EPL_MIN_GAP_DOTS = 16
_EPL_MAX_GAP_DOTS = 240


def fit_to_head(img: Image.Image, head_dots: Optional[int]) -> Image.Image:
    """`img` scaled down, aspect kept, when it is wider than the print head.

    The head prints nothing past its last dot: an 80 mm (576-dot) label on a
    2-inch head loses its right edge. Scaling keeps the whole label, the
    same way `/print/label` scales any image to the paper width.
    """
    head = head_dots or DEFAULT_HEAD_DOTS
    if img.width <= head:
        return img
    height = max(1, round(img.height * head / img.width))
    logger.info("label %dx%d is wider than the %d-dot head; scaled to %dx%d",
                img.width, img.height, head, head, height)
    scaled = img.convert("L").resize((head, height), Image.LANCZOS)
    return scaled.point(lambda v: 0 if v < _BLACK_BELOW else 255, mode="1")


def _packed(img: Image.Image) -> tuple[bytes, int, int]:
    """PIL "1" bytes with the row padding bits set to white.

    PIL pads a row that is not a multiple of 8 wide with 0 bits, which is
    black in PIL terms and would print as a black right edge.
    """
    img = img.convert("1")
    width_px, height_px = img.size
    bytes_per_row = (width_px + 7) // 8
    raw = bytearray(img.tobytes())
    spare_bits = bytes_per_row * 8 - width_px
    if spare_bits:
        pad_mask = (1 << spare_bits) - 1
        for end in range(bytes_per_row - 1, len(raw), bytes_per_row):
            raw[end] |= pad_mask
    return bytes(raw), bytes_per_row, height_px


def image_to_zpl_graphic(
    img: Image.Image,
    *,
    label_width_mm: int,
    label_height_mm: int,
    gap_mm: float,
    copies: int = 1,
    head_dots: Optional[int] = None,
) -> bytes:
    """A complete ZPL format (`^XA ... ^XZ`) printing `img` at the origin."""
    head = head_dots or DEFAULT_HEAD_DOTS
    raw, bytes_per_row, height_px = _packed(fit_to_head(img, head))
    total = len(raw)
    hex_data = bytes(b ^ 0xFF for b in raw).hex().upper()
    width_dots = min(head, max(bytes_per_row * 8, dots_for(label_width_mm)))
    if gap_mm > 0:
        media = "^MNY"
        length_dots = label_height_mm * DOTS_PER_MM
    else:
        media = "^MNN"
        length_dots = height_px
    return (
        "^XA"
        f"^PW{width_dots}"
        f"^LL{length_dots}"
        "^LH0,0"
        f"{media}"
        "^PON"
        f"^FO0,0^GFA,{total},{total},{bytes_per_row},{hex_data}^FS"
        f"^PQ{max(1, copies)}"
        "^XZ"
    ).encode("ascii")


def image_to_epl_graphic(
    img: Image.Image,
    *,
    label_width_mm: int,
    label_height_mm: int,
    gap_mm: float,
    copies: int = 1,
    head_dots: Optional[int] = None,
) -> bytes:
    """A complete EPL2 page-mode job printing `img` at the origin."""
    head = head_dots or DEFAULT_HEAD_DOTS
    raw, bytes_per_row, height_px = _packed(fit_to_head(img, head))
    width_dots = min(head, max(bytes_per_row * 8, dots_for(label_width_mm)))
    if gap_mm > 0:
        gap_dots = min(_EPL_MAX_GAP_DOTS, max(_EPL_MIN_GAP_DOTS, round(gap_mm * DOTS_PER_MM)))
        length = f"Q{label_height_mm * DOTS_PER_MM},{gap_dots}"
    else:
        length = f"Q{height_px},0"
    # The leading LF ends whatever partial line the printer still holds.
    header = (
        "\nN\n"
        f"q{width_dots}\n"
        f"{length}\n"
        "ZT\n"
        "R0,0\n"
        f"GW0,0,{bytes_per_row},{height_px},"
    ).encode("ascii")
    return header + raw + f"\nP{max(1, copies)}\n".encode("ascii")


def label_job_bytes(
    protocol: str,
    img: Image.Image,
    *,
    label_width_mm: int,
    label_height_mm: int,
    gap_mm: float,
    copies: int = 1,
    head_dots: Optional[int] = None,
) -> Optional[bytes]:
    """The whole job for a label language; None for a protocol that has none
    (ESC/POS prints a raster instead). `head_dots` applies to the Zebra
    languages only; TSPL is sent as before."""
    language = str(getattr(protocol, "value", protocol)).lower()
    size = dict(
        label_width_mm=label_width_mm,
        label_height_mm=label_height_mm,
        gap_mm=gap_mm,
        copies=copies,
    )
    if language == "tspl":
        return image_to_tspl_bitmap(img, **size)
    if language == "zpl":
        return image_to_zpl_graphic(img, head_dots=head_dots, **size)
    if language == "epl":
        return image_to_epl_graphic(img, head_dots=head_dots, **size)
    return None
