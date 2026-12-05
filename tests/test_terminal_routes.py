"""HTTP surface for /terminal/* — discover, register, charge, ping, etc.

These tests run the real FastAPI app in-process via TestClient. We
monkey-patch the LAN-scan hook and the SSI adapter so no real socket
is opened — the goal is to verify the route shapes, error mapping
(503 detail.code envelope), and registry wiring, not the protocol
itself (that's `test_ssi_adapter.py`).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.models.terminal import (
    AcquirerResult,
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalTransport,
    make_network_terminal_id,
)
from src.server import create_app
from src.services.terminals.base import MerchantInfo, TerminalUnavailable


@pytest.fixture
def fake_terminal() -> TerminalDescriptor:
    return TerminalDescriptor(
        id="abc123def456",
        transport=TerminalTransport.network,
        label="Mono POS @ 10.0.0.42",
        kind=TerminalKind.mono_pos,
        model="Verifone X990",
        serial="V1E0207420",
        network=TerminalNetworkAddress(host="10.0.0.42", port=3000),
    )


@pytest.fixture
def client_with_terminal(
    config: dict, fake_terminal: TerminalDescriptor,
) -> Iterator[TestClient]:
    """Stub LAN scan to return one terminal so /discover + /register work."""
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[fake_terminal],
         ):
        app = create_app(config)
        with TestClient(app) as c:
            yield c


def test_discover_returns_fake_terminal(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    response = client_with_terminal.post("/terminal/discover", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert len(body["terminals"]) == 1
    assert body["terminals"][0]["id"] == fake_terminal.id
    assert body["terminals"][0]["kind"] == "mono_pos"


def test_register_then_list_then_unregister(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    client_with_terminal.post("/terminal/discover", headers=auth_headers)
    reg = client_with_terminal.post(
        "/terminal/register",
        headers=auth_headers,
        json={
            "id": fake_terminal.id,
            "kind": "mono_pos",
            "nickname": "Бар",
            "default_merchant_id": "000000060007176",
        },
    )
    assert reg.status_code == 200
    assert reg.json()["terminal"]["nickname"] == "Бар"

    listed = client_with_terminal.get("/terminal", headers=auth_headers).json()
    assert len(listed["terminals"]) == 1

    deleted = client_with_terminal.delete(
        f"/terminal/{fake_terminal.id}", headers=auth_headers,
    )
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "unregistered"


def test_register_unknown_id_returns_404(
    client_with_terminal: TestClient, auth_headers: dict,
) -> None:
    response = client_with_terminal.post(
        "/terminal/register",
        headers=auth_headers,
        json={"id": "never-discovered", "kind": "mono_pos"},
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "unknown_terminal"


def test_register_manual_skips_discovery(
    client_with_terminal: TestClient, auth_headers: dict,
) -> None:
    """Operator can register a terminal by direct IP/port without first
    running discover. Use case: CGNAT / mobile hotspot where the scan's
    local subnet detection misses the terminal's actual subnet."""
    response = client_with_terminal.post(
        "/terminal/register-manual",
        headers=auth_headers,
        json={
            "host": "10.245.122.201",
            "port": 3000,
            "kind": "mono_pos",
            "nickname": "Бар",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()["terminal"]
    assert body["descriptor"]["network"]["host"] == "10.245.122.201"
    assert body["descriptor"]["network"]["port"] == 3000
    assert body["kind"] == "mono_pos"
    assert body["nickname"] == "Бар"

    # And it shows up in the registry list — same as scan-then-register.
    listing = client_with_terminal.get("/terminal", headers=auth_headers).json()
    assert any(
        t["descriptor"]["network"]["host"] == "10.245.122.201"
        for t in listing["terminals"]
    )


def test_register_of_a_discovered_printec_terminal_needs_no_kind(
    config: dict, auth_headers: dict,
) -> None:
    """The POS sends the id and a nickname and nothing else — it has no
    protocol picker. The registration must still be driven by the Printec
    adapter, otherwise "Перевірити" and every charge report the terminal
    as not answering while it is on the network and talking PosAPI."""
    printec = TerminalDescriptor(
        id="b97ebecfae73",
        transport=TerminalTransport.network,
        label="Printec PosAPI @ 127.0.0.1",
        kind=TerminalKind.printec_pos,
        network=TerminalNetworkAddress(host="127.0.0.1", port=5001),
    )
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[printec],
         ):
        with TestClient(create_app(config)) as client:
            client.post("/terminal/discover", headers=auth_headers)
            response = client.post(
                "/terminal/register",
                headers=auth_headers,
                json={"id": printec.id, "nickname": "Бар"},
            )

    assert response.status_code == 200, response.text
    assert response.json()["terminal"]["kind"] == "printec_pos"


def _printec_at(host: str, port: int) -> TerminalDescriptor:
    """What the scan files for a Printec terminal: the probe spoke PosAPI to
    it, so the descriptor carries the kind. No serial is read over that
    protocol, so the id is the address alone — the same id registration by
    address produces for that address."""
    return TerminalDescriptor(
        id=make_network_terminal_id(host, port, None),
        transport=TerminalTransport.network,
        label=f"Printec PosAPI @ {host}",
        kind=TerminalKind.printec_pos,
        network=TerminalNetworkAddress(host=host, port=port),
    )


def test_register_manual_of_an_identified_terminal_needs_no_kind(
    config: dict, auth_headers: dict,
) -> None:
    """Registering by address with no protocol named must not file an
    identified Printec terminal as SSI, and must not leave the till's next
    `id` + `nickname` Add as SSI either — both read the descriptor kept for
    that address, which the typed one is merged onto."""
    host, port = "10.245.122.201", 5001
    printec = _printec_at(host, port)
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[printec],
         ):
        with TestClient(create_app(config)) as client:
            client.post("/terminal/discover", headers=auth_headers)
            manual = client.post(
                "/terminal/register-manual",
                headers=auth_headers,
                json={"host": host, "port": port, "nickname": "Бар"},
            )
            from_the_till = client.post(
                "/terminal/register",
                headers=auth_headers,
                json={"id": printec.id, "nickname": "Бар"},
            )

    assert manual.status_code == 200, manual.text
    assert manual.json()["terminal"]["kind"] == "printec_pos"
    assert from_the_till.status_code == 200, from_the_till.text
    assert from_the_till.json()["terminal"]["kind"] == "printec_pos"


