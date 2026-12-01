"""Persistent printer registry models.

A `PrinterDescriptor` is what the manager hands the frontend during
discovery — enough info to identify a physical printer and reconnect to
it later. The `id` is stable across reboots and replugs: it's a hash of
`transport + vendor:product:serial` for USB, `transport + host:port` for
network, `transport + mac` for Bluetooth, so the frontend can store one
ID and rely on the manager to find the printer again.

A `PrinterRegistration` adds the operator's choice — role (receipt vs
kitchen vs label) and a custom label — and is persisted to `printers.json`.
"""

from __future__ import annotations

import hashlib
from enum import Enum
from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PrinterKind(str, Enum):
    receipt = "receipt"
    kitchen = "kitchen"
    label = "label"
    # PET-237 — Italian Epson RT fiscal printer (Fiscal ePOS-Print over HTTP,
    # NOT ESC/POS). Registered manually by IP:port; driven by fiscal_it/routes.
    fiscal_it = "fiscal_it"


class PrinterTransport(str, Enum):
    usb = "usb"
    network = "network"
    bluetooth = "bluetooth"
    # Windows print spooler (win32print RAW). The printer stays a NORMAL
    # Windows printer usable by every app — no WinUSB/Zadig, non-exclusive.
    # This is the DEFAULT USB path on Windows; libusb is Mac/Linux only.
    windows_spooler = "windows_spooler"


class PrintProtocol(str, Enum):
    """Wire protocol the printer's firmware speaks.

    Most 58/80mm thermal receipt printers default to ESC/POS — that's
    what `esc._raw(GS v 0 ...)` expects. Dedicated label printers like
    Xprinter XP-246B/235B ship in "LABEL" / TSPL mode (`Print mode:
    LABEL` on self-test) and silently ignore ESC/POS commands. For
    those we send TSPL bitmap commands instead.

    Operators can flip an XP-246B to ESC/POS via the Xprinter Diag
    Tool, but TSPL is the better default for label printers because
    it has proper label/gap awareness and tear-off positioning.

    Zebra desktop label printers (LP/TLP 2824/2844, GK/GC/GX420, ZD...)
    speak neither ESC/POS nor TSPL: they take ZPL II, and the older ones
    without "Plus" in the name take EPL2 only.
    """

    escpos = "escpos"
    tspl = "tspl"
    zpl = "zpl"
    epl = "epl"


# Protocols that print a whole label per job (one bitmap, no ESC/POS bytes).
LABEL_LANGUAGES = frozenset({PrintProtocol.tspl.value, PrintProtocol.zpl.value, PrintProtocol.epl.value})
# Zebra languages: the pre-job status query is ~HS (ZPL) or none (EPL2),
# never the ESC/POS DLE EOT.
ZEBRA_LANGUAGES = frozenset({PrintProtocol.zpl.value, PrintProtocol.epl.value})


class UsbAddress(BaseModel):
    vendor_id: int
    product_id: int
    in_ep: int
    out_ep: int
    serial: Optional[str] = None


class NetworkAddress(BaseModel):
    host: str
    port: int = 9100


class BluetoothAddress(BaseModel):
    mac: str
    channel: int = 1


class WindowsSpoolerAddress(BaseModel):
    """A named printer in the Windows print spooler (win32print)."""

    printer_name: str
    # Queue details read at discovery (GetPrinter level 2), so support can see
    # which queue sits on which port. A snapshot, not live state.
    port_name: Optional[str] = None
    driver_name: Optional[str] = None
    status_flags: Optional[list[str]] = None
    jobs: Optional[int] = None


class PrinterDescriptor(BaseModel):
    """Everything the manager needs to reach a physical printer."""

    model_config = ConfigDict(use_enum_values=True)

    id: str                       # stable across reboots — see make_id()
    transport: PrinterTransport
    label: str                    # human-readable, e.g. "STMicro POS"
    manufacturer: Optional[str] = None
    product: Optional[str] = None
    usb: Optional[UsbAddress] = None
    network: Optional[NetworkAddress] = None
    bluetooth: Optional[BluetoothAddress] = None
    windows: Optional[WindowsSpoolerAddress] = None


# A label printer is registered with its paper: width x height in whole
# millimetres, entered by the operator from the roll that is loaded. A label
# job prints at the size of the label template it carries (`width_mm` x
# `height_mm`); the registered paper is used only for a job without a
# template size and for the test print (see label_job_size_mm). Bounds match
# the product app's registration form.
LABEL_WIDTH_MM_RANGE = (20, 200)
LABEL_HEIGHT_MM_RANGE = (10, 200)
# A label printer stored without a height prints this tall.
DEFAULT_LABEL_HEIGHT_MM = 40
# A template size a label job may carry, each side in mm. A size outside it
# (or not a finite number) is not printed: the job falls back to the
# registered paper instead of rendering a huge bitmap.
LABEL_JOB_SIDE_MM_RANGE = (10, 200)


