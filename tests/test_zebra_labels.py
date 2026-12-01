"""Zebra label printers: ZPL II / EPL2 jobs, language detection, ~HS status.

A Zebra (LP 2824 Plus at the client) takes neither TSPL nor ESC/POS: the
TSPL job left it paused with nothing printed.
"""

from __future__ import annotations

import asyncio

import pytest
from PIL import Image

from emulator.zebra_printer import ZebraState, host_identification, host_status
from src.devices import zebra
from src.devices.printer import PrinterDevice, PrinterUnavailable
from src.devices.printer_models import protocol_for_model
from src.services.zebra_render import (
    image_to_epl_graphic,
    image_to_zpl_graphic,
    label_job_bytes,
)


def _tiny() -> Image.Image:
    """8x2: row 0 has only its first dot black, row 1 is white."""
    img = Image.new("1", (8, 2), 1)
    img.putpixel((0, 0), 0)
    return img


# ---------- job builders ----------

def test_zpl_graphic_inverts_pil_bytes_so_one_is_black():
    blob = image_to_zpl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=2.25)
    assert blob == (
        b"^XA^PW320^LL200^LH0,0^MNY^PON"
        b"^FO0,0^GFA,2,2,1,8000^FS^PQ1^XZ"
    )


def test_zpl_on_continuous_stock_sizes_the_label_to_the_image():
    blob = image_to_zpl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=0, copies=3)
    assert b"^MNN" in blob and b"^LL2^" in blob and b"^PQ3^" in blob


def test_row_padding_prints_white():
    # 4 dots wide: the 4 spare bits of each byte must not print as black.
    img = Image.new("1", (4, 1), 1)
    zpl = image_to_zpl_graphic(img, label_width_mm=40, label_height_mm=25, gap_mm=2)
    assert b"^GFA,1,1,1,00^FS" in zpl
    epl = image_to_epl_graphic(img, label_width_mm=40, label_height_mm=25, gap_mm=2)
    assert b"GW0,0,1,1,\xff\n" in epl


def test_epl_graphic_sends_pil_bytes_verbatim_with_gap_and_copies():
    blob = image_to_epl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=2.25, copies=2)
    assert blob == b"\nN\nq320\nQ200,18\nZT\nR0,0\nGW0,0,1,2,\x7f\xff\nP2\n"


def test_epl_gap_is_raised_to_the_printers_minimum():
    blob = image_to_epl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=1)
    assert b"\nQ200,16\n" in blob


def test_epl_on_continuous_stock_has_no_gap():
    blob = image_to_epl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=0)
    assert b"\nQ2,0\n" in blob


@pytest.mark.parametrize("protocol, marker", [
    ("tspl", b"BITMAP"), ("zpl", b"^GFA"), ("epl", b"GW0,0"),
])
def test_each_label_language_gets_its_own_job(protocol, marker):
    blob = label_job_bytes(protocol, _tiny(), label_width_mm=40, label_height_mm=25, gap_mm=2)
    assert marker in blob


def _wide(width: int) -> Image.Image:
    """`width` dots wide, 16 high, the last column black."""
    img = Image.new("1", (width, 16), 1)
    for y in range(16):
        img.putpixel((width - 1, y), 0)
    return img


@pytest.mark.parametrize("protocol", ["zpl", "epl"])
def test_a_label_wider_than_the_head_is_scaled_to_it(protocol):
    # 80 mm = 576 dots on a 448-dot LP 2824 head.
    blob = label_job_bytes(protocol, _wide(576), label_width_mm=80,
                           label_height_mm=25, gap_mm=2)
    if protocol == "zpl":
        assert b"^PW448^" in blob
        fields = blob.split(b"^GFA,")[1].split(b",")
        assert fields[2] == b"56"
        # The right edge survives: the last byte of the first row is black.
        assert fields[3][56 * 2 - 2:56 * 2] != b"00"
    else:
        assert b"\nq448\n" in blob and b"GW0,0,56,12," in blob


@pytest.mark.parametrize("protocol, width", [("zpl", b"^PW448^"), ("epl", b"\nq448\n")])
def test_the_label_width_never_passes_the_head(protocol, width):
    # A narrow image on 80 mm stock: the stated width is still the head's.
    blob = label_job_bytes(protocol, _tiny(), label_width_mm=80,
                           label_height_mm=25, gap_mm=2, head_dots=448)
    assert width in blob


def test_a_wide_head_keeps_the_label_as_is():
    blob = image_to_zpl_graphic(_wide(576), label_width_mm=80, label_height_mm=25,
                                gap_mm=2, head_dots=832)
    # The whole 80 mm label (640 dots) fits a 4-inch head; the image is not shrunk.
    assert b"^PW640^" in blob and b"^GFA,1152,1152,72," in blob


def _bars(width: int, step: int) -> Image.Image:
    """A barcode-like sample: a 1-dot black bar every `step` dots, 8 rows high."""
    img = Image.new("1", (width, 8), 1)
    for x in range(0, width, step):
        for y in range(8):
            img.putpixel((x, y), 0)
    return img


def _black_runs(row: list[int]) -> int:
    return sum(1 for i, v in enumerate(row) if v == 0 and (i == 0 or row[i - 1] != 0))


