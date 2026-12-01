"""Print + drawer routes — pick the target printer by `printer_id`.

If `printer_id` is omitted the manager falls back to the first registered
printer of the appropriate role:
  - /print/receipt, /print/fiscal, /print/text  → role 'receipt'
  - /print/kitchen                              → role 'kitchen'
  - /print/label                                → role 'label'

Connections are opened lazily by PrinterRegistry and reused across prints.
"""

import base64
import io
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query, Request
from PIL import Image
from pydantic import BaseModel, Field

from src.devices.printer import PrinterUnavailable
from src.devices.registry import UnknownPrinter
from src.models.fiscal_receipt import FiscalReceipt
from src.models.printer import (
    LABEL_LANGUAGES,
    ZEBRA_LANGUAGES,
    PrintProtocol,
    PrinterKind,
    label_job_size_mm,
    registered_label_height_mm,
)
from src.models.receipt import ReceiptPayload
from src.services.bitmap_render import dots_for, image_to_gs_v_0, label_on_paper, label_to_dots
from src.services.fiscal_receipt import _print_qr, render_fiscal_receipt
from src.services.receipt import render_receipt
from src.services.zebra_render import label_dots, label_job_bytes, zebra_label_dots

logger = logging.getLogger(__name__)

router = APIRouter()


async def _resolve_printer(request: Request, printer_id: Optional[str], kind: PrinterKind):
    registry = request.app.state.registry
    if printer_id is None:
        reg = registry.for_kind(kind)
        if reg is None:
            raise HTTPException(
                status_code=503,
                detail=f"no '{kind.value}' printer registered — POST /devices/register first",
            )
        printer_id = reg.descriptor.id
    try:
        reg = registry.get_registration(printer_id)
    except UnknownPrinter:
        raise HTTPException(status_code=404, detail=f"unknown printer_id: {printer_id}")
    try:
        device = await registry.get_device(printer_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"printer connect failed: {exc}")
    if not device.is_connected():
        raise HTTPException(status_code=503, detail="printer_unavailable")
    return reg, device


def _maybe_open_drawer(esc, registration, open_drawer: bool) -> None:
    if open_drawer and registration.drawer_pin is not None:
        try:
            esc.cashdraw(int(registration.drawer_pin))
        except Exception:
            pass  # drawer wiring is optional


@router.post("/receipt")
async def print_receipt(
    payload: ReceiptPayload,
    request: Request,
    printer_id: Optional[str] = Query(default=None),
):
    reg, device = await _resolve_printer(request, printer_id, PrinterKind.receipt)
    chars = reg.chars_per_line

    async def _job(esc):
        render_receipt(esc, payload, chars_per_line=chars)
        _maybe_open_drawer(esc, reg, payload.open_drawer)

    try:
        await device.enqueue(_job, action="receipt")
    except PrinterUnavailable as exc:
        # Surface the structured code so the frontend can switch on it
        # ("out_of_paper" → "Закінчився папір", "cover_open" → "Закрийте кришку").
        raise HTTPException(
            status_code=503,
            detail={"code": getattr(exc, "code", "unavailable"), "message": str(exc)},
        )
    return {"status": "printed", "printer_id": reg.descriptor.id}


@router.post("/fiscal")
async def print_fiscal(
    payload: FiscalReceipt,
    request: Request,
    printer_id: Optional[str] = Query(default=None),
):
    reg, device = await _resolve_printer(request, printer_id, PrinterKind.receipt)
    chars = reg.chars_per_line

    async def _job(esc):
        render_fiscal_receipt(esc, payload, chars_per_line=chars)
        _maybe_open_drawer(esc, reg, payload.open_drawer)

    try:
        await device.enqueue(_job, action="fiscal")
    except PrinterUnavailable as exc:
        # Surface the structured code so the frontend can switch on it
        # ("out_of_paper" → "Закінчився папір", "cover_open" → "Закрийте кришку").
        raise HTTPException(
            status_code=503,
            detail={"code": getattr(exc, "code", "unavailable"), "message": str(exc)},
        )
    return {"status": "printed", "printer_id": reg.descriptor.id}


class RawTextPayload(BaseModel):
    text: str
    open_drawer: bool = False


