"""End-to-end: discover → register → list → unregister."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.constants import DEFAULT_API_KEY
from src.models.printer import (
    PrinterDescriptor,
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
