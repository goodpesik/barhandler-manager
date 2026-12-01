"""End-to-end: discover → register → list → unregister."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from src.constants import DEFAULT_API_KEY
from src.models.printer import (
    PrinterDescriptor,
    PrinterRegistration,
    PrinterTransport,
    UsbAddress,
    make_id,
)
from src.server import create_app


@pytest.fixture
def fake_usb_printer() -> PrinterDescriptor:
    """A descriptor that looks like what `discover_usb()` returns for
    an STMicro-class 58 mm printer — tests can pin against this without
    needing real hardware."""
    return PrinterDescriptor(
        id=make_id(PrinterTransport.usb, "0456", "0808", ""),
        transport=PrinterTransport.usb,
        label="STMicro POS Printer",
        manufacturer="STMicroelectronics",
        product="USB POS Printer",
        usb=UsbAddress(vendor_id=0x0456, product_id=0x0808, in_ep=0x81, out_ep=0x03),
    )


@pytest.fixture
def client_with_usb(
    config: dict,
    fake_usb_printer: PrinterDescriptor,
):
    """Same setup as `client` but USB discovery returns one fake unit."""
    with patch("src.devices.scan.discover_usb", return_value=[fake_usb_printer]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]):
        app = create_app(config)
        with TestClient(app) as c:
            yield c


def test_discover_returns_fake_printer(
    client_with_usb: TestClient,
    auth_headers: dict,
    fake_usb_printer: PrinterDescriptor,
) -> None:
    response = client_with_usb.post("/devices/discover", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert len(body["printers"]) == 1
    assert body["printers"][0]["id"] == fake_usb_printer.id


def test_register_persists_to_disk(
    client_with_usb: TestClient,
    auth_headers: dict,
    fake_usb_printer: PrinterDescriptor,
    tmp_registry: Path,
) -> None:
    # Prime the registry with one discovered printer so /register knows
    # which descriptor matches the id.
    client_with_usb.post("/devices/discover", headers=auth_headers)

    register_response = client_with_usb.post(
        "/devices/register",
        headers=auth_headers,
        json={
            "id": fake_usb_printer.id,
            "kind": "receipt",
            "nickname": "Бар-чек",
            "paper_width": 58,
        },
    )
    assert register_response.status_code == 200
    reg = register_response.json()["printer"]
    assert reg["nickname"] == "Бар-чек"
    assert reg["kind"] == "receipt"

    # printers.json should now hold the registration on disk so the
    # next process boot picks it up — that's the persistence contract
    # the install / upgrade flow depends on.
    assert tmp_registry.exists()
    on_disk = json.loads(tmp_registry.read_text())
    assert on_disk["printers"][0]["descriptor"]["id"] == fake_usb_printer.id


def test_register_then_list_then_unregister(
    client_with_usb: TestClient,
    auth_headers: dict,
    fake_usb_printer: PrinterDescriptor,
) -> None:
    client_with_usb.post("/devices/discover", headers=auth_headers)
    client_with_usb.post(
        "/devices/register",
        headers=auth_headers,
        json={"id": fake_usb_printer.id, "kind": "receipt", "nickname": "Test"},
    )

    listed = client_with_usb.get("/devices", headers=auth_headers).json()
    assert len(listed["printers"]) == 1

    deleted = client_with_usb.delete(
        f"/devices/{fake_usb_printer.id}", headers=auth_headers,
    )
    assert deleted.status_code in (200, 204)

    listed_after = client_with_usb.get("/devices", headers=auth_headers).json()
    assert listed_after["printers"] == []


def test_register_unknown_printer_fails(
    client_with_usb: TestClient, auth_headers: dict,
) -> None:
    # Calling register without a prior discover (or with a totally
    # made-up id) must 404, not silently invent a descriptor.
    response = client_with_usb.post(
        "/devices/register",
        headers=auth_headers,
        json={"id": "deadbeef", "kind": "receipt"},
    )
    assert response.status_code == 404


def test_discover_includes_bluetooth_warning_on_darwin(
    client: TestClient, auth_headers: dict,
) -> None:
    # macOS has no userland classic-BT discovery from Python; the
    # response must say so explicitly instead of returning an empty
    # printers array with no explanation.
    with patch("platform.system", return_value="Darwin"):
        response = client.post("/devices/discover", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    codes = [w["code"] for w in body.get("warnings", [])]
    assert "bluetooth_unsupported" in codes


def test_discover_warnings_empty_on_supported_linux(
    client: TestClient, auth_headers: dict,
) -> None:
    # Linux with bluetoothctl available is the happy path — no warnings
    # because Bluetooth discovery is actually attempted.
    with patch("platform.system", return_value="Linux"), \
         patch("shutil.which", return_value="/usr/bin/bluetoothctl"):
        response = client.post("/devices/discover", headers=auth_headers)
    body = response.json()
    assert body.get("warnings", []) == []


def test_register_usb_manual_without_discovery(
    client: TestClient, auth_headers: dict, tmp_registry: Path,
) -> None:
    # A vendor-specific USB printer discovery can't see is registered by
    # explicit VID/PID/endpoints — no prior /devices/discover call.
    response = client.post(
        "/devices/register-usb-manual",
        headers=auth_headers,
        json={
            "vendor_id": "0483",   # hex string, as read off usb_probe.py
            "product_id": "5011",
            "in_ep": "0x81",
            "out_ep": "0x03",
            "kind": "receipt",
            "nickname": "SP-POS58IV",
            "paper_width": 58,
        },
    )
    assert response.status_code == 200
    printer = response.json()["printer"]
    assert printer["descriptor"]["transport"] == "usb"
    assert printer["descriptor"]["usb"]["vendor_id"] == 0x0483
    assert printer["descriptor"]["usb"]["product_id"] == 0x5011
    assert printer["descriptor"]["usb"]["in_ep"] == 0x81
    assert printer["nickname"] == "SP-POS58IV"

    # id is computed exactly like discover_usb() would, so it's stable and
    # persisted for reuse on the next boot.
    expected_id = make_id(PrinterTransport.usb, "0483", "5011", "")
    assert printer["descriptor"]["id"] == expected_id
    saved = json.loads(tmp_registry.read_text())
    assert saved["printers"][0]["descriptor"]["id"] == expected_id


@pytest.mark.parametrize("path, address", [
    ("/devices/register-usb-manual",
     {"vendor_id": "0483", "product_id": "5011", "in_ep": "0x81", "out_ep": "0x03"}),
    ("/devices/register-manual", {"host": "10.0.0.21", "port": 9100}),
])
def test_a_manual_label_registration_keeps_its_paper_size(
    client: TestClient, auth_headers: dict, tmp_registry: Path, path, address,
) -> None:
    response = client.post(path, headers=auth_headers, json={
        **address, "kind": "label", "paper_width": 40, "label_height": 30,
    })
    assert response.status_code == 200, response.text
    printer = response.json()["printer"]
    assert (printer["paper_width"], printer["label_height"]) == (40, 30)


def test_discover_reports_the_usb_scan_it_actually_ran(auth_headers, config):
    """End to end, with nothing stubbed between the scan and the response: the
    field has to describe THIS call's bus, not a report left by another one."""
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from src.devices import scan
    from src.server import create_app
    from tests._usb_fakes import _FakeEndpoint, _FakeInterface, _device

    label_printer = _device(0x1234, 0x5678, _FakeInterface(0x07, [_FakeEndpoint(0x03)]))
    with patch.object(scan.usb.core, "find", return_value=[label_printer]), \
         patch.object(scan, "_is_termux", return_value=False), \
         patch.object(scan, "discover_network", return_value=[]), \
         patch.object(scan, "discover_bluetooth", return_value=[]):
        with TestClient(create_app(config)) as client:
            body = client.post("/devices/discover", headers=auth_headers).json()

    assert body["printers"] == []
    assert body["usb_scan"]["seen"] == 1
    assert body["usb_scan"]["skipped"][0]["id"] == "1234:5678"
    assert body["usb_scan"]["skipped"][0]["reason"] == "no_bulk_in"


