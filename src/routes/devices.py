"""Device discovery + registration routes.

Workflow (frontend-driven):

  1. Settings UI presses "Виявити пристрої"
     → POST /devices/discover  -> [{ id, transport, label, ... }]

  2. User picks one card, assigns role + nickname, submits
     → POST /devices/register  body: { id, kind, nickname, paper_width }
     A label printer also sends label_height: its paper is paper_width x
     label_height mm, used by the test print and by a label job that
     carries no template size (a job with one prints at the template size).
     The chosen id is what the frontend stores in app settings.

  3. Later, when printing, the frontend passes ?printer_id=<id> (or
     omits it to use the registered "receipt" default).

  4. To clear:
     → DELETE /devices/{id}
"""

import asyncio
import logging

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import Field, ValidationError, field_validator
from typing import Any, Optional

from src.devices import win_queue, zebra
from src.devices.printer import PrinterUnavailable
from src.devices.registry import SettingsRefused, UnknownPrinter
from src.services.device_address import checked_device_host
from src.models.printer import (
    LABEL_LANGUAGES,
    ZEBRA_LANGUAGES,
    PrintProtocol,
    PrinterDescriptor,
    PrinterKind,
    PrinterRegistration,
    LabelPaperRequest,
    PrinterSettingsChange,
    RegistrationRequest,
)


class ManualRegistrationRequest(LabelPaperRequest):
    """Body for POST /devices/register-manual.

    Register a NETWORK printer by IP:port that discovery can't find — e.g. an
    Epson RT fiscal printer on its EpsonFPMate HTTP port (80), or the
    `emulator.fiscal_epos` emulator (default 8095). `kind=fiscal_it` for RT.
    """

    host: str = Field(min_length=1)
    port: int = Field(default=80, ge=1, le=65535)
    kind: PrinterKind = PrinterKind.fiscal_it
    nickname: Optional[str] = None
    label: Optional[str] = None
    paper_width: int = 80
    label_height: Optional[int] = None


class ManualUsbRegistrationRequest(LabelPaperRequest):
    """Body for POST /devices/register-usb-manual.

    Register a USB printer by explicit VID/PID/endpoints when discovery can't
    see it — a vendor-specific-class thermal the scan skips, or a unit CUPS is
    holding. Read the four hex values off `scripts/usb_probe.py` output
    (e.g. line `0483:5011  ... eps=2` with endpoints `0x81` in / `0x03` out).

    String values are parsed as HEX (with or without a `0x` prefix), matching
    how VID/PID/endpoints are printed everywhere in this domain; integers pass
    through unchanged.
    """

    vendor_id: int = Field(ge=0, le=0xFFFF)
    product_id: int = Field(ge=0, le=0xFFFF)
    in_ep: int = Field(ge=0, le=0xFF)
    out_ep: int = Field(ge=0, le=0xFF)
    serial: Optional[str] = None
    kind: PrinterKind = PrinterKind.receipt
    nickname: Optional[str] = None
    label: Optional[str] = None
    paper_width: int = 58
    label_height: Optional[int] = None
    render_mode: str = "bitmap"
    code_page: Optional[str] = None
    drawer_pin: Optional[int] = 0

    @field_validator("vendor_id", "product_id", "in_ep", "out_ep", mode="before")
    @classmethod
    def _as_hex(cls, v):
        if isinstance(v, str):
            s = v.strip().lower()
            if s.startswith("0x"):
                s = s[2:]
            return int(s, 16)
        return v
