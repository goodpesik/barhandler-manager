"""Zebra label printers: ZPL II / EPL2 jobs, language detection, ~HS status.

A Zebra (LP 2824 Plus at the client) takes neither TSPL nor ESC/POS: the
TSPL job left it paused with nothing printed.
"""

from __future__ import annotations

import asyncio

import pytest
from PIL import Image

from emulator.zebra_printer import PrinterState, host_identification, host_status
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
    state = PrinterState()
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


def test_probe_zpl_answer_to_host_identification():
    exchange, sent = _scripted({zebra.HOST_IDENTIFICATION: host_identification()})
    assert zebra.probe_label_language(exchange) == "zpl"
    assert sent == [zebra.HOST_IDENTIFICATION]


def test_probe_falls_back_to_epl_configuration():
    exchange, _ = _scripted({zebra.EPL_CONFIGURATION: b"UKQ1935HLU V4.70.1A\r\nS4 D10\r\n"})
    assert zebra.probe_label_language(exchange) == "epl"


def test_probe_with_no_answer_says_not_zebra():
    exchange, sent = _scripted({})
    assert zebra.probe_label_language(exchange) is None
    assert len(sent) == 2


# ---------- registration ----------

def _discover_network(client, auth_headers, monkeypatch, host: str) -> str:
    from src.devices import scan
    from src.models.printer import NetworkAddress, PrinterDescriptor, PrinterTransport

    desc = PrinterDescriptor(
        id=f"net-{host}", transport=PrinterTransport.network,
        label=f"Network printer {host}", network=NetworkAddress(host=host, port=9100),
    )
    monkeypatch.setattr(scan, "discover_usb", lambda **_: [])
    monkeypatch.setattr(scan, "discover_network", lambda: [desc])
    client.post("/devices/discover", headers=auth_headers)
    return desc.id


@pytest.mark.parametrize("kind, answer, expected, source, asked", [
    ("label", "zpl", "zpl", "printer-reply", True),
    ("label", None, "tspl", "label-kind", True),
    ("receipt", "zpl", "escpos", "default", False),
])
def test_registration_asks_only_a_label_printer_for_its_language(
    client, auth_headers, monkeypatch, kind, answer, expected, source, asked,
):
    calls: list = []

    def _probe(descriptor):
        calls.append(descriptor.id)
        return answer

    monkeypatch.setattr(zebra, "probe_descriptor", _probe)
    printer_id = _discover_network(client, auth_headers, monkeypatch, f"10.0.0.{len(kind)}")
    r = client.post("/devices/register", headers=auth_headers,
                    json={"id": printer_id, "kind": kind, "paper_width": 58})
    assert r.status_code == 200, r.text
    body = r.json()["printer"]
    assert (body["protocol"], body["protocol_source"]) == (expected, source)
    assert bool(calls) is asked


def test_operator_language_choice_is_not_probed(client, auth_headers, monkeypatch):
    monkeypatch.setattr(zebra, "probe_descriptor", lambda _d: pytest.fail("probed"))
    printer_id = _discover_network(client, auth_headers, monkeypatch, "10.0.0.9")
    r = client.post("/devices/register", headers=auth_headers,
                    json={"id": printer_id, "kind": "label", "protocol": "epl"})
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


def _zebra_device(protocol: str, monkeypatch, status_reply: bytes):
    dev = PrinterDevice("z", {"enabled": True, "paper_width": 58, "protocol": protocol,
                              "connection": "network", "host": "h"})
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