def test_register_manual_keeps_a_kind_named_against_the_scan(
    config: dict, auth_headers: dict,
) -> None:
    """A bank whose terminals are normally Printec can have an SSI-firmware
    unit. A protocol named in the form is used as named, over the scan's."""
    host, port = "10.245.122.201", 5001
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[_printec_at(host, port)],
         ):
        with TestClient(create_app(config)) as client:
            client.post("/terminal/discover", headers=auth_headers)
            response = client.post(
                "/terminal/register-manual",
                headers=auth_headers,
                json={
                    "host": host, "port": port,
                    "kind": "generic_ssi", "nickname": "Бар",
                },
            )

    assert response.status_code == 200, response.text
    assert response.json()["terminal"]["kind"] == "generic_ssi"


@pytest.mark.parametrize("url, body, listing, key", [
    ("/terminal/register-manual", {"host": "93.184.216.34", "port": 3000, "kind": "mono_pos"},
     "/terminal", "terminals"),
    ("/devices/register-manual", {"host": "100.128.3.7", "port": 9100, "kind": "receipt"},
     "/devices", "printers"),
])
def test_a_device_off_the_local_network_is_not_registered(
    client: TestClient, auth_headers: dict, url: str, body: dict, listing: str, key: str,
) -> None:
    response = client.post(url, headers=auth_headers, json=body)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "device_address_not_local"
    assert detail["message"]
    assert client.get(listing, headers=auth_headers).json()[key] == []


@pytest.mark.parametrize("url, body", [
    ("/terminal/register-manual", {"host": "pos.lan", "port": 3000, "kind": "mono_pos"}),
    ("/devices/register-manual", {"host": "pos.lan", "port": 9100, "kind": "receipt"}),
])
def test_a_device_named_by_host_name_is_stored_at_the_resolved_address(
    client: TestClient, auth_headers: dict, url: str, body: dict,
) -> None:
    def resolve(host, port, type=0):  # noqa: A002 — getaddrinfo's own name
        return [(2, 1, 6, "", ("192.168.7.40", port))]

    with patch("src.services.device_address.socket.getaddrinfo", resolve):
        response = client.post(url, headers=auth_headers, json=body)

    assert response.status_code == 200, response.text
    stored = next(iter(response.json().values()))
    assert stored["descriptor"]["network"]["host"] == "192.168.7.40"


@pytest.mark.parametrize("url, body", [
    ("/terminal/register-manual", {"host": "100.64.3.7", "port": 3000, "kind": "mono_pos"}),
    ("/devices/register-manual", {"host": "100.64.3.8", "port": 9100, "kind": "receipt"}),
])
def test_a_device_typed_at_a_shared_space_address_is_registered(
    client: TestClient, auth_headers: dict, url: str, body: dict,
) -> None:
    """An address in 100.64.0.0/10 is accepted when the operator types it;
    only sweeps and automatic moves stay out of that range."""
    response = client.post(url, headers=auth_headers, json=body)

    assert response.status_code == 200, response.text
    stored = next(iter(response.json().values()))
    assert stored["descriptor"]["network"]["host"] == body["host"]


@pytest.mark.parametrize("url, body, listing, key", [
    ("/terminal/register-manual", {"host": "127.0.0.1", "port": 3000, "kind": "mono_pos"},
     "/terminal", "terminals"),
    ("/devices/register-manual", {"host": "127.0.0.1", "port": 9100, "kind": "receipt"},
     "/devices", "printers"),
])
def test_a_loopback_device_is_refused_without_the_emulator_opt_in(
    client: TestClient, auth_headers: dict, monkeypatch: pytest.MonkeyPatch,
    url: str, body: dict, listing: str, key: str,
) -> None:
    from src.services.device_address import LOOPBACK_OPT_IN_ENV
    monkeypatch.delenv(LOOPBACK_OPT_IN_ENV, raising=False)

    response = client.post(url, headers=auth_headers, json=body)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "device_address_not_local"
    assert client.get(listing, headers=auth_headers).json()[key] == []


def test_register_manual_rejects_bad_port(
    client_with_terminal: TestClient, auth_headers: dict,
) -> None:
    response = client_with_terminal.post(
        "/terminal/register-manual",
        headers=auth_headers,
        json={"host": "1.2.3.4", "port": 0, "kind": "mono_pos"},
    )
    assert response.status_code == 422  # pydantic ge=1 validation


def test_charge_without_registered_terminal_returns_no_terminal(
    client_with_terminal: TestClient, auth_headers: dict,
) -> None:
    """Frontend hitting /terminal/charge before the operator has
    registered anything must get the structured `no_terminal` 503 so
    the UI can show 'no POS terminal configured'."""
    response = client_with_terminal.post(
        "/terminal/charge",
        headers=auth_headers,
        json={"amount_kopecks": 100},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "no_terminal"


def _register_default(client: TestClient, headers: dict, terminal_id: str) -> None:
    client.post("/terminal/discover", headers=headers)
    client.post(
        "/terminal/register",
        headers=headers,
        json={
            "id": terminal_id,
            "kind": "mono_pos",
            "default_merchant_id": "000000060007176",
        },
    )


def test_ping_endpoint_calls_adapter_ping(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.ping",
        new=AsyncMock(return_value=True),
    ):
        response = client_with_terminal.post(
            f"/terminal/{fake_terminal.id}/ping", headers=auth_headers,
        )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "terminal_id": fake_terminal.id}


def test_merchants_endpoint_returns_list(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    fake_merchants = [
        MerchantInfo("M1", "T1", "ФОП Тестовий"),
        MerchantInfo("M2", "T1", "ТОВ Smile Bar"),
    ]
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.list_merchants",
        new=AsyncMock(return_value=fake_merchants),
    ):
        response = client_with_terminal.get(
            f"/terminal/{fake_terminal.id}/merchants", headers=auth_headers,
        )
    assert response.status_code == 200
    body = response.json()
    assert [m["merchant_id"] for m in body["merchants"]] == ["M1", "M2"]
    # Bank-side merchantName carries through; nickname starts blank.
    assert body["merchants"][0]["merchant_name"] == "ФОП Тестовий"
    assert body["merchants"][0]["nickname"] is None