from src.services.bitmap_render import render_paragraph
from src.services.zebra_render import (
    DOTS_PER_MM,
    label_dots,
    label_job_bytes,
    to_head_resolution,
    zebra_label_dots,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def _registry(request: Request):
    return request.app.state.registry


def _is_termux() -> bool:
    """True iff we're running under Termux on Android.

    `PREFIX=/data/data/com.termux/files/usr` is the canonical marker —
    Termux itself sets it in every shell, and no non-Termux process
    would write that value. More reliable than `platform.system()`,
    which returns "Linux" on Android same as on Ubuntu.
    """
    import os
    return os.environ.get("PREFIX", "").startswith("/data/data/com.termux/")


def _discovery_warnings() -> list[dict]:
    """Platform-specific advisories the frontend should surface as
    "this is why discovery looked empty" hints instead of a blank list.

    Most cases are about Bluetooth: classic-BT from Python is fiddly on
    every desktop OS that isn't Linux + BlueZ, so silently returning
    `[]` from `discover_bluetooth()` would be misleading.
    """
    import platform

    warnings: list[dict] = []
    # Termux on Android: no USB without termux-usb permissions, no BT
    # without a companion APK. Network printers (ESC/POS over TCP /
    # bonjour) is the only viable transport. Show this prominently so
    # the operator doesn't waste time hunting for a "Discover" feature
    # that physically can't work on the platform.
    if _is_termux():
        warnings.append({
            "code": "android_network_only",
            "message": (
                "На Android підтримуються лише мережеві принтери. "
                "USB-доступ потребує дозволу через termux-usb для "
                "кожного пристрою окремо, а Bluetooth-discover на "
                "Android вимагає окремого Companion APK (ще не реалізовано). "
                "Підключіть принтер до Wi-Fi і скористайтесь пошуком."
            ),
        })
        return warnings

    system = platform.system()
    if system == "Darwin":
        warnings.append({
            "code": "bluetooth_unsupported",
            "message": (
                "Пошук Bluetooth-принтерів на macOS недоступний — "
                "з'єднайте принтер у Системних налаштуваннях та "
                "зареєструйте вручну за IP / MAC."
            ),
        })
    elif system == "Windows":
        warnings.append({
            "code": "bluetooth_unsupported",
            "message": (
                "Пошук Bluetooth-принтерів на Windows недоступний — "
                "з'єднайте принтер у Налаштування → Bluetooth та "
                "використайте Zadig для доступу через WinUSB."
            ),
        })
    elif system == "Linux":
        import shutil
        if not shutil.which("bluetoothctl"):
            warnings.append({
                "code": "bluetooth_unsupported",
                "message": (
                    "Встановіть `bluez` (та з'єднайте принтер) щоб "
                    "увімкнути Bluetooth-пошук на цьому хості."
                ),
            })
    return warnings



def _printer_detail(exc: PrinterUnavailable) -> dict:
    """The same 503 body as /print/*, so the frontend reads one shape."""
    return {"code": getattr(exc, "code", "unavailable"), "message": str(exc)}


async def _test_print_answer(device, job_ref, answer: dict) -> dict:
    """`answer` with status «printed», or «queued_not_printed» for a spooler
    job that is still in the Windows queue after the bounded wait.

    Win32Raw returns once the spooler has ACCEPTED the job; an offline or
    blocked queue keeps it and nothing comes out.
    """
    queue = getattr(device, "spool_queue_name", None)
    if queue:
        stuck = await win_queue.wait_until_left(queue, job_ref)
        if stuck is not None:
            problem = stuck.problem()
            reason = (
                problem[1] if problem
                else f"{queue}: the job is still in the Windows print queue "
                     f"after {win_queue.DRAIN_WAIT_S:.0f}s"
            )
            return {
                **answer, "status": "queued_not_printed", "reason": reason,
                "queue": stuck.as_dict(),
            }
    return {"status": "printed", **answer}

@router.post("/discover")
async def discover(request: Request) -> dict:
    """Scan every supported transport and return the candidates.

    Discovery blocks — zeroconf, pyusb, and the socket port-scan all
    hold the calling thread for ~2-3 seconds. Hand it off to the
    default executor so the FastAPI event loop stays responsive for
    health probes from the frontend during the sweep.

    Response includes `warnings[]` for platform-specific situations
    the operator should know about (e.g. Bluetooth discovery skipped
    on macOS) so a blank `printers` array isn't ambiguous.
    """
    registry = _registry(request)
    usb_report: dict = {}
    descriptors: list[PrinterDescriptor] = await asyncio.to_thread(
        registry.discover, usb_report,
    )
    # BH-179 — what the USB bus looked like, so "nothing found" can be told
    # apart from "found it and walked past it". Without this the only way to
    # learn why a plugged-in printer is missing is to have the operator run
    # scripts/usb_probe.py by hand.
    return {
        "printers": [d.model_dump() for d in descriptors],
        "warnings": _discovery_warnings(),
        "usb_scan": usb_report,
    }


@router.get("")
async def list_registered(request: Request) -> dict:
    regs: list[PrinterRegistration] = _registry(request).all_registrations()
    return {"printers": [r.model_dump() for r in regs]}


@router.get("/scan")
async def scan(request: Request) -> dict:
    """Alias for /devices/discover (kept for backwards compat)."""
    return await discover(request)


@router.post("/register")
async def register(payload: RegistrationRequest, request: Request) -> dict:
    registry = _registry(request)
    probed = None
    target = registry.language_probe_target(payload)
    if target is not None:
        # Blocking socket / USB reads: off the event loop.
        probed = await asyncio.to_thread(zebra.probe_descriptor, target)
    try:
        reg = registry.register(payload, probe=probed)
    except UnknownPrinter as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"printer": reg.model_dump()}


