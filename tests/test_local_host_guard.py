"""DNS rebinding: a request that does not address this machine is refused
before any route, and every acting route refuses a caller without the key
or from a page that is not on the list."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from src.constants import DEFAULT_API_KEY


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


def test_foreign_host_websocket_upgrade_is_refused() -> None:
    # The manager has no WebSocket route of its own, so the guard is put in
    # front of a throwaway one: a local Host gets through, a foreign one is
    # refused at the upgrade.
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute
    from starlette.websockets import WebSocket, WebSocketDisconnect

    from src.services.local_host_guard import LocalHostOnly

    async def greet(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    app = Starlette(routes=[WebSocketRoute("/ws", greet)])
    app.add_middleware(LocalHostOnly)
    ws_client = TestClient(app)

    with ws_client.websocket_connect("/ws", headers={"Host": "localhost:9999"}) as ws:
        assert ws.receive_text() == "hello"
    with pytest.raises(WebSocketDisconnect):
        with ws_client.websocket_connect("/ws", headers={"Host": "rebind.attacker.example"}):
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


def test_every_acting_route_refuses_a_foreign_page_even_with_the_key(client: TestClient) -> None:
    # CORS is enforced by the browser only; the same list is checked on the
    # server, before the route runs, on every router that takes the key (one
    # shared dependency). A router included without it would act here.
    checked = set()
    for template, operations in client.get("/openapi.json").json()["paths"].items():
        if template in PUBLIC_READS:
            continue
        path = re.sub(r"\{[^}]+\}", "x", template)
        for method in operations:
            r = client.request(
                method.upper(), path,
                headers={"X-Api-Key": DEFAULT_API_KEY, "Origin": "https://evil.example"},
            )
            assert r.status_code == 403, f"{method} {template} answered {r.status_code}"
            assert r.json()["detail"]["code"] == "origin_not_allowed"
            checked.add(f"{method.upper()} {template}")
    for forwarded_or_hardware in (
        "POST /offline/fiscal{path}", "POST /offline/sync", "POST /terminal/charge", "POST /drawer/open",
    ):
        assert forwarded_or_hardware in checked