def test_merchants_endpoint_preserves_nicknames_across_refresh(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Operator names "ФОП Тестовий" as "Бар"; next GET /merchants
    (refreshing from SSI) must keep that nickname. New bank-side
    merchant appears with no nickname; removed merchant disappears."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    # First poll — pure bank-side list.
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.list_merchants",
        new=AsyncMock(return_value=[
            MerchantInfo("M1", "T1", "ФОП Тестовий"),
            MerchantInfo("M2", "T1", "ТОВ Smile Bar"),
        ]),
    ):
        client_with_terminal.get(
            f"/terminal/{fake_terminal.id}/merchants", headers=auth_headers,
        )

    # Operator sets nicknames.
    put_response = client_with_terminal.put(
        f"/terminal/{fake_terminal.id}/merchants",
        headers=auth_headers,
        json={"merchants": [
            {"merchant_id": "M1", "terminal_id": "T1", "nickname": "Бар", "merchant_name": "ФОП Тестовий"},
            {"merchant_id": "M2", "terminal_id": "T1", "nickname": "Тераса", "merchant_name": "ТОВ Smile Bar"},
        ]},
    )
    assert put_response.status_code == 200

    # Re-poll: SSI now reports M1 + a NEW M3 (M2 removed bank-side).
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.list_merchants",
        new=AsyncMock(return_value=[
            MerchantInfo("M1", "T1", "ФОП Тестовий"),
            MerchantInfo("M3", "T1", "ФОП Нове"),
        ]),
    ):
        refreshed = client_with_terminal.get(
            f"/terminal/{fake_terminal.id}/merchants", headers=auth_headers,
        ).json()

    by_id = {m["merchant_id"]: m for m in refreshed["merchants"]}
    assert set(by_id) == {"M1", "M3"}
    assert by_id["M1"]["nickname"] == "Бар"      # survived
    assert by_id["M3"]["nickname"] is None       # new — no nickname yet


def test_merchants_put_unknown_terminal_returns_404(
    client_with_terminal: TestClient, auth_headers: dict,
) -> None:
    response = client_with_terminal.put(
        "/terminal/never-registered/merchants",
        headers=auth_headers,
        json={"merchants": []},
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "unknown_terminal"


def test_register_with_initial_merchants_persists_nicknames(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Frontend can push the merchant list with nicknames in the
    initial /register call — same shape as the bulk PUT. Useful for
    single-merchant terminals where the UI never shows an editor and
    just defaults the nickname to the bank name."""
    client_with_terminal.post("/terminal/discover", headers=auth_headers)
    response = client_with_terminal.post(
        "/terminal/register",
        headers=auth_headers,
        json={
            "id": fake_terminal.id,
            "kind": "mono_pos",
            "default_merchant_id": "M1",
            "merchants": [
                {"merchant_id": "M1", "terminal_id": "T1", "nickname": "Бар"},
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["terminal"]["merchants"][0]["nickname"] == "Бар"


def test_charge_endpoint_returns_acquirer_result(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    fake_result = AcquirerResult(
        status="ok",
        rrn="9999999999",
        auth_code="123456",
        cardmask="4725XXXXXXXX1627",
        paysys="VISA",
        raw_transaction_result="APPROVED_ONLINE",
    )
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(return_value=fake_result),
    ):
        response = client_with_terminal.post(
            "/terminal/charge",
            headers=auth_headers,
            json={"amount_kopecks": 24500, "transaction_uid": "u-1"},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["terminal_id"] == fake_terminal.id  # fell back to first()
    assert body["result"]["status"] == "ok"
    assert body["result"]["rrn"] == "9999999999"


@pytest.mark.parametrize("failure, request_sent", [
    (TerminalUnavailable("offline", code="unreachable"), True),
    (TerminalUnavailable("offline", code="unreachable", nothing_sent=True), False),
    (TerminalUnavailable("offline", code="missing_merchant"), False),
], ids=["may-have-reached-the-card", "transport-never-connected", "refused-before-building"])
def test_charge_endpoint_surfaces_terminal_unavailable_as_503(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
    failure, request_sent,
) -> None:
    """Adapter raised TerminalUnavailable(code=...) → route returns 503
    with that code in detail.code so the frontend's existing 503
    handler picks it up (same shape as printer routes), and whether the
    request may have reached the card, so the till knows to send the
    cashier to the terminal first."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(side_effect=failure),
    ):
        response = client_with_terminal.post(
            "/terminal/charge",
            headers=auth_headers,
            json={"amount_kopecks": 100},
        )
    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": failure.code,
        "message": "offline",
        "request_sent": request_sent,
    }


def test_cancel_endpoint_always_returns_200(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Cancel is best-effort by contract — the route returns 200 even
    if the underlying Interrupt errored, so the UI can always close
    its 'cancelling' modal."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.cancel",
        new=AsyncMock(return_value=None),
    ):
        response = client_with_terminal.post(
            f"/terminal/{fake_terminal.id}/cancel", headers=auth_headers,
        )
    assert response.status_code == 200
    assert response.json()["status"] == "cancel_requested"


def test_last_result_endpoint_with_uid(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    fake_result = AcquirerResult(status="ok", transaction_uid="u-42")
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.get_last_result",
        new=AsyncMock(return_value=fake_result),
    ) as called:
        response = client_with_terminal.get(
            f"/terminal/{fake_terminal.id}/last-result?transaction_uid=u-42",
            headers=auth_headers,
        )
    assert response.status_code == 200
    assert response.json()["result"]["transaction_uid"] == "u-42"
    called.assert_called_once_with(transaction_uid="u-42")


def test_endpoints_require_api_key(client_with_terminal: TestClient) -> None:
    """No X-Api-Key → 401. Same posture as the printer routes."""
    response = client_with_terminal.post("/terminal/discover")
    assert response.status_code == 401


# ---------------------------------------------------------------------
# PET-882 — /terminal/refund
# ---------------------------------------------------------------------