def label_job_size_mm(
    job_width_mm: Optional[float],
    job_height_mm: Optional[float],
    paper_width_mm: int,
    paper_height_mm: int,
) -> tuple[tuple[int, int], bool]:
    """The size a label job prints at and whether it is the template's.

    The template size the job carries wins, rounded to whole millimetres
    (the app stores it with one decimal). A job without a usable size
    prints on the registered paper: no size, or a side outside
    LABEL_JOB_SIDE_MM_RANGE (NaN and Infinity included).
    """
    if _is_label_job_side(job_width_mm) and _is_label_job_side(job_height_mm):
        return (int(job_width_mm + 0.5), int(job_height_mm + 0.5)), True
    return (paper_width_mm, paper_height_mm), False


def registered_label_height_mm(stored_mm: Optional[int]) -> tuple[int, bool]:
    """The registered label height to print on and whether it fell back.

    A stored height outside LABEL_HEIGHT_MM_RANGE (0, missing) would print
    a label one dot tall; the default height of earlier registrations is
    used instead."""
    low, high = LABEL_HEIGHT_MM_RANGE
    if stored_mm is not None and low <= stored_mm <= high:
        return stored_mm, False
    return DEFAULT_LABEL_HEIGHT_MM, True


def _is_label_job_side(value_mm: Optional[float]) -> bool:
    # NaN fails both comparisons and Infinity is above the range.
    low, high = LABEL_JOB_SIDE_MM_RANGE
    return value_mm is not None and low <= value_mm <= high


def check_label_paper(width_mm: Optional[int], height_mm: Optional[int]) -> None:
    """Refuse a label printer registration without a sane paper size."""
    for name, value, (low, high) in (
        ("paper_width", width_mm, LABEL_WIDTH_MM_RANGE),
        ("label_height", height_mm, LABEL_HEIGHT_MM_RANGE),
    ):
        if value is None:
            raise ValueError(f"{name} (mm) is required for a label printer")
        if not low <= value <= high:
            raise ValueError(f"{name} must be {low}..{high} mm for a label printer, got {value}")


# The two common receipt rolls: the dashboard offers them first in its paper
# select. Any width inside LABEL_WIDTH_MM_RANGE is legal on every role and
# language; the stored width is always the one the operator gave.
RECEIPT_PAPER_WIDTHS_MM = (58, 80)
PAPER_ROLES = frozenset({"receipt", "kitchen"})
# Gap between two labels on the roll, in mm.
LABEL_GAP_MM_RANGE = (0, 20)

# The roles an operator picks for a printer in the dashboard and the admin
# apps; a fiscal_it printer is registered by its own route and stays one.
OperatorRole = Literal["receipt", "kitchen", "label"]
RenderMode = Literal["bitmap", "native"]
# Cash drawer kick contact: 0, 1, or None for no drawer.
DrawerPin = Optional[Literal[0, 1]]
LabelGap = Optional[float]


def check_label_gap(gap_mm: Optional[float]) -> None:
    low, high = LABEL_GAP_MM_RANGE
    if gap_mm is not None and not low <= gap_mm <= high:
        raise ValueError(f"label_gap must be {low}..{high} mm, got {gap_mm}")


def check_label_height(height_mm: Optional[int]) -> None:
    low, high = LABEL_HEIGHT_MM_RANGE
    if height_mm is not None and not low <= height_mm <= high:
        raise ValueError(f"label_height must be {low}..{high} mm, got {height_mm}")


def check_paper(kind, protocol, width_mm: Optional[int], height_mm: Optional[int]) -> None:
    """The one paper rule, for registration, the settings change and the
    dashboard: a receipt, kitchen or label printer takes any width inside
    LABEL_WIDTH_MM_RANGE, whatever its language; a label printer also names
    a height inside LABEL_HEIGHT_MM_RANGE. A fiscal_it printer prints on its
    own fixed roll and is not checked. `protocol` does not narrow the width:
    the paper loaded is what the printer has."""
    kind_value = getattr(kind, "value", kind)
    if kind_value == PrinterKind.label.value:
        check_label_paper(width_mm, height_mm)
        return
    if kind_value in PAPER_ROLES:
        low, high = LABEL_WIDTH_MM_RANGE
        if width_mm is None or not low <= width_mm <= high:
            raise ValueError(
                f"paper_width must be {low}..{high} mm for a {kind_value} printer, got {width_mm}"
            )


class LabelPaperRequest(BaseModel):
    """A registration body: the paper must pass `check_paper`, and a label
    printer must name its paper size. The width is stored exactly as sent."""

    @model_validator(mode="after")
    def _paper_is_legal(self):
        kind = getattr(self, "kind", None)
        width = self.paper_width
        if kind == PrinterKind.label and "paper_width" not in self.model_fields_set:
            width = None
        check_paper(kind, getattr(self, "protocol", None), width, self.label_height)
        return self


