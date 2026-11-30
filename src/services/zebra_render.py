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

Geometry is in dots at the head's resolution: 8 dots/mm (203 dpi) unless
the printer's `~HI` answer said 6, 12 or 24. Callers render the label at
that resolution and no wider than the head (`zebra_label_dots`); a bitmap
that still comes in wider (448 dots on an LP 2824) is scaled down to it.
A gap of 0 means continuous stock (a receipt on a label printer).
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


def label_dots(width_mm: int, dots_per_mm: Optional[int] = None) -> int:
    """Label width in dots at the head's resolution. At 203 dpi this is
    `dots_for` (58 mm = 384 printable dots); other resolutions scale it."""
    return dots_for(width_mm) * (dots_per_mm or DOTS_PER_MM) // DOTS_PER_MM


def zebra_label_dots(
    width_mm: int, head_dots: Optional[int], dots_per_mm: Optional[int],
) -> int:
    """The width to render a Zebra label at: the label at the head's
    resolution, never wider than the head. Rendering at this width means
    nothing is rescaled after binarizing, so 1-dot barcode bars stay whole."""
    return min(label_dots(width_mm, dots_per_mm), head_dots or DEFAULT_HEAD_DOTS)


def to_head_resolution(img: Image.Image, dots_per_mm: Optional[int]) -> Image.Image:
    """A bitmap rendered at 8 dots/mm enlarged for a 12 or 24 dots/mm head,
    so it prints at its physical size. Nearest neighbour: every dot stays
    black or white."""
    dpmm = dots_per_mm or DOTS_PER_MM
    if dpmm == DOTS_PER_MM:
        return img
    size = (max(1, img.width * dpmm // DOTS_PER_MM), max(1, img.height * dpmm // DOTS_PER_MM))
    return img.convert("1").resize(size, Image.NEAREST)


def _shrink_keeping_ink(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    """A 1-bit image shrunk so that no black line disappears.

    One axis at a time, each output dot averages the source dots it covers
    (BOX). A 1-dot line shrunk by `ratio` still covers at least half of
    1/`ratio` of some output dot, so the threshold sits below that. Plain
    resampling (nearest, or LANCZOS with the usual threshold) drops some
    1-dot barcode bars entirely.
    """
    ink = img.convert("L").point(lambda v: 255 - v)  # 255 = black
    for target in ((size[0], ink.height), size):
        ratio = max(ink.width / target[0], ink.height / target[1], 1.0)
        floor = max(1, int(255 * 0.4 / ratio))
        ink = ink.resize(target, Image.BOX).point(lambda v, f=floor: 255 if v >= f else 0)
    return ink.point(lambda v: 0 if v else 255, mode="1")


def fit_to_head(img: Image.Image, head_dots: Optional[int]) -> Image.Image:
    """`img` scaled down, aspect kept, when it is wider than the print head.

    The head prints nothing past its last dot: an 80 mm (576-dot) label on a
    2-inch head loses its right edge. Scaling keeps the whole label. The
    image is already black and white here, so the shrink keeps every black
    line (`_shrink_keeping_ink`) instead of resampling the greys again.
    """
    head = head_dots or DEFAULT_HEAD_DOTS
    if img.width <= head:
        return img
    height = max(1, round(img.height * head / img.width))
    logger.info("label %dx%d is wider than the %d-dot head; scaled to %dx%d",
                img.width, img.height, head, head, height)
    return _shrink_keeping_ink(img, (head, height))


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
    dots_per_mm: Optional[int] = None,
) -> bytes:
    """A complete ZPL format (`^XA ... ^XZ`) printing `img` at the origin."""
    head = head_dots or DEFAULT_HEAD_DOTS
    raw, bytes_per_row, height_px = _packed(fit_to_head(img, head))
    total = len(raw)
    hex_data = bytes(b ^ 0xFF for b in raw).hex().upper()
    dpmm = dots_per_mm or DOTS_PER_MM
    width_dots = min(head, max(bytes_per_row * 8, label_dots(label_width_mm, dpmm)))
    if gap_mm > 0:
        media = "^MNY"
        length_dots = label_height_mm * dpmm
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
    dots_per_mm: Optional[int] = None,
) -> bytes:
    """A complete EPL2 page-mode job printing `img` at the origin."""
    head = head_dots or DEFAULT_HEAD_DOTS
    raw, bytes_per_row, height_px = _packed(fit_to_head(img, head))
    dpmm = dots_per_mm or DOTS_PER_MM
    width_dots = min(head, max(bytes_per_row * 8, label_dots(label_width_mm, dpmm)))
    if gap_mm > 0:
        gap_dots = min(_EPL_MAX_GAP_DOTS, max(_EPL_MIN_GAP_DOTS, round(gap_mm * dpmm)))
        length = f"Q{label_height_mm * dpmm},{gap_dots}"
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
    dots_per_mm: Optional[int] = None,
) -> Optional[bytes]:
    """The whole job for a label language; None for a protocol that has none
    (ESC/POS prints a raster instead). `head_dots` and `dots_per_mm` apply
    to the Zebra languages only (the image is expected at that resolution);
    TSPL is sent as before."""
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
        return image_to_zpl_graphic(img, head_dots=head_dots, dots_per_mm=dots_per_mm, **size)
    if language == "epl":
        return image_to_epl_graphic(img, head_dots=head_dots, dots_per_mm=dots_per_mm, **size)
    return None