def test_refund_endpoint_returns_acquirer_result(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Каса створює проводку повернення й фіскальний чек ЛИШЕ за цим
    `status == "ok"`, тож він мусить доходити до неї цілим."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    fake_result = AcquirerResult(
        status="ok",
        rrn="8888888888",
        auth_code="654321",
        raw_transaction_result="APPROVED",
    )
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.refund",
        new=AsyncMock(return_value=fake_result),
    ):
        response = client_with_terminal.post(
            "/terminal/refund",
            headers=auth_headers,
            json={
                "amount_kopecks": 24500,
                "rrn": "9999999999",
                "transaction_uid": "refund-intent-1",
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["status"] == "ok"
    # Номери САМОГО повернення, а не оплати: саме вони йдуть у чек.
    assert body["result"]["rrn"] == "8888888888"


def test_refund_endpoint_passes_the_idempotency_key_through(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Ключ їде від каси до термінала не зміненим — інакше повтор створив
    би друге повернення."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    spy = AsyncMock(return_value=AcquirerResult(status="ok"))
    with patch("src.services.terminals.ssi.SSITerminalAdapter.refund", new=spy):
        client_with_terminal.post(
            "/terminal/refund",
            headers=auth_headers,
            json={
                "amount_kopecks": 100,
                "rrn": "1",
                "transaction_uid": "refund-intent-7",
                "extras": {"operation": "Refund"},
            },
        )
    sent = spy.await_args.args[0]
    assert sent.transaction_uid == "refund-intent-7"
    assert sent.extras["operation"] == "Refund"


def test_refund_endpoint_surfaces_a_declined_refund_as_an_answer(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Відмова банку — це відповідь, а не збій: касир мусить побачити
    «відхилено» й піти проводити руками, і саме за цим каса НЕ створить
    фіскального чека."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.refund",
        new=AsyncMock(return_value=AcquirerResult(status="declined")),
    ):
        response = client_with_terminal.post(
            "/terminal/refund",
            headers=auth_headers,
            json={"amount_kopecks": 100, "rrn": "1"},
        )
    assert response.status_code == 200
    assert response.json()["result"]["status"] == "declined"


def test_refund_endpoint_surfaces_terminal_unavailable_as_503(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.refund",
        new=AsyncMock(
            side_effect=TerminalUnavailable("nope", code="refund_unsupported"),
        ),
    ):
        response = client_with_terminal.post(
            "/terminal/refund",
            headers=auth_headers,
            json={"amount_kopecks": 100, "rrn": "1"},
        )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "refund_unsupported"
    assert response.json()["detail"]["request_sent"] is False


def test_refund_without_registered_terminal_returns_no_terminal(
    client_with_terminal: TestClient, auth_headers: dict,
) -> None:
    response = client_with_terminal.post(
        "/terminal/refund",
        headers=auth_headers,
        json={"amount_kopecks": 100, "rrn": "1"},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "no_terminal"


# ---------------------------------------------------------------------------
# PET-1087 — the work journal of the terminal
# ---------------------------------------------------------------------------


def _journal_rows(client: TestClient) -> list[dict]:
    return client.app.state.work_journal.entries()


def test_a_sale_leaves_a_journal_row_with_its_sum(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(return_value=AcquirerResult(status="ok", rrn="1")),
    ):
        client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 24500},
        )

    rows = _journal_rows(client_with_terminal)
    assert len(rows) == 1
    assert rows[0]["deviceKind"] == "terminal"
    assert rows[0]["deviceId"] == fake_terminal.id
    assert rows[0]["action"] == "sale"
    assert rows[0]["status"] == "ok"
    assert rows[0]["amount"] == 24500


def test_a_refund_is_its_own_operation_in_the_journal(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.refund",
        new=AsyncMock(return_value=AcquirerResult(status="ok", rrn="1")),
    ):
        client_with_terminal.post(
            "/terminal/refund",
            headers=auth_headers,
            json={"amount_kopecks": 500, "idempotency_key": "k-1"},
        )

    rows = _journal_rows(client_with_terminal)
    assert [(r["action"], r["amount"]) for r in rows] == [("refund", 500)]


def test_an_operator_who_stopped_the_payment_is_not_a_failure(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(return_value=AcquirerResult(status="cancelled")),
    ):
        client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 100},
        )
    assert _journal_rows(client_with_terminal)[0]["status"] == "cancelled"


def test_a_request_that_ended_without_an_answer_is_still_a_row(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Found by review: an HTTPException raised inside an adapter is re-raised
    untouched, and a cancelled request is a BaseException — both left a card
    operation that may well have gone through with no row at all."""
    from fastapi import HTTPException

    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(side_effect=HTTPException(status_code=409, detail="busy")),
    ):
        response = client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 7700},
        )
    assert response.status_code == 409

    rows = _journal_rows(client_with_terminal)
    assert len(rows) == 1
    assert rows[0]["amount"] == 7700
    # `unknown`, not `failed`: the money may well have moved, and «failed»
    # would be a guess that is wrong half the time (second review round).
    assert rows[0]["status"] == "unknown"
    assert "without an answer" in (rows[0]["detail"] or "")


def test_one_answered_operation_leaves_exactly_one_row(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """The `finally` must not add a second row to an operation that answered."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(return_value=AcquirerResult(status="ok")),
    ):
        client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 100},
        )
    assert len(_journal_rows(client_with_terminal)) == 1


def test_a_terminal_that_did_not_answer_is_in_the_journal_too(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(side_effect=TerminalUnavailable("термінал не відповідає")),
    ):
        response = client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 100},
        )
    assert response.status_code == 503

    rows = _journal_rows(client_with_terminal)
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert rows[0]["amount"] == 100
    assert "не відповідає" in (rows[0]["detail"] or "")


def test_a_timeout_the_adapter_called_declined_is_not_blamed_on_the_card(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    """Second review round: our adapters fold a timeout and an unexpected
    answer into `declined` («everything else → declined», says ssi). Telling a
    shop the card refused when the terminal timed out is the same confusion
    upside down — so the journal asks whether the terminal spoke at all."""
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    silent = AcquirerResult(status="declined", error_message="timeout waiting for the terminal")
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(return_value=silent),
    ):
        client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 100},
        )
    assert _journal_rows(client_with_terminal)[0]["status"] == "failed"


