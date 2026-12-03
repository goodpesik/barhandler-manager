"""DNS rebinding: a request that does not address this machine is refused
before any route, and every acting route refuses a caller without the key."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    "host", ["localhost:9999", "127.0.0.1:9999", "[::1]:9999", "LOCALHOST"],
)
def test_this_machine_is_served(client: TestClient, host: str) -> None:
    assert client.get("/health", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    ["rebind.attacker.example:9999", "localhost.attacker.example", "127.0.0.1.nip.io:9999", ""],
)
def test_foreign_host_is_refused_before_any_route(
    client: TestClient, auth_headers: dict, host: str,
) -> None:
    # The dashboard carries the key, so it is the first thing a rebinding
    # page would read; the drawer stands for every acting route.
    assert client.get("/", headers={"Host": host}).status_code == 403
    r = client.post("/drawer/open", headers={**auth_headers, "Host": host})
    assert r.status_code == 403


def test_foreign_host_websocket_upgrade_is_refused(client: TestClient) -> None:
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/", headers={"Host": "rebind.attacker.example"}):
            pass


PUBLIC_READS = {"/", "/health", "/busy", "/version"}


def test_every_acting_route_refuses_a_caller_without_the_key(client: TestClient) -> None:
    # A cross-site "simple" POST needs no preflight, so the key check is the
    # only thing that stops it. Every route that is not a public read must
    # answer 401 without the key — a router included without verify_key
    # would act here.
    # The app's own route list (the API schema), with full paths.
    checked = set()
    for template, operations in client.get("/openapi.json").json()["paths"].items():
        if template in PUBLIC_READS:
            continue
        path = re.sub(r"\{[^}]+\}", "x", template)
        for method in operations:
            r = client.request(method.upper(), path)
            assert r.status_code == 401, f"{method} {template} answered {r.status_code}"
            checked.add(f"{method.upper()} {template}")
    for money_or_hardware in (
        "POST /terminal/charge", "POST /terminal/refund", "POST /drawer/open", "POST /fiscal/it/z",
    ):
        assert money_or_hardware in checked
