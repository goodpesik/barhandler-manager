"""PET-996 — which pages may call the manager from a browser.

The offline Petshandler till is served from 127.0.0.1:9898 and prints
through this manager; its preflight used to be refused, so nothing printed.
"""

from __future__ import annotations

import pytest


def preflight(client, origin: str):
    return client.options(
        "/printers",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-api-key",
        },
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:9898",
        "http://localhost:9898",
        "https://work.petshandler.com",
        "https://app.fitstudiocrm.com",
        "https://app.fitshandler.com",
        "https://dev.fitshandler.com",
    ],
)
def test_our_pages_may_call(client, origin):
    r = preflight(client, origin)
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == origin


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1.evil.example",
        "https://evil.example",
        "http://127.0.0.2:9898",
        "https://app.fitshandler.com.evil.example",
        "http://app.fitshandler.com",
    ],
)
def test_other_pages_may_not(client, origin):
    r = preflight(client, origin)
    assert r.headers.get("access-control-allow-origin") != origin


# Firebase Hosting is free for anyone: only our own sites may call, by exact
# name, and only they get the Private Network Access answer.
@pytest.mark.parametrize(
    "origin",
    [
        "https://petshandler-production.web.app",
        "https://fitstudiocrm.web.app",
        "https://bar-handler.firebaseapp.com",
    ],
)
def test_our_firebase_sites_may_call_the_private_network(client, origin):
    r = client.options(
        "/printers",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert r.headers.get("access-control-allow-origin") == origin
    assert r.headers.get("access-control-allow-private-network") == "true"


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.web.app",
        "https://evil.firebaseapp.com",
        "https://bar-handler--preview-abc.web.app",
        "https://petshandler-dev.web.app.evil.example",
    ],
)
def test_other_firebase_sites_get_no_cors_answer(client, origin):
    r = client.options(
        "/printers",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert r.headers.get("access-control-allow-origin") != origin
    assert r.headers.get("access-control-allow-private-network") is None