def test_a_card_refusal_the_terminal_spelled_out_stays_declined(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    refused = AcquirerResult(
        status="declined",
        error_code="E05",
        error_message="Відмова",
        raw_transaction_result="DECLINED",
        response_code="05",
    )
    with patch(
        "src.services.terminals.ssi.SSITerminalAdapter.charge",
        new=AsyncMock(return_value=refused),
    ):
        client_with_terminal.post(
            "/terminal/charge", headers=auth_headers, json={"amount_kopecks": 100},
        )
    row = _journal_rows(client_with_terminal)[0]
    # «The operator tried three times and the card refused» is exactly what
    # somebody comes to the journal for — and it must not read as a fault of
    # the terminal, or the shop goes looking for one.
    assert row["status"] == "declined"
    # The bank's own code stays beside the words: it is what the bank asks for.
    assert row["detail"] == "Відмова · E05"


# ---------------------------------------------------------------------------
# One card operation per terminal at a time (PET-1304)
#
# A second click on Pay used to be stopped by the terminal: it refuses a second
# ECR connection, and that refusal came back in about 3 s. With the bounded
# connect retry a refused connect is tried for up to 14 s while a charge takes
# 9-15 s, so the second Purchase can reach the terminal as the first finishes.
# These run the two requests concurrently against the real ASGI app, because
# that is the only way the race is the thing under test.
# ---------------------------------------------------------------------------


async def _two_charges_the_second_while_the_first_runs(
    app, headers: dict, charge, first_is_in: "asyncio.Event",
) -> tuple:
    """Send the second /terminal/charge only once the first one is INSIDE the
    adapter. Waiting for that instead of hoping the tasks interleave is the
    difference between a case that pins the overlap and one that would pass
    with the guard removed whenever the first request happened to finish."""
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:9999",
    ) as ac:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            running = asyncio.create_task(ac.post(
                "/terminal/charge", headers=headers,
                json={"amount_kopecks": 24500},
            ))
            await asyncio.wait_for(first_is_in.wait(), timeout=5)
            second = await ac.post(
                "/terminal/charge", headers=headers,
                json={"amount_kopecks": 24500},
            )
            return await running, second


@pytest.mark.asyncio
async def test_a_second_charge_on_the_same_terminal_is_refused_while_the_first_runs(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """One terminal, two clicks: the terminal is asked ONCE and the second
    caller is refused straight away. Refused, not queued — a queued second
    charge is the same double charge a few seconds later."""
    calls: list[int] = []
    first_is_in = asyncio.Event()

    async def slow_charge(self, request):
        calls.append(request.amount_kopecks)
        first_is_in.set()
        # Stands in for the 9-15 s a charge takes on these terminals; the
        # second request is already in by the time this returns.
        await asyncio.sleep(0.05)
        return AcquirerResult(status="ok", rrn="9999999999")

    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[fake_terminal],
         ):
        app = create_app(config)
        with TestClient(app) as c:
            _register_default(c, auth_headers, fake_terminal.id)
        first, second = await _two_charges_the_second_while_the_first_runs(
            app, auth_headers, slow_charge, first_is_in,
        )

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "terminal_busy"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_terminal_takes_the_next_charge_once_the_first_one_is_done(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The claim is held for one operation, not for the life of the process:
    a guard that never let go would be worse than the double charge."""
    calls: list[int] = []

    async def quick_charge(self, request):
        calls.append(request.amount_kopecks)
        return AcquirerResult(status="ok", rrn="9999999999")

    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[fake_terminal],
         ):
        app = create_app(config)
        with TestClient(app) as c:
            _register_default(c, auth_headers, fake_terminal.id)
            with patch(
                "src.services.terminals.ssi.SSITerminalAdapter.charge",
                new=quick_charge,
            ):
                for _ in range(3):
                    assert c.post(
                        "/terminal/charge", headers=auth_headers,
                        json={"amount_kopecks": 24500},
                    ).status_code == 200
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_a_refund_waits_for_the_charge_on_the_same_terminal(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The slot belongs to the TERMINAL, not to the endpoint: it cannot run a
    refund and a charge at the same time either."""
    calls: list[str] = []
    charge_is_in = asyncio.Event()

    async def slow_charge(self, request):
        calls.append("charge")
        charge_is_in.set()
        await asyncio.sleep(0.05)
        return AcquirerResult(status="ok", rrn="9999999999")

    async def refund(self, request):
        calls.append("refund")
        return AcquirerResult(status="ok", rrn="9999999999")

    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[fake_terminal],
         ):
        app = create_app(config)
        with TestClient(app) as c:
            _register_default(c, auth_headers, fake_terminal.id)
        import httpx

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9999",
        ) as ac:
            with patch(
                "src.services.terminals.ssi.SSITerminalAdapter.charge",
                new=slow_charge,
            ), patch(
                "src.services.terminals.ssi.SSITerminalAdapter.refund",
                new=refund,
            ):
                running = asyncio.create_task(ac.post(
                    "/terminal/charge", headers=auth_headers,
                    json={"amount_kopecks": 24500},
                ))
                await asyncio.wait_for(charge_is_in.wait(), timeout=5)
                returned = await ac.post(
                    "/terminal/refund", headers=auth_headers,
                    json={"amount_kopecks": 24500, "rrn": "9999999999"},
                )
                paid = await running

    assert paid.status_code == 200
    assert returned.status_code == 409
    assert returned.json()["detail"]["code"] == "terminal_busy"
    assert calls == ["charge"]


# ---------------------------------------------------------------------------
# PET-1304 — the key of one card operation
#
# The slot above stops two operations overlapping inside this process. These
# stop the same operation being carried out twice, which is what is left when
# the first attempt is no longer running: the manager restarted, the request
# was retried, a second tab was opened.
# ---------------------------------------------------------------------------