class PrinterRegistration(BaseModel):
    """User's persistent choice — which physical printer plays which role."""

    descriptor: PrinterDescriptor
    kind: PrinterKind = PrinterKind.receipt
    nickname: Optional[str] = None         # e.g. "Бар-чек" / "Кухня"
    paper_width: int = 58                  # mm, as the operator gave it (see check_paper); >= 80 prints 48 chars
    render_mode: str = "bitmap"            # "bitmap" (default) | "native"
    code_page: Optional[str] = None        # only used when render_mode=native
    drawer_pin: Optional[int] = 0          # 0 / 1 / None to disable
    # Wire protocol — see PrintProtocol. Default escpos covers every
    # receipt-style printer; flip to tspl for dedicated label printers
    # (XP-246B / 235B / 237B) shipping in `Print mode: LABEL`.
    protocol: PrintProtocol = PrintProtocol.escpos
    # BH-160 — звідки взявся протокол: "operator" (вибрав у дашборді),
    # "model-table" (впізнали модель), "default" (не впізнали, взяли ESC/POS).
    # Видно в /devices і в dump_config, щоб підтримка не гадала, чому пристрій
    # говорить саме цією мовою.
    protocol_source: str = "default"
    # Label paper: `paper_width` x `label_height` (mm), used by the test
    # print and by a label job without a template size; see
    # label_job_size_mm and check_label_paper.
    label_height: int = DEFAULT_LABEL_HEIGHT_MM  # mm — physical label length
    label_gap: float = 2.25                # mm — gap between labels
    # Zebra print head width in dots (ZPL / EPL2 only): a wider label is
    # scaled down to it. None → the narrow 2-inch head (448).
    head_dots: Optional[int] = None
    # Zebra head resolution in dots per mm (`~HI`: 6, 8, 12, 24); the label
    # is rendered at it. None → 8 (203 dpi).
    head_dots_per_mm: Optional[int] = None

    @property
    def chars_per_line(self) -> int:
        return 48 if self.paper_width >= 80 else 32


class RegistrationRequest(LabelPaperRequest):
    """Body for POST /devices/register — frontend sends the discovered
    descriptor back along with its chosen role / nickname / paper config."""

    id: str = Field(min_length=1)
    kind: PrinterKind = PrinterKind.receipt
    nickname: Optional[str] = None
    paper_width: int = 58
    # Free values, as released versions sent and stored them; only the
    # settings change (PrinterSettingsChange) narrows them.
    render_mode: str = "bitmap"
    code_page: Optional[str] = None
    drawer_pin: Optional[int] = 0
    protocol: Optional[PrintProtocol] = None  # None → auto: tspl for label, escpos otherwise
    label_height: Optional[int] = None
    label_gap: Optional[float] = None


# `protocol: "auto"` in a settings change: forget the operator's language and
# detect it again, as a registration that names none does.
AUTO_PROTOCOL = "auto"


class PrinterSettingsChange(BaseModel):
    """Body for PATCH /devices/{id}: only the fields sent are changed.

    Everything the dashboard and the admin apps let an operator set on a
    registered printer. Fields left out keep their stored value. The paper
    rule is `check_paper`, applied to the printer as it will be after the
    change (see `PrinterRegistry.change_settings`).
    """

    model_config = ConfigDict(extra="forbid")

    kind: Optional[OperatorRole] = None
    nickname: Optional[str] = Field(default=None, max_length=100)
    paper_width: Optional[int] = None
    label_height: Optional[int] = None
    label_gap: LabelGap = None
    protocol: Optional[Union[PrintProtocol, Literal["auto"]]] = None
    code_page: Optional[str] = Field(default=None, max_length=32)
    drawer_pin: DrawerPin = None
    render_mode: Optional[RenderMode] = None

    @model_validator(mode="after")
    def _values_are_settable(self):
        given = self.model_fields_set
        if not given:
            raise ValueError("no settings given")
        # Only these may be cleared with null: a nameless printer, no code
        # page, no drawer. The rest always has a value.
        for name in given - {"nickname", "code_page", "drawer_pin"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        if "label_gap" in given:
            check_label_gap(self.label_gap)
        if "label_height" in given:
            # Bounded on every role: a receipt printer that speaks a label
            # language prints its test page this tall.
            check_label_height(self.label_height)
        return self


def make_id(transport: PrinterTransport, *parts: str) -> str:
    """Generate a stable id for a physical printer.

    The hash inputs are transport + the immutable address bits — never
    the human label — so the same physical device always lands on the
    same id even if its manufacturer string changes between firmware
    revisions.
    """
    payload = ":".join([transport.value, *parts]).encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:12]