# ---------- PATCH /devices/{id}: change settings without registering again ----------

def _registered(client: TestClient, headers: dict, printer_id: str, **body) -> dict:
    client.post("/devices/discover", headers=headers)
    response = client.post(
        "/devices/register", headers=headers, json={"id": printer_id, **body},
    )
    assert response.status_code == 200, response.text
    return response.json()["printer"]


def test_a_settings_change_keeps_every_field_it_does_not_name(
    client_with_usb: TestClient, auth_headers: dict,
    fake_usb_printer: PrinterDescriptor, tmp_registry: Path,
) -> None:
    pid = fake_usb_printer.id
    _registered(client_with_usb, auth_headers, pid, kind="receipt", paper_width=80,
                drawer_pin=1, code_page="cp1251", render_mode="native", nickname="Bar")

    response = client_with_usb.patch(
        f"/devices/{pid}", headers=auth_headers, json={"kind": "kitchen", "paper_width": 58},
    )

    assert response.status_code == 200, response.text
    assert response.json()["changed"] == ["kind", "paper_width"]
    stored = json.loads(tmp_registry.read_text())["printers"][0]
    assert (stored["kind"], stored["paper_width"]) == ("kitchen", 58)
    assert (stored["drawer_pin"], stored["code_page"], stored["render_mode"], stored["nickname"]) \
        == (1, "cp1251", "native", "Bar")