def _charging_client(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> TestClient:
    """An app with one registered terminal, ready to be charged."""
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch(
             "src.devices.scan.discover_network_terminals",
             return_value=[fake_terminal],
         ):
        client = TestClient(create_app(config))
        client.__enter__()
        _register_default(client, auth_headers, fake_terminal.id)
        return client


def test_a_repeat_of_a_finished_key_is_refused_and_brings_its_answer_back(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The cashier's second press after a lost answer: the terminal is asked
    once, and the repeat is told the operation is already done with the result
    it had."""
    calls: list[int] = []

    async def charge(self, request):
        calls.append(request.amount_kopecks)
        return AcquirerResult(status="ok", rrn="9999999999")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": "pet-card:one"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 200
    assert second.status_code == 409
    detail = second.json()["detail"]
    assert detail["code"] == "charge_already_done"
    assert detail["result"]["rrn"] == "9999999999"
    assert len(calls) == 1


def test_a_charge_that_sends_no_key_is_not_held_back_by_one(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The BarHandler till and any Petshandler build older than this one send
    no key. They must charge exactly as they did — twice over the same amount
    is two legitimate sales when nothing names them as one."""
    calls: list[int] = []

    async def charge(self, request):
        calls.append(request.amount_kopecks)
        return AcquirerResult(status="ok", rrn="9999999999")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            body = {"amount_kopecks": 24500}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(calls) == 2


def test_a_failure_that_may_have_charged_refuses_the_repeat_of_its_key(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """A timeout does not say whether the money moved, so the key stays — and
    the repeat is told the operation was never finished rather than being sent
    to the terminal again."""
    calls: list[int] = []

    async def timing_out(self, request):
        calls.append(request.amount_kopecks)
        raise TerminalUnavailable("timeout talking to the terminal", code="timeout")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=timing_out,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": "pet-card:two"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 503
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "charge_unresolved"
    assert len(calls) == 1


def test_a_refusal_before_the_card_was_touched_leaves_the_key_usable(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """No merchant chosen is refused while the parameters are being assembled,
    so nothing was put to the card. Holding the key would mean the cashier
    could not put the same payment through at all once it is picked."""
    answers: list[str] = []

    async def refuse_then_charge(self, request):
        if len(answers) == 0:
            answers.append("refused")
            raise TerminalUnavailable(
                "no merchant to charge through", code="missing_merchant",
            )
        answers.append("charged")
        return AcquirerResult(status="ok", rrn="9999999999")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge",
            new=refuse_then_charge,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": "pet-card:three"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 503
    assert second.status_code == 200
    assert answers == ["refused", "charged"]


def test_the_answer_of_a_dated_charge_is_kept_and_given_to_the_repeat(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The terminal reports a transaction date on a real sale, so the answer
    carries a datetime. It used to make the claim file unwritable from that
    moment on — the claim stayed in flight on disk, the claims of every later
    operation never reached it at all, and the repeat answered 500 while the
    refusal was being built. The repeat must be refused and carry the answer.
    """
    async def charge(self, request):
        return AcquirerResult(
            status="ok",
            rrn="9999999999",
            payment_date=datetime(2026, 11, 8, 10, 30, 0),
        )

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": "pet-card:dated"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
            later = client.post(
                "/terminal/charge",
                headers=auth_headers,
                json={"amount_kopecks": 100, "transaction_uid": "pet-card:later"},
            )
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "charge_already_done"
    assert second.json()["detail"]["result"]["rrn"] == "9999999999"
    # And the operation that came after it is on disk, not only in memory.
    assert later.status_code == 200
    on_disk = json.loads(
        (Path(config["server"]["charge_claims_path"])).read_text(encoding="utf-8"),
    )["claims"]
    assert "pet-card:later" in on_disk


def test_an_answer_that_does_not_say_what_happened_keeps_the_key(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The adapters turn every outcome they do not recognise into `declined` —
    here the first step read back after the second was already sent. Settled
    as done, the till would drop its key and the cashier could run another
    card for money that may already have moved."""
    calls: list[int] = []

    async def charge(self, request):
        calls.append(request.amount_kopecks)
        return AcquirerResult(
            status="declined", raw_transaction_result="FIRST_STEP_COMPLETED",
        )

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": "pet-card:nosay"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 200
    assert first.json()["claim_state"] == "unresolved"
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "charge_unresolved"
    assert len(calls) == 1


def test_a_card_the_bank_named_as_refused_finishes_its_key(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The opposite side of the rule above, and the commonest card failure of
    all: the bank answered with a code, nothing was taken, and the cashier may
    try another card at once — the key must not hold them back."""
    async def charge(self, request):
        return AcquirerResult(
            status="declined",
            response_code="05",
            raw_transaction_result="DECLINED_ONLINE",
        )

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            answer = client.post(
                "/terminal/charge",
                headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:refused"},
            )
    finally:
        client.__exit__(None, None, None)

    assert answer.status_code == 200
    assert answer.json()["claim_state"] == "done"


def test_the_claim_is_on_disk_before_the_terminal_is_asked_anything(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The whole guard rests on this order. Written after the adapter, a
    manager that stops mid-Purchase leaves no record of the attempt, and the
    repeat charges the card a second time — so the adapter itself reads the
    file and says what it found."""
    seen: list[dict] = []
    path = Path(config["server"]["charge_claims_path"])

    async def charge(self, request):
        seen.append(
            json.loads(path.read_text(encoding="utf-8"))["claims"]
            if path.exists() else {},
        )
        return AcquirerResult(status="ok", rrn="9999999999")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            client.post(
                "/terminal/charge",
                headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:order"},
            )
    finally:
        client.__exit__(None, None, None)

    assert seen, "the adapter was never called"
    assert seen[0].get("pet-card:order", {}).get("state") == "in_flight"


def test_a_repeat_of_a_refund_key_is_refused_without_paying_twice(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """Money leaves the shop on this route as surely as it arrives on the
    charge, and the refund window has sent a key of its own since PET-902."""
    calls: list[int] = []

    async def refund(self, request):
        calls.append(request.amount_kopecks)
        return AcquirerResult(status="ok", rrn="8888888888")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.refund", new=refund,
        ):
            body = {
                "amount_kopecks": 24500,
                "rrn": "9999999999",
                "transaction_uid": "pet-refund:one",
            }
            first = client.post("/terminal/refund", headers=auth_headers, json=body)
            second = client.post("/terminal/refund", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "charge_already_done"
    assert len(calls) == 1


def test_a_cable_pulled_before_the_purchase_leaves_the_key_usable(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The transport never connected, so not a byte of the Purchase was
    written and the money provably did not move. The cashier plugs the cable
    back in and presses Start again: the same key must reach the terminal
    instead of being refused as a repeat.

    `unreachable` is NOT on the code allow-list and must not be — a socket
    that dies mid-Purchase raises it too. What frees the key here is the fact
    the adapter puts on the exception.
    """
    answers: list[str] = []

    async def cable_then_charge(self, request):
        if len(answers) == 0:
            answers.append("refused")
            raise TerminalUnavailable(
                "cannot connect to 10.0.0.42:3000: refused",
                code="unreachable",
                nothing_sent=True,
            )
        answers.append("charged")
        return AcquirerResult(status="ok", rrn="9999999999")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge",
            new=cable_then_charge,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": "pet-card:cable"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 503
    assert first.json()["detail"]["code"] == "unreachable"
    assert second.status_code == 200
    assert answers == ["refused", "charged"]


def test_a_refund_whose_request_never_left_leaves_its_key_usable(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """The same fact, on the refund route: money leaves the shop there as
    surely as it arrives on the charge, and a refund the terminal never heard
    of must be repeatable once the cable is back."""
    answers: list[str] = []

    async def cable_then_refund(self, request):
        if len(answers) == 0:
            answers.append("refused")
            raise TerminalUnavailable(
                "cannot connect to 10.0.0.42:3000: refused",
                code="unreachable",
                nothing_sent=True,
            )
        answers.append("refunded")
        return AcquirerResult(status="ok", rrn="8888888888")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.refund",
            new=cable_then_refund,
        ):
            body = {
                "amount_kopecks": 24500,
                "rrn": "9999999999",
                "transaction_uid": "pet-refund:cable",
            }
            first = client.post("/terminal/refund", headers=auth_headers, json=body)
            second = client.post("/terminal/refund", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 503
    assert second.status_code == 200
    assert answers == ["refused", "refunded"]


@pytest.mark.parametrize("code", ["unreachable", "protocol_error"])
def test_a_transport_failure_that_says_nothing_keeps_its_key(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
    code: str,
) -> None:
    """Neither code is on the allow-list, and must never be put on it.

    `unreachable` is raised both by a connection that was refused and by a
    socket that died with the `Purchase` already written; `protocol_error` by
    a malformed reply, which means a reply came back and the request went out.
    Without the adapter's own fact on the exception, both keep the key: the
    repeat is refused instead of charging a card that may already have paid.
    """
    calls: list[int] = []

    async def failing(self, request):
        calls.append(request.amount_kopecks)
        raise TerminalUnavailable("the terminal failed", code=code)

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=failing,
        ):
            body = {"amount_kopecks": 24500, "transaction_uid": f"pet-card:{code}"}
            first = client.post("/terminal/charge", headers=auth_headers, json=body)
            second = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert first.status_code == 503
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "charge_unresolved"
    assert len(calls) == 1


def test_the_refusal_names_the_operation_the_answer_belongs_to(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
) -> None:
    """What the till matches on before it takes a kept answer as its own.

    The key names one sale on one till; the operation, the terminal and the
    amount are checked beside it. Drop any of the four from the body and the
    till either cannot match at all (and sends the cashier to write the
    payment down by hand with the answer in the manager's hand) or matches
    too loosely and records another sale's payment.
    """
    async def charge(self, request):
        return AcquirerResult(status="ok", rrn="9999999999")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=charge,
        ):
            body = {
                "amount_kopecks": 24500,
                "transaction_uid": "pet-card:sale-a:0001",
            }
            client.post("/terminal/charge", headers=auth_headers, json=body)
            repeat = client.post("/terminal/charge", headers=auth_headers, json=body)
    finally:
        client.__exit__(None, None, None)

    assert repeat.status_code == 409
    detail = repeat.json()["detail"]
    assert detail["key"] == "pet-card:sale-a:0001"
    assert detail["operation"] == "charge"
    assert detail["terminal_id"] == fake_terminal.id
    assert detail["amount"] == 24500


@pytest.mark.parametrize("url, body, file_key", [
    ("/devices/register-manual", {"host": "10.0.0.12", "port": 9100, "kind": "receipt"}, "registry_path"),
    ("/terminal/register-manual", {"host": "10.0.0.42", "port": 3000, "kind": "mono_pos"}, "terminal_registry_path"),
])
def test_a_device_change_that_cannot_be_stored_answers_what_to_do(
    config: dict, auth_headers: dict, monkeypatch: pytest.MonkeyPatch,
    url: str, body: dict, file_key: str,
) -> None:
    """With the device file unreadable and not copied aside every change is
    refused — and the route answered a bare 500 the app could not explain."""
    Path(config["server"][file_key]).write_bytes(b'{"half')

    def refuse_copy(*_args: object, **_kwargs: object) -> None:
        raise OSError("antivirus holds the folder")

    monkeypatch.setattr("src.devices.station_text.shutil.copyfile", refuse_copy)
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]):
        with TestClient(create_app(config)) as client:
            response = client.post(url, headers=auth_headers, json=body)

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "device_list_not_saved"


def test_a_device_change_the_disk_refuses_answers_what_to_do(
    client: TestClient, auth_headers: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr("src.devices.station_text.write_station_json", refuse_write)
    response = client.post(
        "/devices/register-manual", headers=auth_headers,
        json={"host": "10.0.0.12", "port": 9100, "kind": "receipt"},
    )

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "device_list_not_saved"


# ---------- a terminal found at a new address (PET-1759) ----------


def test_a_failure_that_may_have_reached_the_card_is_never_sent_again_elsewhere(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
    no_lan_sweep_for_moved_terminals,
) -> None:
    """Only a request that provably never left is retried at a new address.
    A socket that died mid-Purchase must not lead to a lookup, let alone a
    second Purchase, even when the terminal would be found elsewhere."""
    moved = fake_terminal.model_copy(update={
        "network": TerminalNetworkAddress(host="10.0.0.99", port=3000),
    })
    no_lan_sweep_for_moved_terminals.return_value = [moved]
    calls: list[str] = []

    async def dies_mid_purchase(self, request):
        calls.append(self.descriptor.network.host)
        raise TerminalUnavailable("transport error", code="unreachable")

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge",
            new=dies_mid_purchase,
        ):
            response = client.post(
                "/terminal/charge", headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:mid"},
            )
    finally:
        client.__exit__(None, None, None)

    assert response.status_code == 503
    assert calls == ["10.0.0.42"]
    no_lan_sweep_for_moved_terminals.assert_not_called()


def test_the_device_list_names_a_serialless_copy_of_a_registered_terminal(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    copy = client_with_terminal.post(
        "/terminal/register-manual", headers=auth_headers,
        json={"host": "10.0.0.42", "port": 2000, "kind": "privat_pos"},
    ).json()["terminal"]

    listed = {
        t["descriptor"]["id"]: t["duplicate_of"]
        for t in client_with_terminal.get("/terminal", headers=auth_headers).json()["terminals"]
    }

    assert listed == {
        fake_terminal.id: None,
        copy["descriptor"]["id"]: fake_terminal.id,
    }


def test_a_terminal_running_a_card_operation_is_not_swept_for(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
    no_lan_sweep_for_moved_terminals,
) -> None:
    """The sweep probes every host on the terminal's port, the terminal
    itself included: never while it is in the middle of a payment."""
    from src.routes import terminal as terminal_routes

    _register_default(client_with_terminal, auth_headers, fake_terminal.id)
    terminal_routes._busy_terminals.add(fake_terminal.id)
    try:
        refreshed = client_with_terminal.post(
            f"/terminal/{fake_terminal.id}/refresh-address", headers=auth_headers,
        )
    finally:
        terminal_routes._busy_terminals.discard(fake_terminal.id)

    assert refreshed.json()["outcome"] == "busy"
    no_lan_sweep_for_moved_terminals.assert_not_called()


@pytest.mark.parametrize("budget", [5.0, None], ids=["time-left", "no-time-left"])
def test_a_lookup_inside_a_payment_is_held_to_the_time_left(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
    no_lan_sweep_for_moved_terminals, budget,
) -> None:
    """The till is waiting: the sweep gets only what is left of the payment's
    deadline, and with nothing left the cashier is told to refresh the
    address at once while the lookup runs after the answer."""
    budgets: list[float] = []

    def sweep(port, adapter_cls, budget_s):
        budgets.append(budget_s)
        return []

    no_lan_sweep_for_moved_terminals.side_effect = sweep

    async def never_connects(self, request):
        raise TerminalUnavailable("cannot connect", code="unreachable", nothing_sent=True)

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=never_connects,
        ), patch("src.routes.terminal.payment_sweep_budget", return_value=budget):
            response = client.post(
                "/terminal/charge", headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:late"},
            )
            # The background lookup runs on the app's loop after the answer.
            client.portal.call(asyncio.sleep, 0.2)
    finally:
        client.__exit__(None, None, None)

    assert response.status_code == 503
    # Inside the payment the sweep gets the time left minus its grace, so the
    # whole lookup ends inside the deadline.
    assert budgets == [3.0 if budget is not None else 15.0]
    told_to_refresh = "refresh its address" in response.json()["detail"]["message"]
    assert told_to_refresh is (budget is None)


def test_a_new_payment_is_refused_while_the_lookup_after_the_answer_runs(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
    no_lan_sweep_for_moved_terminals,
) -> None:
    """The lookup that runs after a payment's answer holds the terminal's
    card slot: a new payment on that terminal is refused as busy instead of
    being probed by the sweep mid-payment, and the slot is free again once
    the lookup ends."""
    import threading

    from src.routes import terminal as terminal_routes

    sweeping = threading.Event()
    let_go = threading.Event()

    def sweep(port, adapter_cls, budget_s):
        sweeping.set()
        let_go.wait(5)
        return []

    no_lan_sweep_for_moved_terminals.side_effect = sweep
    charges: list[str] = []

    async def never_connects(self, request):
        charges.append(request.transaction_uid)
        raise TerminalUnavailable("cannot connect", code="unreachable", nothing_sent=True)

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=never_connects,
        ), patch("src.routes.terminal.payment_sweep_budget", return_value=None):
            first = client.post(
                "/terminal/charge", headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:one"},
            )
            assert sweeping.wait(5)
            second = client.post(
                "/terminal/charge", headers=auth_headers,
                json={"amount_kopecks": 9900, "transaction_uid": "pet-card:two"},
            )
            let_go.set()
            client.portal.call(asyncio.sleep, 0.2)
            held_after = fake_terminal.id in terminal_routes._busy_terminals
    finally:
        let_go.set()
        client.__exit__(None, None, None)

    assert first.status_code == 503
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "terminal_busy"
    assert charges == ["pet-card:one"]
    assert held_after is False


def test_a_lookup_inside_a_payment_ends_by_the_deadline_grace_included(
    config: dict, fake_terminal: TerminalDescriptor, auth_headers: dict,
    no_lan_sweep_for_moved_terminals,
) -> None:
    """The time left in the payment is a hard bound on the whole lookup, the
    wait behind another lookup of the same terminal included: the sweep's
    grace is taken out of it, not added on top."""
    import time as real_time

    async def stuck_behind_another_lookup(self, registry, terminal_id, **kwargs):
        await asyncio.sleep(5)

    async def never_connects(self, request):
        raise TerminalUnavailable("cannot connect", code="unreachable", nothing_sent=True)

    client = _charging_client(config, fake_terminal, auth_headers)
    try:
        with patch(
            "src.services.terminals.ssi.SSITerminalAdapter.charge", new=never_connects,
        ), patch("src.routes.terminal.payment_sweep_budget", return_value=0.6), \
             patch("src.routes.terminal.SWEEP_GRACE_S", 0.4), \
             patch(
                 "src.services.terminal_relocation.TerminalRelocator.relocate",
                 new=stuck_behind_another_lookup,
             ):
            started = real_time.monotonic()
            response = client.post(
                "/terminal/charge", headers=auth_headers,
                json={"amount_kopecks": 24500, "transaction_uid": "pet-card:bound"},
            )
            waited = real_time.monotonic() - started
    finally:
        client.__exit__(None, None, None)

    assert response.status_code == 503
    assert waited < 0.9


def test_registered_again_is_listed_and_cleared_by_ack(
    client_with_terminal: TestClient, auth_headers: dict, fake_terminal,
) -> None:
    client_with_terminal.post("/terminal/discover", headers=auth_headers)
    for merchant in ("M1", "M2"):
        client_with_terminal.post(
            "/terminal/register", headers=auth_headers,
            json={"id": fake_terminal.id, "default_merchant_id": merchant},
        )
    listed = client_with_terminal.get("/terminal", headers=auth_headers).json()
    assert listed["terminals"][0]["registered_again"]["changes"] == [
        {"field": "default_merchant_id", "from": "M1", "to": "M2"},
    ]
    ack_url = f"/terminal/{fake_terminal.id}/registered-again/ack"

    assert client_with_terminal.post(ack_url).status_code == 401
    first = client_with_terminal.post(ack_url, headers=auth_headers)
    second = client_with_terminal.post(ack_url, headers=auth_headers)

    assert (first.status_code, first.json()["cleared"]) == (200, True)
    assert (second.status_code, second.json()["cleared"]) == (200, False)
    listed = client_with_terminal.get("/terminal", headers=auth_headers).json()
    assert listed["terminals"][0]["registered_again"] is None
    assert client_with_terminal.post(
        "/terminal/nobody/registered-again/ack", headers=auth_headers,
    ).status_code == 404
