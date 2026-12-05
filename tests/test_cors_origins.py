"""PET-996 — which pages may call the manager from a browser.

The offline Petshandler till is served from 127.0.0.1:9898 and prints
through this manager; its preflight used to be refused, so nothing printed.
"""

from __future__ import annotations

import pytest

from src.constants import DEFAULT_API_KEY
# The products' admin pages, written out here so a host dropped from the
# manager's list fails the suite instead of silently leaving with it.
PRODUCT_PAGES = [
    "https://work.petshandler.com",
    "https://app.petshandler.com",
    "https://work.barhandler.com",
    "https://work.fitshandler.com",
    "https://app.fitshandler.com",
    "https://work.fitstudiocrm.com",
    "https://app.fitstudiocrm.com",
]

# There are no per-client subdomains: any host of our domains that is not a
# product's admin host is someone else's page as far as the manager is
# concerned (a taken-over or user-content subdomain, a landing page).
NOT_OUR_PAGES = [
    "https://evil.petshandler.com",
    "https://dev.fitshandler.com",
    "https://a.work.petshandler.com",
    "https://x.y.barhandler.com",
    "https://barhandler.com",
    "https://petshandler.com",
]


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
        *PRODUCT_PAGES,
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
        *NOT_OUR_PAGES,
    ],
)
def test_other_pages_may_not(client, origin):
    r = preflight(client, origin)
    assert r.headers.get("access-control-allow-origin") != origin


def _act(client, origin):
    return client.post(
        "/devices/register", json={},
        headers={"Origin": origin, "X-Api-Key": DEFAULT_API_KEY},
    )


@pytest.mark.parametrize("origin", NOT_OUR_PAGES)
def test_other_subdomains_of_our_domains_are_refused_on_the_server(client, origin):
    r = _act(client, origin)
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "origin_not_allowed"


@pytest.mark.parametrize("origin", PRODUCT_PAGES)
def test_product_pages_pass_the_server_check(client, origin):
    r = _act(client, origin)
    assert r.status_code == 422  # past the origin check, refused on the empty body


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