@pytest.mark.parametrize("stored, change, accepted", [
    ({"kind": "receipt"}, {"paper_width": 80}, True),
    ({"kind": "receipt"}, {"paper_width": 72}, True),              # the paper loaded is the paper
    ({"kind": "receipt"}, {"paper_width": 19}, False),             # below the range
    ({"kind": "receipt"}, {"paper_width": 201}, False),            # above the range
    ({"kind": "label", "paper_width": 40, "label_height": 30}, {"kind": "receipt"}, True),
    ({"kind": "receipt"}, {"kind": "label"}, False),               # labels name their size
    ({"kind": "receipt"}, {"kind": "label", "paper_width": 40}, False),
    ({"kind": "receipt"}, {"kind": "label", "label_height": 30}, False),
    ({"kind": "label", "paper_width": 40, "label_height": 30}, {"kind": "label", "label_gap": 3}, True),
    ({"kind": "receipt"}, {"kind": "label", "paper_width": 40, "label_height": 30}, True),
    ({"kind": "label", "paper_width": 40, "label_height": 30}, {"label_height": 9}, False),
    ({"kind": "label", "paper_width": 40, "label_height": 30}, {"paper_width": 60}, True),
    ({"kind": "label", "paper_width": 40, "label_height": 30}, {"nickname": "Shelf"}, True),
    ({"kind": "receipt"}, {"drawer_pin": 2}, False),
    ({"kind": "receipt"}, {"drawer_pin": None}, True),
    ({"kind": "receipt"}, {"protocol": None}, False),             # null is not "auto"
    ({"kind": "receipt"}, {}, False),
    ({"kind": "receipt"}, {"kind": "fiscal_it"}, False),
])
def test_a_settings_change_takes_the_paper_the_role_prints_on(
    client_with_usb: TestClient, auth_headers: dict,
    fake_usb_printer: PrinterDescriptor, stored, change, accepted,
) -> None:
    pid = fake_usb_printer.id
    before = _registered(client_with_usb, auth_headers, pid, **stored)

    response = client_with_usb.patch(f"/devices/{pid}", headers=auth_headers, json=change)

    assert (response.status_code == 200) is accepted, response.text
    if not accepted:
        assert response.status_code == 422
        listed = client_with_usb.get("/devices", headers=auth_headers).json()["printers"][0]
        assert listed == before


@pytest.mark.parametrize("width, status", [(43, 200), (112, 200), (19, 422), (201, 422)])
def test_a_registration_stores_the_width_it_is_sent(
    client_with_usb: TestClient, auth_headers: dict, fake_usb_printer: PrinterDescriptor,
    width, status,
) -> None:
    """Whatever paper the printer has is what is stored; only a width outside
    the range is refused."""
    client_with_usb.post("/devices/discover", headers=auth_headers)
    response = client_with_usb.post("/devices/register", headers=auth_headers, json={
        "id": fake_usb_printer.id, "kind": "receipt", "paper_width": width,
    })

    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["printer"]["paper_width"] == width


def test_a_settings_change_never_rewrites_a_width_it_does_not_name(
    client_with_usb: TestClient, auth_headers: dict, fake_usb_printer: PrinterDescriptor,
) -> None:
    pid = fake_usb_printer.id
    _registered(client_with_usb, auth_headers, pid, kind="receipt", protocol="tspl", paper_width=100)

    to_escpos = client_with_usb.patch(f"/devices/{pid}", headers=auth_headers, json={"protocol": "escpos"})
    to_kitchen = client_with_usb.patch(f"/devices/{pid}", headers=auth_headers,
                                       json={"kind": "kitchen", "label_height": 50})

    assert to_escpos.status_code == 200, to_escpos.text
    assert to_kitchen.status_code == 200, to_kitchen.text
    assert "paper_width" not in to_escpos.json()["changed"] + to_kitchen.json()["changed"]
    assert to_kitchen.json()["printer"]["paper_width"] == 100