@router.post("/register-manual")
async def register_manual(payload: ManualRegistrationRequest, request: Request) -> dict:
    """Register a network printer by IP:port (discovery can't reach fpmate
    HTTP devices). Mirrors POST /terminal/register-manual, the address
    rule included: only the shop's own network, a name stored resolved."""
    host = await checked_device_host(payload.host, payload.port, "printer")
    registry = _registry(request)
    descriptor = registry.add_manual_descriptor(
        host=host,
        port=payload.port,
        label=payload.label,
    )
    reg = registry.register(
        RegistrationRequest(
            id=descriptor.id,
            kind=payload.kind,
            nickname=payload.nickname,
            paper_width=payload.paper_width,
            label_height=payload.label_height,
        )
    )
    return {"printer": reg.model_dump()}


@router.post("/register-usb-manual")
async def register_usb_manual(
    payload: ManualUsbRegistrationRequest, request: Request
) -> dict:
    """Register a USB printer by explicit VID/PID/endpoints when discovery
    can't see it (vendor-specific class the scan skips, or CUPS holding the
    device). Mirrors POST /devices/register-manual, which is network-only."""
    registry = _registry(request)
    descriptor = registry.add_manual_descriptor_usb(
        vendor_id=payload.vendor_id,
        product_id=payload.product_id,
        in_ep=payload.in_ep,
        out_ep=payload.out_ep,
        serial=payload.serial,
        label=payload.label,
    )
    reg = registry.register(
        RegistrationRequest(
            id=descriptor.id,
            kind=payload.kind,
            nickname=payload.nickname,
            paper_width=payload.paper_width,
            label_height=payload.label_height,
            render_mode=payload.render_mode,
            code_page=payload.code_page,
            drawer_pin=payload.drawer_pin,
        )
    )
    return {"printer": reg.model_dump()}


@router.patch("/{printer_id}")
async def change_settings(
    printer_id: str, request: Request, body: Any = Body(...),
) -> dict:
    """Change settings of a registered printer without registering it again:
    only the fields sent change, every other one (drawer contact, code page,
    label gap, the Zebra head) stays as stored. Same paper rule as the
    dashboard and registration (`check_paper`). A fiscal_it printer takes
    only a new nickname: any other field is refused with 409 before its
    value is validated.
    """
    registry = _registry(request)
    try:
        registry.check_settable(printer_id, body.keys() if isinstance(body, dict) else ())
    except UnknownPrinter as exc:
        logger.warning("printer settings change refused for %s: unknown printer", printer_id)
        raise HTTPException(status_code=404, detail=str(exc))
    except SettingsRefused as exc:
        logger.warning("printer settings change refused for %s: %s", printer_id, exc)
        raise HTTPException(status_code=409, detail={
            "code": "setting_not_supported", "message": str(exc),
        })
    try:
        payload = PrinterSettingsChange.model_validate(body)
    except ValidationError as exc:
        # The same 422 FastAPI answers for a body it validates itself.
        errors = exc.errors(include_url=False, include_context=False)
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in errors], body=body)
    target = registry.settings_probe_target(printer_id, payload)
    probed = None
    if target is not None:
        probed = await asyncio.to_thread(zebra.probe_descriptor, target)
    try:
        reg, changed = registry.change_settings(printer_id, payload, probe=probed)
    except SettingsRefused as exc:
        logger.warning("printer settings change refused for %s: %s", printer_id, exc)
        raise HTTPException(status_code=409, detail={
            "code": "setting_not_supported", "message": str(exc),
        })
    except ValueError as exc:
        logger.warning("printer settings change refused for %s: %s", printer_id, exc)
        raise HTTPException(status_code=422, detail={
            "code": "invalid_paper", "message": str(exc),
        })
    if changed:
        logger.info("printer %s settings changed: %s", printer_id, describe_changes(changed))
    else:
        logger.info("printer %s settings change named no new value", printer_id)
    return {"printer": reg.model_dump(), "changed": sorted(changed)}


def describe_changes(changed: dict) -> str:
    """`field: before -> after` per changed field. The nickname is operator
    text, so only its being changed is logged."""
    parts = []
    for name in sorted(changed):
        before, after = changed[name]
        parts.append(name if name == "nickname" else f"{name}: {before!r} -> {after!r}")
    return "; ".join(parts)