@router.post("/text")
async def print_text(
    payload: RawTextPayload,
    request: Request,
    printer_id: Optional[str] = Query(default=None),
):
    """Print pre-rendered text verbatim (Checkbox /text endpoint output)."""
    reg, device = await _resolve_printer(request, printer_id, PrinterKind.receipt)

    async def _job(esc):
        esc.set(align="left", bold=False, double_height=False, double_width=False)
        esc.text("\n\n")  # leading padding so the printer's cutter doesn't shave the header
        esc.text(payload.text.rstrip() + "\n\n\n")
        esc.cut()
        _maybe_open_drawer(esc, reg, payload.open_drawer)

    try:
        await device.enqueue(_job, action="text")
    except PrinterUnavailable as exc:
        # Surface the structured code so the frontend can switch on it
        # ("out_of_paper" → "Закінчився папір", "cover_open" → "Закрийте кришку").
        raise HTTPException(
            status_code=503,
            detail={"code": getattr(exc, "code", "unavailable"), "message": str(exc)},
        )
    return {"status": "printed", "printer_id": reg.descriptor.id}


class FormattedLine(BaseModel):
    text: str = ""
    align: str = "left"  # "left" | "center" | "right"
    bold: bool = False
    double_height: bool = False
    double_width: bool = False


class LinesPayload(BaseModel):
    """Structured-line variant of /print/text — caller hands us per-line
    formatting (bold / align / double_*) instead of pre-formatted ASCII.

    Useful when the frontend wants to emphasise a header (#0003, СУМА)
    or centre a block without manually padding spaces."""

    lines: list[FormattedLine] = Field(default_factory=list)
    open_drawer: bool = False
    # PET-921 — власний QR закладу під текстом. Нефіскальний чек їде саме цим
    # шляхом, і без цих двох полів код був би лише на фіскальному — тобто на
    # половині чеків продажу. Малюється тією ж функцією, що й податковий, тож
    # виходить тим самим квадратом.
    qr: Optional[str] = None
    qr_caption: Optional[str] = None
    # Рядки ПІСЛЯ коду — бренди («petshandler»). На фіскальному чеку вони
    # окремим полем, тож менеджер знає, куди вставити код; тут вони просто
    # останні в переліку, і без цього поля QR друкувався б ПІД ними, хоч
    # власник просив над.
    tail_lines: list[FormattedLine] = Field(default_factory=list)


@router.post("/lines")
async def print_lines(
    payload: LinesPayload,
    request: Request,
    printer_id: Optional[str] = Query(default=None),
):
    reg, device = await _resolve_printer(request, printer_id, PrinterKind.receipt)

    async def _job(esc):
        esc.set(align="left", bold=False, double_height=False, double_width=False)
        esc.text("\n\n")  # leading padding — same rationale as /text
        for line in payload.lines:
            esc.set(
                align=line.align,
                bold=line.bold,
                double_height=line.double_height,
                double_width=line.double_width,
            )
            esc.text((line.text or "") + "\n")
        esc.set(align="left", bold=False, double_height=False, double_width=False)
        if payload.qr:
            if payload.qr_caption:
                esc.set(align="center")
                esc.text(payload.qr_caption + "\n")
                esc.set(align="left")
            _print_qr(esc, payload.qr, reg.chars_per_line)
        if payload.tail_lines:
            for line in payload.tail_lines:
                esc.set(
                    align=line.align,
                    bold=line.bold,
                    double_height=line.double_height,
                    double_width=line.double_width,
                )
                esc.text((line.text or "") + "\n")
            # Скидаємо формат ЛИШЕ якщо самі його й міняли: на «native»-принтері
            # кожен `set` пише реальні байти, і зайвий скид міняв би вивід у
            # чеків, які про QR і не знають (знайшло друге коло ревʼю).
            esc.set(align="left", bold=False, double_height=False, double_width=False)
        esc.text("\n\n\n")
        esc.cut()
        _maybe_open_drawer(esc, reg, payload.open_drawer)

    try:
        await device.enqueue(_job, action="lines")
    except PrinterUnavailable as exc:
        # Surface the structured code so the frontend can switch on it
        # ("out_of_paper" → "Закінчився папір", "cover_open" → "Закрийте кришку").
        raise HTTPException(
            status_code=503,
            detail={"code": getattr(exc, "code", "unavailable"), "message": str(exc)},
        )
    return {"status": "printed", "printer_id": reg.descriptor.id}


class LabelPayload(BaseModel):
    image_base64: str
    # The label template's size in mm. The job prints at this size; a job
    # without it, or with a side outside LABEL_JOB_SIDE_MM_RANGE (NaN and
    # Infinity included), prints on the printer's registered paper. The gap
    # falls back to the registration when the job names none.
    width_mm: Optional[float] = None
    height_mm: Optional[float] = None
    gap_mm: Optional[float] = None