def test_a_printer_that_becomes_a_label_printer_names_its_label_size(
    client_with_usb: TestClient, auth_headers: dict, fake_usb_printer: PrinterDescriptor,
) -> None:
    pid = fake_usb_printer.id
    _registered(client_with_usb, auth_headers, pid, kind="receipt", paper_width=80)

    response = client_with_usb.patch(f"/devices/{pid}", headers=auth_headers,
                                     json={"kind": "label", "paper_width": 40})

    assert response.status_code == 422
    assert "label_height" in response.json()["detail"]["message"]


def test_a_settings_change_checks_the_stored_paper_against_the_new_role(tmp_path: Path) -> None:
    """A label height stored by an older version is fine on a receipt printer
    and refused once the printer becomes a label printer."""
    from src.devices.registry import PrinterRegistry
    from src.models.printer import PrinterSettingsChange

    registry = PrinterRegistry(tmp_path / "printers.json")
    desc = PrinterDescriptor(id="r1", transport=PrinterTransport.network, label="Network printer 10.0.0.9")
    registry._commit({"r1": PrinterRegistration(descriptor=desc, kind="receipt", paper_width=75, label_height=5)})

    _, changed = registry.change_settings("r1", PrinterSettingsChange(kind="kitchen"))
    with pytest.raises(ValueError, match="label_height"):
        registry.change_settings("r1", PrinterSettingsChange(kind="label"))

    assert set(changed) == {"kind"}
    assert registry.get_registration("r1").kind == "kitchen"


def test_a_settings_change_checks_the_merged_paper_against_the_new_role_not_the_old(tmp_path: Path) -> None:
    """A label printer with a label height stored out of range by an older
    version may still become a receipt printer: the receipt rule has no height."""
    from src.devices.registry import PrinterRegistry
    from src.models.printer import PrinterSettingsChange

    registry = PrinterRegistry(tmp_path / "printers.json")
    desc = PrinterDescriptor(id="l1", transport=PrinterTransport.network, label="Network printer 10.0.0.8")
    stored = PrinterRegistration(descriptor=desc, kind="label", paper_width=40, label_height=30)
    registry._commit({"l1": PrinterRegistration.model_construct(**{**dict(stored), "label_height": 5})})

    _, changed = registry.change_settings("l1", PrinterSettingsChange(kind="receipt"))

    assert set(changed) == {"kind"}
    assert registry.get_registration("l1").kind == "receipt"


def test_a_registration_takes_the_values_released_versions_sent(
    client_with_usb: TestClient, auth_headers: dict, fake_usb_printer: PrinterDescriptor,
) -> None:
    printer = _registered(client_with_usb, auth_headers, fake_usb_printer.id, kind="label",
                          paper_width=40, label_height=30, label_gap=25,
                          drawer_pin=2, render_mode="text")

    assert (printer["drawer_pin"], printer["render_mode"], printer["label_gap"]) == (2, "text", 25)


def test_the_language_is_kept_chosen_or_detected_again(
    client_with_usb: TestClient, auth_headers: dict, fake_usb_printer: PrinterDescriptor,
) -> None:
    pid = fake_usb_printer.id
    printer = _registered(client_with_usb, auth_headers, pid, kind="receipt")
    assert (printer["protocol"], printer["protocol_source"]) == ("escpos", "default")

    def patch(body):
        response = client_with_usb.patch(f"/devices/{pid}", headers=auth_headers, json=body)
        assert response.status_code == 200, response.text
        p = response.json()["printer"]
        return p["protocol"], p["protocol_source"]

    # A language guessed from the role follows the role, as a registration would.
    assert patch({"kind": "label", "paper_width": 40, "label_height": 30}) == ("tspl", "label-kind")
    # The operator's choice sticks across a role change ...
    assert patch({"protocol": "escpos"}) == ("escpos", "operator")
    assert patch({"kind": "label", "label_gap": 3}) == ("escpos", "operator")
    assert patch({"kind": "receipt", "paper_width": 58}) == ("escpos", "operator")
    assert patch({"kind": "label", "paper_width": 40, "label_height": 30}) == ("escpos", "operator")
    # ... until "auto" asks for detection again.
    assert patch({"protocol": "auto"}) == ("tspl", "label-kind")


def test_a_zebra_keeps_its_reported_head_when_its_language_is_named(
    tmp_path: Path,
) -> None:
    from src.devices.registry import PrinterRegistry
    from src.devices.zebra import ProbeAnswer
    from src.models.printer import PrinterSettingsChange, RegistrationRequest

    registry = PrinterRegistry(tmp_path / "printers.json")
    zebra_desc = PrinterDescriptor(
        id="z1", transport=PrinterTransport.network, label="Zebra ZD421",
    )
    registry._last_discovery = {"z1": zebra_desc}
    registry.register(
        RegistrationRequest(id="z1", kind="label", paper_width=58, label_height=40),
        probe=ProbeAnswer(language="zpl", model="ZD421", dots_per_mm=12),
    )

    reg, changed = registry.change_settings("z1", PrinterSettingsChange(protocol="zpl", label_gap=3))

    assert reg.head_dots_per_mm == 12
    assert set(changed) == {"protocol_source", "label_gap"}