@router.delete("/{printer_id}")
async def unregister(printer_id: str, request: Request) -> dict:
    try:
        _registry(request).unregister(printer_id)
    except UnknownPrinter as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"status": "removed", "id": printer_id}


# A handful of cyrillic tables every common ESC/POS firmware exposes.
# (codec name in Python, table number sent via ESC t <n>).
_CYR_TABLES = [
    ("cp866", 17),
    ("cp1251", 46),
    ("cp1251", 33),
    ("cp1125", 44),
    ("cp855", 34),
    ("iso8859_5", 38),
]


@router.post("/{printer_id}/probe-codepage")
async def probe_codepage(printer_id: str, request: Request) -> dict:
    """Print a labelled cyrillic sample with each common code page so the
    operator can eyeball the receipt and pick the encoding that reads
    correctly. The chosen one then goes into the printer's registration
    via POST /devices/register.
    """
    registry = _registry(request)
    try:
        reg = registry.get_registration(printer_id)
    except UnknownPrinter as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    protocol = getattr(reg, "protocol", PrintProtocol.escpos)
    protocol_value = protocol.value if hasattr(protocol, "value") else str(protocol)
    if protocol_value in ZEBRA_LANGUAGES:
        # The probe is ESC/POS (`ESC t n`) plus raw text; a ZPL / EPL2 printer
        # would take the text lines as commands. Labels are bitmaps there, so
        # the code page does not matter.
        logger.warning("code page probe refused for %s: protocol %s", printer_id, protocol_value)
        raise HTTPException(status_code=409, detail={
            "code": "codepage_probe_not_supported",
            "message": f"code page probe is ESC/POS only; this printer speaks {protocol_value}",
        })
    try:
        device = await registry.get_device(printer_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"printer connect failed: {exc}")
    if not device.is_connected():
        raise HTTPException(status_code=503, detail="printer_unavailable")

    sample = "Готівка їєіґ — тест"

    async def _job(esc):
        esc.set(align="left", bold=False)
        esc.text("=== code page probe ===\n")
        for codec, table in _CYR_TABLES:
            label = f"[{codec} / table {table}]"
            esc._raw(b"\x1bt" + bytes([table]))
            try:
                encoded = sample.encode(codec, errors="replace")
            except LookupError:
                continue
            esc._raw(label.encode("ascii", errors="replace") + b"\n")
            esc._raw(encoded + b"\n")
        # restore a reasonable default for the cut + next print
        esc._raw(b"\x1bt" + bytes([0]))
        esc.text("=======================\n\n\n")
        esc.cut()

    try:
        await device.enqueue(_job, action="codepage-probe")
    except PrinterUnavailable as exc:
        # BH-183 — keep the code, as /print/* does: a plain-string detail
        # left the test print showing a generic failure for paper, cover or
        # render problems.
        raise HTTPException(status_code=503, detail=_printer_detail(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"status": "printed", "tables_tried": [{"codec": c, "table": t} for c, t in _CYR_TABLES]}


@router.post("/{printer_id}/test-print")
async def test_print(printer_id: str, request: Request) -> dict:
    """Print a friendly demo receipt using the printer's current settings.

    The frontend uses this on the Settings → Printers screen to let the
    operator visually confirm a registration before saving it for real
    transactions ("залишити цей режим" / "спробувати інший"). The output
    exercises every text style the production renderers use — header,
    body, bold total, footer with Ukrainian-specific glyphs — so any
    issue surfaces in one print.
    """
    registry = _registry(request)
    try:
        reg = registry.get_registration(printer_id)
    except UnknownPrinter as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        device = await registry.get_device(printer_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"printer connect failed: {exc}")
    if not device.is_connected():
        raise HTTPException(status_code=503, detail="printer_unavailable")

    # Label printers (TSPL, and Zebra ZPL / EPL2) silently drop or choke on
    # ESC/POS bytes, so the legacy demo below would return 200 with nothing
    # physically on the roll. Send a label job in the printer's own language
    # instead — same builder the production /print/label uses, but with a
    # self-describing payload.
    protocol = getattr(reg, "protocol", PrintProtocol.escpos)
    # BH-160 — гілка TSPL більше НЕ прив'язана до ролі «лейбл».
    #
    # Було `kind == label and protocol == tspl`. Через це чековий тест на
    # етикетковому залізі йшов ESC/POS-шляхом, повертав 200 і не друкував
    # нічого: прошивка приймає байти й мовчки їх викидає. Саме ця відповідь
    # «відправлено на друк» при порожньому ролику коштувала виїзду до
    # клієнта. Мова пристрою вирішує, чим слати; роль — лише що саме.
    protocol_value = protocol.value if hasattr(protocol, "value") else str(protocol)
    if protocol_value in LABEL_LANGUAGES:
        # The registered paper: the test print has no label template.
        label_width, label_height = reg.paper_width, reg.label_height
        gap = getattr(reg, "label_gap", 2.25)
        head_dots = getattr(reg, "head_dots", None)
        head_dots_per_mm = getattr(reg, "head_dots_per_mm", None) or DOTS_PER_MM
        zebra_head = protocol_value in ZEBRA_LANGUAGES
        if zebra_head:
            # Text at 8 dots/mm, as wide as the head allows, then enlarged
            # to the head's resolution: the same physical size on any head.
            dot_width = zebra_label_dots(label_width, head_dots, head_dots_per_mm)
            dot_width = dot_width * DOTS_PER_MM // head_dots_per_mm
        else:
            # TSPL: the whole label at 8 dots/mm, as /print/label prints it.
            dot_width = label_dots(label_width)
        lines = [
            "ТЕСТ ДРУКУ",
            reg.nickname or reg.descriptor.label or "label",
            f"{label_width}x{label_height} mm",
            f"gap {gap:g} mm  {protocol_value}",
        ]
        img = render_paragraph(
            "\n".join(lines),
            width_px=dot_width,
            bold=True,
            align="center",
        )
        if zebra_head:
            img = to_head_resolution(img, head_dots_per_mm)
        blob = label_job_bytes(
            protocol_value,
            img,
            label_width_mm=label_width,
            label_height_mm=label_height,
            gap_mm=gap,
            copies=1,
            head_dots=head_dots,
            dots_per_mm=head_dots_per_mm,
        )

        async def _label_job(esc):
            esc._raw(blob)

        try:
            job_ref = await device.enqueue(_label_job, action="test-print")
        except PrinterUnavailable as exc:
            raise HTTPException(status_code=503, detail=_printer_detail(exc))
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        return await _test_print_answer(device, job_ref, {
            "printer_id": printer_id,
            "protocol": protocol_value,
        })

    chars = reg.chars_per_line

    async def _job(esc):
        esc.set(align="center", bold=True)
        esc.text(f"Тестовий друк\n")
        esc.set(align="left", bold=False)
        esc.text("-" * chars + "\n")
        esc.text(f"Принтер: {reg.nickname or reg.descriptor.label}\n")
        esc.text(f"Режим:   {reg.render_mode}\n")
        if reg.code_page:
            esc.text(f"Page:    {reg.code_page}\n")
        esc.text(f"Папір:   {reg.paper_width}мм ({chars} символів)\n")
        esc.text("-" * chars + "\n")
        # Visual width gauge — should fill exactly to the right edge.
        ruler = "0123456789" * ((chars // 10) + 1)
        esc.text(ruler[:chars] + "\n")
        esc.text("-" * chars + "\n")
        # Style sample
        esc.text("Звичайний текст\n")
        esc.set(bold=True)
        esc.text("Жирний текст\n")
        esc.set(bold=False)
        esc.set(double_height=True)
        esc.text("Великий\n")
        esc.set(double_height=False)
        esc.text("-" * chars + "\n")
        # Ukrainian sanity: each line is a hard test for code-page / glyph
        esc.text("Деруни      2 x 100.00 ГРН\n")
        esc.text("Реберця     1 x 300.00 ГРН\n")
        esc.text("Готівка / Картка / Еквайринг\n")
        esc.text("Українські:  і ї є ґ І Ї Є Ґ\n")
        esc.text("Сума:        1 234.56 грн\n")
        esc.text("Дата:        21.04.2026 09:15\n")
        esc.text("Тире/лапки:  — «текст»\n")
        esc.text("-" * chars + "\n")
        esc.set(align="center")
        esc.text("Якщо всі рядки читаються\n")
        esc.text("без ?, |, або зайвих символів —\n")
        esc.text("обирай цей режим у Settings.\n")
        esc.set(align="left")
        esc.text("\n\n")
        esc.cut()

    try:
        job_ref = await device.enqueue(_job, action="test-print")
    except PrinterUnavailable as exc:
        # BH-183 — keep the code, as /print/* does: a plain-string detail
        # left the test print showing a generic failure for paper, cover or
        # render problems.
        raise HTTPException(status_code=503, detail=_printer_detail(exc))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return await _test_print_answer(device, job_ref, {
        "printer_id": printer_id,
        "render_mode": reg.render_mode,
        "code_page": reg.code_page,
    })