@router.post("/label")
async def print_label(
    payload: LabelPayload,
    request: Request,
    printer_id: Optional[str] = Query(default=None),
):
    """Print a pre-rendered label image (base64 PNG) on the label printer.

    Branches on the registration's `protocol`:
      - `escpos`: legacy path, GS v 0 raster bitmap. Works for receipt
        printers configured to print labels (continuous tape, no gap).
      - `tspl` (default for label kind): TSPL `BITMAP` + `PRINT` with
        SIZE/GAP framing so the printer aligns to the next label and
        feeds to tear-off position. This is what XP-246B / 235B etc.
        expect in their factory "LABEL" mode.
      - `zpl` / `epl`: the same bitmap as a ZPL `^GF` graphic or an EPL2
        `GW` graphic for Zebra printers (LP 2824 Plus, GK420...).

    No paper cut either way — label printers use tear-off or continuous
    stock; cutting would jam the mechanism.
    """
    reg, device = await _resolve_printer(request, printer_id, PrinterKind.label)

    # The template's size when the job carries one, else the registered
    # paper (width x height). The image is fitted to that size below.
    paper_height, height_fell_back = registered_label_height_mm(
        getattr(reg, "label_height", None),
    )
    if height_fell_back:
        logger.info(
            "label printer %s has no usable stored label height (%s), "
            "using the default %s mm",
            reg.descriptor.id, getattr(reg, "label_height", None), paper_height,
        )
    (label_width, label_height), from_template = label_job_size_mm(
        payload.width_mm, payload.height_mm, reg.paper_width, paper_height,
    )
    if from_template:
        logger.info("label job for %s prints at the template size %sx%s mm",
                    reg.descriptor.id, label_width, label_height)
    else:
        logger.info(
            "label job for %s carries no usable template size (%s x %s), "
            "printing on the registered paper %sx%s mm",
            reg.descriptor.id, payload.width_mm, payload.height_mm, label_width, label_height,
        )
    gap = payload.gap_mm if payload.gap_mm is not None else getattr(reg, "label_gap", 2.25)
    protocol = getattr(reg, "protocol", PrintProtocol.escpos)
    protocol_value = protocol.value if hasattr(protocol, "value") else str(protocol)
    head_dots = getattr(reg, "head_dots", None)
    head_dots_per_mm = getattr(reg, "head_dots_per_mm", None)
    if protocol_value in ZEBRA_LANGUAGES:
        # Straight to the head's resolution and width: one resample, before
        # binarizing, so thin barcode bars are not lost to a second scaling.
        dot_width = zebra_label_dots(label_width, head_dots, head_dots_per_mm)
        requested_dots = label_dots(label_width, head_dots_per_mm)
        if dot_width < requested_dots:
            logger.info(
                "label for %s is wider than the head: %s dots requested, "
                "printed at %s dots (scaled down on both sides)",
                reg.descriptor.id, requested_dots, dot_width,
            )
    elif protocol_value == PrintProtocol.tspl.value:
        # The whole label at 8 dots/mm (58 mm = 464 dots), not the 48 mm
        # printable width of a 58 mm receipt roll.
        dot_width = label_dots(label_width)
    else:
        # ESC/POS: a receipt-style roll prints its own printable width.
        dot_width = dots_for(label_width)
    # A label language prints exactly the label's size: the template's, or
    # the registered paper's without one. The height follows the label, not
    # the image's proportions (a taller image overran onto the next label, a
    # Zebra cut it). A head narrower than the label scales both sides alike.
    # ESC/POS (a roll with no label frame) keeps the image's proportions
    # unless the job carries a template size.
    prints_label_frame = protocol_value in LABEL_LANGUAGES
    dot_height = (
        max(1, round(label_height * dot_width / label_width))
        if from_template or prints_label_frame else None
    )

    try:
        raw = base64.b64decode(payload.image_base64)
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"invalid image_base64: {exc}")

    # Binarized at the source resolution, then nearest-neighbour scaled. A
    # smoothing resample plus a threshold made barcode bars uneven (some one
    # dot wider than others). A template image is fitted to exactly
    # dot_width x dot_height; an image without a template size is placed on
    # the paper keeping its proportions (see label_on_paper).
    if prints_label_frame and not from_template:
        scaled_height = max(1, round(img.height * dot_width / img.width))
        if scaled_height > dot_height:
            logger.info(
                "label image for %s is taller than the registered paper: "
                "%sx%s px shrunk to fit %sx%s dots",
                reg.descriptor.id, img.width, img.height, dot_width, dot_height,
            )
        img = label_on_paper(img, dot_width, dot_height)
    else:
        img = label_to_dots(img, dot_width, dot_height)
    blob = label_job_bytes(
        protocol,
        img,
        label_width_mm=label_width,
        label_height_mm=label_height,
        gap_mm=gap,
        copies=1,
        head_dots=head_dots,
        dots_per_mm=head_dots_per_mm,
    )
    if blob is None:
        blob = image_to_gs_v_0(img)

    async def _job(esc):
        esc._raw(blob)

    try:
        await device.enqueue(_job, action="label")
    except PrinterUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": getattr(exc, "code", "unavailable"), "message": str(exc)},
        )
    return {
        "status": "printed",
        "printer_id": reg.descriptor.id,
        "protocol": protocol.value if hasattr(protocol, "value") else protocol,
    }