def test_a_role_change_keeps_a_language_the_printer_reported(tmp_path: Path) -> None:
    from src.devices.registry import PrinterRegistry
    from src.devices.zebra import ProbeAnswer
    from src.models.printer import PrinterSettingsChange, RegistrationRequest

    registry = PrinterRegistry(tmp_path / "printers.json")
    registry._last_discovery = {"z1": PrinterDescriptor(
        id="z1", transport=PrinterTransport.network, label="Zebra ZD421",
    )}
    registry.register(
        RegistrationRequest(id="z1", kind="label", paper_width=58, label_height=40),
        probe=ProbeAnswer(language="zpl", model="ZD421", dots_per_mm=12),
    )

    reg, _ = registry.change_settings("z1", PrinterSettingsChange(kind="kitchen"))

    assert (reg.protocol, reg.protocol_source, reg.head_dots_per_mm) == ("zpl", "printer-reply", 12)


def test_a_settings_change_for_an_unknown_printer_or_without_the_key_is_refused(
    client_with_usb: TestClient, auth_headers: dict,
) -> None:
    unknown = client_with_usb.patch("/devices/deadbeef", headers=auth_headers, json={"nickname": "X"})
    keyless = client_with_usb.patch("/devices/deadbeef", json={"nickname": "X"})

    assert unknown.status_code == 404
    assert keyless.status_code == 401


@pytest.mark.parametrize("change, status", [
    ({"kind": "receipt"}, 409),
    ({"protocol": "tspl"}, 409),
    ({"paper_width": 58}, 409),
    ({"render_mode": "native"}, 409),
    ({"drawer_pin": 1}, 409),
    ({"label_height": 99999}, 409),                 # refused before its value is checked
    ({"kind": "bogus"}, 409),
    ({"nickname": "RT", "protocol": "auto"}, 409),
    ({"nickname": "RT"}, 200),
])
def test_a_fiscal_printer_takes_only_a_new_nickname(
    client: TestClient, auth_headers: dict, change, status,
) -> None:
    fiscal = client.post("/devices/register-manual", headers=auth_headers,
                         json={"host": "10.0.0.30", "port": 80}).json()["printer"]
    pid = fiscal["descriptor"]["id"]

    response = client.patch(f"/devices/{pid}", headers=auth_headers, json=change)

    assert response.status_code == status, response.text
    listed = client.get("/devices", headers=auth_headers).json()["printers"][0]
    assert listed["protocol"] == fiscal["protocol"]


def test_a_label_height_on_a_receipt_printer_is_bounded(
    client_with_usb: TestClient, auth_headers: dict, fake_usb_printer: PrinterDescriptor,
) -> None:
    pid = fake_usb_printer.id
    _registered(client_with_usb, auth_headers, pid, kind="receipt")

    response = client_with_usb.patch(f"/devices/{pid}", headers=auth_headers, json={"label_height": 99999})

    assert response.status_code == 422


def test_a_refused_body_is_logged_without_anything_the_caller_wrote(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        # Broken JSON is refused before the key is checked: no key sent here.
        client.patch("/devices/secretid?token=abc", content=b'{"nickname": "Owner Name"',
                     headers={"Content-Type": "application/json"})

    lines = [(r.levelno, r.getMessage()) for r in caplog.records if r.getMessage().startswith("request refused")]
    assert lines == [(logging.WARNING, "request refused PATCH /devices/{printer_id}: 1 invalid field(s)")]
    assert not any("Owner" in r.getMessage() or "secretid" in r.getMessage() for r in caplog.records)


def test_a_refused_body_names_the_full_path_of_a_route_added_after_its_router_was_included(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    late = APIRouter()
    client.app.include_router(late, prefix="/late")

    @late.patch("/{item_id}")
    async def change_item(item_id: str, body: dict) -> dict:
        return body

    with caplog.at_level(logging.WARNING):
        client.patch("/late/abc", content=b'{"nickname": "x"', headers={"Content-Type": "application/json"})

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("request refused")]
    assert lines == ["request refused PATCH /late/{item_id}: 1 invalid field(s)"]