@pytest.mark.parametrize("width, step", [(576, 4), (1344, 6)])
def test_shrinking_to_the_head_keeps_every_one_dot_bar(width, step):
    # 80 mm at 203 dpi and 112 mm at 300 dpi onto a 448-dot head: resampling
    # the greys again with the usual threshold loses every bar of the second.
    from src.services.zebra_render import fit_to_head

    shrunk = fit_to_head(_bars(width, step), 448)
    assert shrunk.width == 448
    row = [shrunk.getpixel((x, shrunk.height // 2)) for x in range(448)]
    assert _black_runs(row) == len(range(0, width, step))


# A barcode as the app draws it: 24 px/mm, modules of 6 px, every bar edge
# antialiased with a half-grey column on each side.
_BARCODE_MODULES = [1, 1, 2, 1, 3, 2, 1, 1, 4, 1, 2, 3, 1, 1, 2, 2, 1, 3, 1]


def _app_barcode(offset: int, px_per_module: int = 6) -> Image.Image:
    """`offset` px of extra margin: the bars sit off the head's dot grid."""
    width = sum(_BARCODE_MODULES) * px_per_module + 4 * px_per_module
    img = Image.new("L", (width, 12), 255)
    x = px_per_module + offset
    for i, modules in enumerate(_BARCODE_MODULES):
        run = modules * px_per_module
        if i % 2 == 0:                       # even runs are bars
            for y in range(12):
                for dx in range(run):
                    img.putpixel((x + dx, y), 0)
                img.putpixel((x - 1, y), 128)
                img.putpixel((x + run, y), 128)
        x += run
    return img.convert("RGB")


def _runs(row: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for v in row:
        if out and out[-1][0] == v:
            out[-1] = (v, out[-1][1] + 1)
        else:
            out.append((v, 1))
    return out


@pytest.mark.parametrize("dots_per_mm", [8, 12])
@pytest.mark.parametrize("offset", [0, 1, 2])
def test_barcode_bars_keep_uniform_widths_at_the_heads_resolution(dots_per_mm, offset):
    from src.services.bitmap_render import label_to_dots

    src = _app_barcode(offset)
    factor = 24 // dots_per_mm
    bw = label_to_dots(src, src.width // factor)
    row = [bw.getpixel((x, bw.height // 2)) for x in range(bw.width)]
    runs = _runs(row)[1:-1]                  # drop the quiet zones
    dots_per_module = 6 // factor
    assert [n for _, n in runs] == [m * dots_per_module for m in _BARCODE_MODULES]
    assert bw.mode == "1"                    # black and white only, no greys


def test_a_300_dpi_head_gets_its_own_geometry():
    zpl = image_to_zpl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=2.25,
                               head_dots=672, dots_per_mm=12)
    assert b"^PW480^LL300^" in zpl
    epl = image_to_epl_graphic(_tiny(), label_width_mm=40, label_height_mm=25, gap_mm=2.25,
                               head_dots=672, dots_per_mm=12)
    assert b"\nq480\nQ300,27\n" in epl


@pytest.mark.parametrize("width_mm, head, dpmm, expected", [
    (40, 448, 8, 320), (80, 448, 8, 448), (40, 672, 12, 480), (80, 1248, 12, 960),
    (58, 832, 8, 464),   # the whole 58 mm label, not the 48 mm receipt width
])
def test_zebra_labels_are_rendered_at_the_heads_resolution_and_width(width_mm, head, dpmm, expected):
    from src.services.zebra_render import zebra_label_dots

    assert zebra_label_dots(width_mm, head, dpmm) == expected


def test_tspl_is_not_clamped():
    blob = label_job_bytes("tspl", _wide(576), label_width_mm=80,
                           label_height_mm=25, gap_mm=2, head_dots=448)
    assert b"BITMAP 0,0,72,16," in blob


def test_escpos_has_no_label_job():
    assert label_job_bytes("escpos", _tiny(), label_width_mm=40, label_height_mm=25, gap_mm=2) is None


# ---------- language from the name ----------

@pytest.mark.parametrize("label, driver, expected", [
    ("Zebra LP2824", "ZDesigner LP 2824 Plus (ZPL)", "zpl"),
    ("Zebra LP2824 Plus", "ZDesigner LP 2824 Plus (EPL)", "epl"),
    ("Zebra Technologies ZTC LP 2844", None, "epl"),
    ("Zebra Technologies ZTC LP 2824 Plus", None, "zpl"),
    ("ZDesigner GK420d", None, "zpl"),
    ("Label printer", "Zebra ZD220", "zpl"),
    ("4BARCODE 3B-365B", None, "tspl"),
    ("Network printer 192.168.1.50", None, None),
    ("Generic / Text Only", "Generic / Text Only", None),
    # A model family alone is not Zebra naming.
    ("GT800 Label", None, None),
    ("ZD220", None, None),
    # The TSPL table goes before the Zebra name.
    ("Zebra compatible 4BARCODE 3B-365B", None, "tspl"),
    ("ZBR3954282", None, "zpl"),
])
def test_language_from_device_and_driver_name(label, driver, expected):
    assert protocol_for_model(label, driver) == expected


# ---------- printer replies ----------

def _status(paused=False, paper_out=False, head_open=False) -> bytes:
    s1 = f"030,{int(paper_out)},{int(paused)},0200,000,0,0,0,000,0,0,0"
    s2 = f"001,0,{int(head_open)},0,0,2,4,0,00000000,1,000"
    return b"".join(b"\x02" + s.encode() + b"\x03\r\n" for s in (s1, s2, "1234,0"))


@pytest.mark.parametrize("flags, code", [
    ({}, None),
    ({"paper_out": True}, "out_of_paper"),
    ({"head_open": True}, "cover_open"),
    ({"paused": True}, "printer_paused"),
])
def test_host_status_flags_map_to_refusal_codes(flags, code):
    status = zebra.parse_host_status(_status(**flags))
    problem = zebra.status_problem(status)
    assert (problem[0] if problem else None) == code


def test_the_emulators_host_status_is_read():
    state = ZebraState()
    state.paused = True
    assert zebra.parse_host_status(host_status(state)).paused is True


def test_no_or_broken_host_status_is_unknown():
    assert zebra.parse_host_status(b"") is None
    assert zebra.parse_host_status(b"\x02030,0\x03") is None


def _scripted(replies: dict):
    sent: list[bytes] = []

    def exchange(data: bytes, _wait: float) -> bytes:
        sent.append(data)
        return replies.get(data, b"")

    return exchange, sent


# `UQ` answer as the EPL2 guide's configuration printout shows it.
_UQ_REPLY = (b"UKQ1935HLU     V4.70.1A\r\nSerial port:96,N,8,1\r\n"
             b"I8,0,001 rY JF WY\r\nS4 D00 R0,0 ZT UN\r\nq832 Q1022,029\r\n")


def test_probe_zpl_answer_to_host_identification():
    exchange, sent = _scripted({zebra.HOST_IDENTIFICATION: host_identification()})
    assert zebra.probe_label_language(exchange) == zebra.ProbeAnswer("zpl", "LP2824 Plus", 8)
    assert sent == [zebra.HOST_IDENTIFICATION]


def test_host_identification_reports_the_head_resolution():
    assert zebra.zpl_identification(b"\x02ZT230,V72.20.01Z,12,8176KB\x03\r\n") == ("ZT230", 12)


def test_probe_falls_back_to_epl_configuration():
    exchange, _ = _scripted({zebra.EPL_CONFIGURATION: _UQ_REPLY})
    assert zebra.probe_label_language(exchange) == zebra.ProbeAnswer("epl", "UKQ1935HLU")


@pytest.mark.parametrize("hi, uq", [
    # Framed but without a firmware "V..." field and dots/mm.
    (b"\x02hello,world\x03", b""),
    (b"\x02LP2824,V61.17.17Z,9,8176KB\x03", b""),
    # A print server banner or a TSPL error echo is printable, not a UQ answer.
    (b"", b"JetDirect ready\r\n"),
    (b"", b"UKQ1935HLU     V4.70.1A\r\n"),
    (b"", b"ERROR UQ\r\nq832 Q1022,029\r\n"),
])
def test_probe_wants_the_zebra_signature(hi, uq):
    exchange, _ = _scripted({zebra.HOST_IDENTIFICATION: hi, zebra.EPL_CONFIGURATION: uq})
    assert zebra.probe_label_language(exchange) is None


def test_host_status_head_up_is_string_two_field_three():
    # ZPL guide, ~HS string 2: mmm, n (unused), o (head up flag).
    reply = (b"\x02030,0,0,0200,000,0,0,0,000,0,0,0\x03\r\n"
             b"\x02001,1,0,0,0,2,4,0,00000000,1,000\x03\r\n\x021234,0\x03\r\n")
    assert zebra.parse_host_status(reply).head_open is False


def test_probe_with_no_answer_says_not_zebra():
    exchange, sent = _scripted({})
    assert zebra.probe_label_language(exchange) is None
    assert len(sent) == 2


# ---------- registration ----------

def _discover_network(client, auth_headers, monkeypatch, host: str,
                      label: str = "ZBR3954282") -> str:
    from src.devices import scan
    from src.models.printer import NetworkAddress, PrinterDescriptor, PrinterTransport

    desc = PrinterDescriptor(
        id=f"net-{host}", transport=PrinterTransport.network,
        label=label, network=NetworkAddress(host=host, port=9100),
    )
    monkeypatch.setattr(scan, "discover_usb", lambda **_: [])
    monkeypatch.setattr(scan, "discover_network", lambda: [desc])
    client.post("/devices/discover", headers=auth_headers)
    return desc.id


_EPL = zebra.ProbeAnswer("epl", "UKQ1935HLU")


@pytest.mark.parametrize("kind, label, answer, expected, source, asked", [
    ("label", "ZBR3954282", _EPL, "epl", "printer-reply", True),
    # A Zebra name with no answer: the name decides.
    ("label", "ZBR3954282", None, "zpl", "model-table", True),
    ("receipt", "ZBR3954282", _EPL, "zpl", "model-table", False),
    # An ESC/POS roll registered as a label printer is never sent ~HI / UQ.
    ("label", "Network printer 10.0.0.7", _EPL, "tspl", "label-kind", False),
    ("label", "Xprinter XP-365B", _EPL, "tspl", "model-table", False),
    # The name states the language: nothing to ask.
    ("label", "Zebra LP 2844", _EPL, "epl", "model-table", False),
    # A TSPL model in the name is never asked, even next to a Zebra word.
    ("label", "Zebra compatible 4BARCODE 3B-365B", _EPL, "tspl", "model-table", False),
])
def test_registration_asks_only_a_zebra_label_printer_for_its_language(
    client, auth_headers, monkeypatch, kind, label, answer, expected, source, asked,
):
    calls: list = []

    def _probe(descriptor):
        calls.append(descriptor.id)
        return answer

    monkeypatch.setattr(zebra, "probe_descriptor", _probe)
    printer_id = _discover_network(client, auth_headers, monkeypatch,
                                   f"10.0.{len(kind)}.{len(label)}", label)
    r = client.post("/devices/register", headers=auth_headers,
                    json={"id": printer_id, "kind": kind, "paper_width": 58,
                          "label_height": 40})
    assert r.status_code == 200, r.text
    body = r.json()["printer"]
    assert (body["protocol"], body["protocol_source"]) == (expected, source)
    assert bool(calls) is asked


def test_an_auto_detected_language_is_not_kept_without_a_new_answer(
    client, auth_headers, monkeypatch,
):
    answers = [_EPL, None]
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: answers.pop(0))
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.0.0.8")
    body = {"id": printer_id, "kind": "label", "paper_width": 58, "label_height": 40}
    first = client.post("/devices/register", headers=auth_headers, json=body).json()["printer"]
    again = client.post("/devices/register", headers=auth_headers, json=body).json()["printer"]
    assert (first["protocol"], again["protocol"]) == ("epl", "zpl")
    assert again["protocol_source"] == "model-table"


def test_a_usb_zebra_is_known_by_its_vendor_id(tmp_path):
    from src.devices.registry import PrinterRegistry
    from src.models.printer import (
        PrinterDescriptor, PrinterTransport, RegistrationRequest, UsbAddress,
    )

    reg = PrinterRegistry(tmp_path / "printers.json")
    for vendor in (0x0A5F, 0x0483):
        desc = PrinterDescriptor(
            id=f"usb-{vendor}", transport=PrinterTransport.usb, label="USB printer",
            usb=UsbAddress(vendor_id=vendor, product_id=0x0100, in_ep=0x81, out_ep=0x01),
        )
        reg._last_discovery[desc.id] = desc
    asked = [
        reg.language_probe_target(RegistrationRequest(id=f"usb-{v}", kind="label", paper_width=58, label_height=40)) is not None
        for v in (0x0A5F, 0x0483)
    ]
    assert asked == [True, False]


@pytest.mark.parametrize("answer, label, head, dpmm", [
    (zebra.ProbeAnswer("zpl", "LP2824 Plus", 8), "ZBR3954282", 448, 8),
    (zebra.ProbeAnswer("zpl", "GK420d", 8), "ZBR3954282", 832, 8),
    (zebra.ProbeAnswer("zpl", "ZT230", 12), "ZBR3954282", 1248, 12),
    (zebra.ProbeAnswer("zpl", "ZT420", 8), "ZBR3954282", 1344, 8),
    (zebra.ProbeAnswer("zpl", "ZQ520", 8), "ZBR3954282", 576, 8),
    (zebra.ProbeAnswer("zpl", "ZQ510", 8), "ZBR3954282", 384, 8),
    (zebra.ProbeAnswer("zpl", "XX9", 12), "ZBR3954282", 672, 12),
    (zebra.ProbeAnswer("epl", "UKQ1935HLU"), "ZBR3954282", 448, 8),
    (None, "Zebra Technologies ZTC GK420d", 832, 8),
    (None, "ZBR3954282", 448, 8),
    (None, "Xprinter XP-365B", None, None),
])
def test_registration_stores_the_zebra_head_width(
    client, auth_headers, monkeypatch, answer, label, head, dpmm,
):
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: answer)
    printer_id = _discover_network(client, auth_headers, monkeypatch, f"10.1.0.{len(label)}", label)
    body = client.post("/devices/register", headers=auth_headers,
                       json={"id": printer_id, "kind": "label", "paper_width": 58, "label_height": 40}).json()["printer"]
    assert (body["head_dots"], body["head_dots_per_mm"]) == (head, dpmm)


@pytest.mark.parametrize("protocol", ["zpl", "epl"])
def test_code_page_probe_never_reaches_a_zebra(client, auth_headers, monkeypatch, protocol):
    from src.devices.registry import PrinterRegistry

    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.0.0.11")
    client.post("/devices/register", headers=auth_headers,
                json={"id": printer_id, "kind": "label", "protocol": protocol,
                      "paper_width": 58, "label_height": 40})

    async def _no_device(*_a, **_k):
        pytest.fail("the printer was opened")

    monkeypatch.setattr(PrinterRegistry, "get_device", _no_device)
    r = client.post(f"/devices/{printer_id}/probe-codepage", headers=auth_headers)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "codepage_probe_not_supported"


def test_the_operators_language_survives_a_registration_without_one(
    client, auth_headers, monkeypatch,
):
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.0.0.12",
                                   "Network printer 10.0.0.12")
    client.post("/devices/register", headers=auth_headers,
                json={"id": printer_id, "kind": "label", "protocol": "zpl",
                      "paper_width": 58, "label_height": 40})
    again = client.post("/devices/register", headers=auth_headers,
                        json={"id": printer_id, "kind": "label", "paper_width": 58, "label_height": 40}).json()["printer"]
    assert (again["protocol"], again["protocol_source"]) == ("zpl", "operator")


def _registry_with(tmp_path, descriptor):
    from src.devices.registry import PrinterRegistry

    reg = PrinterRegistry(tmp_path / "printers.json")
    reg._last_discovery[descriptor.id] = descriptor
    return reg


@pytest.mark.parametrize("change", [
    {"label": "Xprinter XP-365B"},
    {"usb": {"vendor_id": 0x0A5F, "product_id": 0x0200, "in_ep": 0x81, "out_ep": 0x01}},
    {"usb": {"vendor_id": 0x2D37, "product_id": 0x0100, "in_ep": 0x81, "out_ep": 0x01}},
    {"network": {"host": "10.0.0.99", "port": 9100}},
    {"windows": {"printer_name": "Labels", "driver_name": "Xprinter XP-365B"}},
])
def test_another_device_at_the_same_id_drops_the_operators_language(tmp_path, change):
    from src.models.printer import PrinterDescriptor, RegistrationRequest

    first = PrinterDescriptor(
        id="p1", transport="usb", label="Zebra LP2824",
        usb={"vendor_id": 0x0A5F, "product_id": 0x0100, "in_ep": 0x81, "out_ep": 0x01},
        network={"host": "10.0.0.5", "port": 9100},
        windows={"printer_name": "Labels", "driver_name": "ZDesigner LP 2824"},
    )
    reg = _registry_with(tmp_path, first)
    reg.register(RegistrationRequest(id="p1", kind="label", protocol="epl", paper_width=58, label_height=40))
    reg._last_discovery["p1"] = first.model_copy(update={
        k: type(getattr(first, k))(**v) if isinstance(v, dict) else v for k, v in change.items()
    })
    again = reg.register(RegistrationRequest(id="p1", kind="label", paper_width=58, label_height=40))
    assert again.protocol_source != "operator"

    # The same device keeps it, also when a field is not known this time.
    reg._last_discovery["p1"] = first
    reg.register(RegistrationRequest(id="p1", kind="label", protocol="epl", paper_width=58, label_height=40))
    reg._last_discovery["p1"] = first.model_copy(update={"windows": None})
    kept = reg.register(RegistrationRequest(id="p1", kind="label", paper_width=58, label_height=40))
    assert (kept.protocol.value, kept.protocol_source) == ("epl", "operator")


def test_operator_language_choice_is_not_probed(client, auth_headers, monkeypatch):
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: pytest.fail("probed"))
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.0.0.9")
    r = client.post("/devices/register", headers=auth_headers,
                    json={"id": printer_id, "kind": "label", "protocol": "epl",
                          "paper_width": 58, "label_height": 40})
    assert r.json()["printer"]["protocol"] == "epl"


def test_a_zebra_label_printer_is_not_migrated_to_tspl(tmp_path):
    import json

    from src.devices.registry import PrinterRegistry

    entry = {
        "descriptor": {"id": "z1", "transport": "network", "label": "n",
                       "network": {"host": "10.0.0.2", "port": 9100}},
        "kind": "label", "protocol": "zpl", "protocol_source": "default",
    }
    path = tmp_path / "printers.json"
    path.write_text(json.dumps({"printers": [entry]}), encoding="utf-8")
    reg = PrinterRegistry(path)
    reg.load()
    assert reg.get_registration("z1").protocol.value == "zpl"


# ---------- the device: status before the job, no ESC/POS ----------

class _Handle:
    def __init__(self) -> None:
        self.raw: list[bytes] = []

    def _raw(self, data: bytes) -> None:
        self.raw.append(data)

    def cut(self, *_a, **_k) -> None:
        self.raw.append(b"\x1dV")

    def cashdraw(self, *_a, **_k) -> None:
        self.raw.append(b"\x1bp")

    def set(self, **_k) -> None:
        pass

    def text(self, s: str) -> None:
        self.raw.append(str(s).encode())

    def paper_status(self):
        self.raw.append(b"\x10\x04")
        return 2

    def is_online(self):
        self.raw.append(b"\x10\x04")
        return True


def _zebra_device(protocol: str, monkeypatch, status_reply: bytes, **config):
    dev = PrinterDevice("z", {"enabled": True, "paper_width": 58, "protocol": protocol,
                              "connection": "network", "host": "h", **config})
    handle = _Handle()
    dev._printer = handle
    asked: list[bytes] = []

    def _exchange(data: bytes, _wait: float) -> bytes:
        asked.append(data)
        return status_reply

    monkeypatch.setattr(dev, "_exchange_on_handle", lambda: _exchange)
    return dev, handle, asked


async def _run(dev, job):
    dev._worker_task = asyncio.create_task(dev._worker())
    try:
        await asyncio.wait_for(dev.enqueue(job), timeout=5)
    finally:
        await dev.disconnect()


@pytest.mark.asyncio
async def test_a_paused_zpl_printer_refuses_before_any_byte(monkeypatch):
    dev, handle, asked = _zebra_device("zpl", monkeypatch, _status(paused=True))

    async def _job(printer):
        printer._raw(b"^XA^XZ")

    with pytest.raises(PrinterUnavailable) as err:
        await _run(dev, _job)
    assert err.value.code == "printer_paused"
    assert asked == [zebra.HOST_STATUS]
    assert handle.raw == []


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol, asked_expected", [("zpl", [b"~HS"]), ("epl", [])])
async def test_a_zebra_receipt_is_one_label_job_without_escpos(monkeypatch, protocol, asked_expected):
    dev, handle, asked = _zebra_device(protocol, monkeypatch, b"")

    async def _job(printer):
        printer.text("Line one\n")
        printer.text("Line two\n")
        printer.cashdraw(0)
        printer.cut()

    await _run(dev, _job)
    blob = b"".join(handle.raw)
    assert asked == asked_expected
    assert b"\x10\x04" not in blob and b"\x1dv0" not in blob
    assert b"\x1dV" not in blob and b"\x1bp" not in blob
    marker = b"^GFA" if protocol == "zpl" else b"GW0,0"
    assert blob.count(marker) == 1


@pytest.mark.asyncio
async def test_a_receipt_on_a_300_dpi_zebra_prints_at_its_physical_size(monkeypatch):
    dev, handle, _ = _zebra_device("zpl", monkeypatch, b"", head_dots=672, head_dots_per_mm=12)

    async def _job(printer):
        printer.text("Line one\n")

    await _run(dev, _job)
    blob = b"".join(handle.raw)
    # 58 mm = 384 dots at 8 dots/mm, 576 at 12: 72 bytes a row.
    assert blob.split(b"^GFA,")[1].split(b",")[2] == b"72"


# ---------- a label job prints at its template size ----------

@pytest.mark.parametrize("job, expected", [
    ((30, 20), ((30, 20), True)),
    ((57.5, 29.9), ((58, 30), True)),    # the app stores one decimal
    ((None, None), ((58, 25), False)),   # no template size: registered paper
    ((30, None), ((58, 25), False)),
    ((0, 20), ((58, 25), False)),
    ((10, 200), ((10, 200), True)),      # the edges of the accepted range
    ((200, 10), ((200, 10), True)),
    ((float("nan"), 20), ((58, 25), False)),
    ((30, float("inf")), ((58, 25), False)),
    ((1e9, 20), ((58, 25), False)),      # would be a gigantic bitmap
    ((-30, 20), ((58, 25), False)),
    ((9.9, 20), ((58, 25), False)),
    ((30, 200.1), ((58, 25), False)),
])
def test_the_template_size_wins_over_the_registered_paper(job, expected):
    from src.models.printer import label_job_size_mm

    assert label_job_size_mm(*job, 58, 25) == expected


@pytest.mark.parametrize("stored, expected", [
    (40, (40, False)),
    (10, (10, False)),
    (0, (40, True)),        # would print a label one dot tall
    (None, (40, True)),
])
def test_an_unusable_stored_label_height_falls_back_to_the_default(stored, expected):
    from src.models.printer import registered_label_height_mm

    assert registered_label_height_mm(stored) == expected


def _capture_label_jobs(monkeypatch) -> list[bytes]:
    from src.devices.registry import PrinterRegistry

    sent: list[bytes] = []

    class _Device:
        def is_connected(self):
            return True

        async def enqueue(self, job, action):
            class _Esc:
                def _raw(self, blob):
                    sent.append(blob)
            await job(_Esc())
            return None

    async def _get_device(self, _pid):
        return _Device()

    monkeypatch.setattr(PrinterRegistry, "get_device", _get_device)
    return sent


# 30x20 mm at 8 dots/mm is 240x160 dots (30 bytes per row); the registered
# 58x25 mm paper is 464 dots wide (a Zebra clamps it to its 448-dot head)
# and 200 long. Without a template size the bitmap is the paper: 464x200 on
# TSPL, 448x193 (56 bytes per row, both sides scaled alike) on a Zebra.
@pytest.mark.parametrize(
    "protocol, template_marker, bitmap_marker, paper_marker, paper_bitmap_marker", [
        ("tspl", b"SIZE 30 mm, 20 mm\r\n", b"BITMAP 0,0,30,160,",
         b"SIZE 58 mm, 25 mm\r\n", b"BITMAP 0,0,58,200,"),
        ("zpl", b"^PW240^LL160", b"^GFA,4800,4800,30,",
         b"^PW448^LL200", b"^GFA,10808,10808,56,"),
        ("epl", b"q240\nQ160,", b"GW0,0,30,160,",
         b"q448\nQ200,", b"GW0,0,56,193,"),
    ])
def test_a_printer_registered_before_2_0_prints_the_template_size(
    client, auth_headers, monkeypatch, protocol, template_marker, bitmap_marker, paper_marker,
    paper_bitmap_marker,
):
    """A label printer stored with the old default paper (58x25 mm) prints a
    30x20 mm template at 30x20 mm without a new registration; only a job
    without a template size falls back to the registered paper. The bitmap
    is exactly the template's size even when the image's proportions differ
    (it neither overruns onto the next label nor is cut)."""
    import base64
    import io

    sent = _capture_label_jobs(monkeypatch)
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.9.0.2")
    r = client.post("/devices/register", headers=auth_headers, json={
        "id": printer_id, "kind": "label", "protocol": protocol,
        "paper_width": 58, "label_height": 25,
    })
    assert r.status_code == 200, r.text
    buf = io.BytesIO()
    Image.new("RGB", (360, 256), "black").save(buf, "PNG")   # 12 px/mm, taller
    image = base64.b64encode(buf.getvalue()).decode()

    for body in ({"width_mm": 30, "height_mm": 20}, {}):
        r = client.post("/print/label", headers=auth_headers,
                        params={"printer_id": printer_id},
                        json={"image_base64": image, **body})
        assert r.status_code == 200, r.text

    assert template_marker in sent[0]
    assert bitmap_marker in sent[0]
    assert paper_marker in sent[1]
    # The image's own proportions would give 464x330 (a Zebra 448x319);
    # it is shrunk onto the paper instead.
    assert paper_bitmap_marker in sent[1]
    if protocol == "tspl":
        # Shrunk, not stretched: white margins beside the black image
        # (PIL bytes go verbatim, 0xFF = white).
        assert b"\xff" in sent[1].split(b"BITMAP", 1)[1]


def test_an_image_without_a_template_size_keeps_its_proportions_on_the_paper():
    """Scaled to the paper width, not stretched to the paper height: the
    rest of the label stays white. A taller image is shrunk to the paper
    height and centred, not cut."""
    from src.services.bitmap_render import label_on_paper

    black = Image.new("RGB", (100, 50), "black")
    shorter = label_on_paper(black, 200, 300)
    assert shorter.size == (200, 300)
    assert shorter.getpixel((199, 99)) == 0      # the image: 200x100, black
    assert shorter.getpixel((0, 100)) == 255     # below it: white paper

    taller = label_on_paper(black, 200, 60)      # 120x60, centred
    assert taller.size == (200, 60)
    assert taller.getpixel((40, 59)) == 0        # the bottom row is printed
    assert taller.getpixel((159, 0)) == 0
    assert taller.getpixel((39, 30)) == 255      # white margins either side
    assert taller.getpixel((160, 30)) == 255


def test_a_bad_template_size_prints_on_the_paper_and_a_capped_width_is_logged(
    client, auth_headers, monkeypatch, caplog,
):
    """NaN, Infinity or an absurd size never fails the job (no 500): it
    prints on the registered paper. A template wider than the Zebra head
    prints scaled down to the head, and the log says so with both widths."""
    import base64
    import io
    import logging

    sent = _capture_label_jobs(monkeypatch)
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.9.0.4")
    r = client.post("/devices/register", headers=auth_headers, json={
        "id": printer_id, "kind": "label", "protocol": "zpl",
        "paper_width": 58, "label_height": 25,
    })
    assert r.status_code == 200, r.text
    buf = io.BytesIO()
    Image.new("RGB", (360, 256), "white").save(buf, "PNG")
    image = base64.b64encode(buf.getvalue()).decode()

    caplog.set_level(logging.INFO, logger="src.routes.print_routes")
    for size in ('NaN, "height_mm": 20', '30, "height_mm": Infinity', '1e9, "height_mm": 20'):
        r = client.post("/print/label", headers={**auth_headers, "Content-Type": "application/json"},
                        params={"printer_id": printer_id},
                        content=f'{{"image_base64": "{image}", "width_mm": {size}}}')
        assert r.status_code == 200, r.text
        assert b"^PW448^LL200" in sent[-1]
    assert "640 dots requested" not in caplog.text

    r = client.post("/print/label", headers=auth_headers, params={"printer_id": printer_id},
                    json={"image_base64": image, "width_mm": 80, "height_mm": 20})
    assert r.status_code == 200, r.text
    assert "640 dots requested, printed at 448 dots" in caplog.text


@pytest.mark.parametrize("protocol, markers", [
    # The whole 58 mm label (464 dots = 58 bytes), not the 48 mm receipt width.
    ("tspl", (b"SIZE 58 mm, 40 mm\r\n", b"BITMAP 0,0,58,320,")),
    ("escpos", ()),
])
def test_a_58_mm_tspl_label_prints_its_whole_width(
    client, auth_headers, monkeypatch, protocol, markers,
):
    import base64
    import io

    sent = _capture_label_jobs(monkeypatch)
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.9.0.3")
    client.post("/devices/register", headers=auth_headers, json={
        "id": printer_id, "kind": "label", "protocol": protocol,
        "paper_width": 58, "label_height": 40,
    })
    buf = io.BytesIO()
    Image.new("RGB", (696, 480), "white").save(buf, "PNG")
    r = client.post("/print/label", headers=auth_headers, params={"printer_id": printer_id},
                    json={"image_base64": base64.b64encode(buf.getvalue()).decode(),
                          "width_mm": 58, "height_mm": 40})
    assert r.status_code == 200, r.text
    for marker in markers:
        assert marker in sent[0]
    if protocol == "escpos":
        # A receipt-style roll keeps its 384-dot printable width: GS v 0
        # with 48 bytes per row.
        assert sent[0][:6] == b"\x1dv0\x00" + bytes([48, 0])


# ---------- a label printer is registered with its paper ----------

@pytest.mark.parametrize("body, accepted", [
    ({"paper_width": 58, "label_height": 40}, True),
    ({"paper_width": 20, "label_height": 10}, True),
    ({"paper_width": 200, "label_height": 200}, True),
    ({"label_height": 40}, False),                       # width not given
    ({"paper_width": 58}, False),                        # height not given
    ({"paper_width": 19, "label_height": 40}, False),
    ({"paper_width": 201, "label_height": 40}, False),
    ({"paper_width": 58, "label_height": 9}, False),
    ({"paper_width": 58, "label_height": 201}, False),
    ({"paper_width": 58.5, "label_height": 40}, False),  # whole millimetres
])
def test_a_label_printer_is_registered_with_its_paper_size(body, accepted):
    from pydantic import ValidationError

    from src.models.printer import RegistrationRequest
    from src.routes.devices import ManualRegistrationRequest, ManualUsbRegistrationRequest

    for model, extra in (
        (RegistrationRequest, {"id": "p1"}),
        (ManualRegistrationRequest, {"host": "10.0.0.5"}),
        (ManualUsbRegistrationRequest,
         {"vendor_id": 1, "product_id": 2, "in_ep": 0x81, "out_ep": 3}),
    ):
        try:
            model(kind="label", **extra, **body)
            ok = True
        except ValidationError:
            ok = False
        assert ok is accepted, (model.__name__, body)
    # Receipt roles keep their paper select and need no height.
    RegistrationRequest(id="p1", kind="receipt")
    RegistrationRequest(id="p1", kind="kitchen", paper_width=80)


def test_a_label_printer_stored_without_a_height_prints_40_mm_tall():
    from src.models.printer import PrinterRegistration

    reg = PrinterRegistration.model_validate({
        "descriptor": {"id": "p1", "transport": "network", "label": "Zebra"},
        "kind": "label", "paper_width": 58,
    })
    assert (reg.paper_width, reg.label_height) == (58, 40)


def _viewer_state(web) -> dict:
    import json
    import urllib.request

    with urllib.request.urlopen(f"http://127.0.0.1:{web.server_port}/state", timeout=5) as r:
        return json.loads(r.read())


def _start_zebra_emulator():
    from emulator.escpos_printer import PrinterState as LabelStore
    from emulator.label_printer import start_web_thread
    from emulator.zebra_printer import start_server_thread

    store, zebra_state = LabelStore(), ZebraState()
    raw_port = start_server_thread("127.0.0.1", 0, store, zebra_state)
    web = start_web_thread("127.0.0.1", 0, store, zebra_state)
    return raw_port, web, zebra_state


def test_a_label_printer_prints_on_its_registered_paper_on_the_emulator(
    client, auth_headers, monkeypatch,
):
    """End to end over a socket: Device Handler prints to the Zebra emulator
    and every label shows up on the emulator's web page. A job prints at the
    template size it carries, a job without one on the registered paper; the
    head still clamps a label wider than itself."""
    import base64
    import io
    import time
    import urllib.request

    from src.devices import scan
    from src.models.printer import NetworkAddress, PrinterDescriptor, PrinterTransport

    raw_port, web, _ = _start_zebra_emulator()
    try:
        desc = PrinterDescriptor(
            id="net-zebra-emu", transport=PrinterTransport.network, label="ZBR3954282",
            network=NetworkAddress(host="127.0.0.1", port=raw_port),
        )
        monkeypatch.setattr(scan, "discover_usb", lambda **_: [])
        monkeypatch.setattr(scan, "discover_network", lambda: [desc])
        monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
        client.post("/devices/discover", headers=auth_headers)

        def _register(width_mm: int, height_mm: int) -> None:
            r = client.post("/devices/register", headers=auth_headers, json={
                "id": desc.id, "kind": "label", "protocol": "zpl",
                "paper_width": width_mm, "label_height": height_mm,
            })
            assert r.status_code == 200, r.text

        def _job(width_mm: int, height_mm: int, *, send_size: bool = True) -> None:
            buf = io.BytesIO()
            Image.new("RGB", (width_mm * 8, height_mm * 8), "white").save(buf, "PNG")
            body = {"image_base64": base64.b64encode(buf.getvalue()).decode()}
            if send_size:
                body.update(width_mm=width_mm, height_mm=height_mm)
            r = client.post("/print/label", headers=auth_headers,
                            params={"printer_id": desc.id}, json=body)
            assert r.status_code == 200, r.text

        _register(40, 30)
        _job(100, 50)
        _job(58, 40, send_size=False)
        _register(100, 50)
        _job(40, 25)
        deadline = time.monotonic() + 10
        while len(_viewer_state(web)["labels"]) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        labels = _viewer_state(web)["labels"]
        with urllib.request.urlopen(
            f"http://127.0.0.1:{web.server_port}/label/{labels[0]['id']}.png", timeout=5,
        ) as r:
            png = r.read()
    finally:
        web.shutdown()
        web.server_close()
    # 203 dpi: a 100x50 mm template is clamped to the LP 2824 Plus head
    # (448 dots) by 400 dots; a job without a size prints on the registered
    # 40x30 mm (320x240); a 40x25 mm template on a printer registered with
    # 100x50 mm paper prints 320x200. The page lists the newest first.
    sizes = [(rec["width"], rec["height"]) for rec in reversed(labels)]
    assert sizes == [(448, 400), (320, 240), (320, 200)]
    assert Image.open(io.BytesIO(png)).size == (320, 200)   # newest: labels[0]


def test_a_tspl_job_pauses_the_zebra_and_the_pages_feed_resumes_it():
    import socket
    import time
    import urllib.request

    raw_port, web, zebra_state = _start_zebra_emulator()
    try:
        with socket.create_connection(("127.0.0.1", raw_port), timeout=5) as sock:
            sock.sendall(b"SIZE 40 mm, 25 mm\r\nCLS\r\nPRINT 1\r\n")
        deadline = time.monotonic() + 5
        while not _viewer_state(web)["device"]["paused"] and time.monotonic() < deadline:
            time.sleep(0.05)
        paused = _viewer_state(web)
        urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{web.server_port}/feed", method="POST"), timeout=5).read()
        resumed = _viewer_state(web)
    finally:
        web.shutdown()
        web.server_close()
    assert paused["device"]["paused"] and "TSPL" in paused["device"]["pause_reason"]
    assert paused["labels"] == []
    assert resumed["device"]["paused"] is False and not zebra_state.paused


def test_the_test_print_of_a_label_printer_uses_its_registered_paper(
    client, auth_headers, monkeypatch,
):
    from src.devices.registry import PrinterRegistry

    sent: list[bytes] = []

    class _Device:
        def is_connected(self):
            return True

        async def enqueue(self, job, action):
            class _Esc:
                def _raw(self, blob):
                    sent.append(blob)
            await job(_Esc())
            return None

    async def _get_device(self, _pid):
        return _Device()

    monkeypatch.setattr(PrinterRegistry, "get_device", _get_device)
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.9.0.1")
    client.post("/devices/register", headers=auth_headers, json={
        "id": printer_id, "kind": "label", "protocol": "zpl",
        "paper_width": 40, "label_height": 30,
    })
    r = client.post(f"/devices/{printer_id}/test-print", headers=auth_headers)
    assert r.status_code == 200, r.text
    # The registered 40x30 mm paper: 320 dots wide, 240 long.
    assert b"^PW320^LL240" in sent[0]


def test_the_test_print_of_a_58_mm_tspl_label_uses_its_whole_width(
    client, auth_headers, monkeypatch,
):
    sent = _capture_label_jobs(monkeypatch)
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: None)
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.9.0.4")
    client.post("/devices/register", headers=auth_headers, json={
        "id": printer_id, "kind": "label", "protocol": "tspl",
        "paper_width": 58, "label_height": 40,
    })
    r = client.post(f"/devices/{printer_id}/test-print", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert b"BITMAP 0,0,58," in sent[0]   # 464 dots, not the 384 of a receipt roll