class KitchenItem(BaseModel):
    """One physical item that needs cooking. Each row prints as its own
    self-contained block with position number, name+measurement, table
    and guest — so the kitchen can detach individual items if multiple
    cooks are working the same order."""

    name: str
    qty: int = 1
    note: Optional[str] = None
    position: Optional[int] = None
    measurement: Optional[str] = None
    table: Optional[str] = None
    guest: Optional[str] = None


class KitchenTicket(BaseModel):
    order_number: str
    table: Optional[str] = None
    guest: Optional[str] = None
    items: list[KitchenItem]
    comment: Optional[str] = None


@router.post("/kitchen")
async def print_kitchen(
    payload: KitchenTicket,
    request: Request,
    printer_id: Optional[str] = Query(default=None),
):
    """Kitchen ticket — one self-contained block per physical item so
    the kitchen can clip / tear off rows. Order number is the prominent
    header; the trailing padding is generous (10 blank lines) because
    short tickets curl up on the rail otherwise.

    Defaults to the first registered printer with kind=kitchen."""
    reg, device = await _resolve_printer(request, printer_id, PrinterKind.kitchen)
    chars = reg.chars_per_line
    sep = "=" * chars

    async def _job(esc):
        # --- order header (big & bold) ---
        esc.set(align="left", bold=False, double_height=False, double_width=False)
        esc.text(sep + "\n")
        esc.set(align="center", bold=True, double_height=True, double_width=False)
        esc.text(f"#{payload.order_number}\n")
        esc.set(align="left", bold=False, double_height=False, double_width=False)
        esc.text(sep + "\n")

        # --- one block per item ---
        for index, item in enumerate(payload.items, start=1):
            position = item.position if item.position is not None else index
            esc.set(align="center", bold=False, double_height=True, double_width=False)
            esc.text(f"{position}\n")
            # Item name + measurement big bold left so the cook reads it
            # from across the line.
            esc.set(align="left", bold=True, double_height=True, double_width=False)
            measurement = item.measurement or "--"
            esc.text(f"{item.name} -- {measurement}\n")
            esc.set(align="left", bold=False, double_height=False, double_width=False)
            esc.text(sep + "\n")
            table = item.table or payload.table or "--"
            esc.text(f"Стіл: {table}\n")
            esc.text(sep + "\n")
            guest = item.guest or payload.guest or "--"
            esc.text(f"Гість: {guest}\n")
            if item.note:
                esc.text(sep + "\n")
                esc.text(f"Коментар: {item.note}\n")
            # Two separators close the block — visually distinct from the
            # single-line separators inside it.
            esc.text(sep + "\n")
            esc.text(sep + "\n")

        if payload.comment:
            esc.text(f"Коментар: {payload.comment}\n")
            esc.text(sep + "\n")

        # Tear-off padding — the rail clip needs ~3 cm of blank paper to
        # hold the ticket up, otherwise a 1-item ticket curls under.
        esc.text("\n\n\n\n\n\n\n\n\n\n")
        esc.cut()

    try:
        await device.enqueue(_job, action="kitchen")
    except PrinterUnavailable as exc:
        # Surface the structured code so the frontend can switch on it
        # ("out_of_paper" → "Закінчився папір", "cover_open" → "Закрийте кришку").
        raise HTTPException(
            status_code=503,
            detail={"code": getattr(exc, "code", "unavailable"), "message": str(exc)},
        )
    return {"status": "printed", "printer_id": reg.descriptor.id}
