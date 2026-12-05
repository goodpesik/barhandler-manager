"""PET-1728 — the browsers paired for fiscal signing: the store and the switch."""

from __future__ import annotations

import json
import re
import stat

import pytest

from src.services import cutover, fiscal_pairing
from src.services.fiscal_pairing import FiscalPairings, PairingRefused, verifier_of
from src.services.origin_guard import own_page, pairing_page

SECRET = "s" * 43
PAGE = "https://work.petshandler.com"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _store(tmp_path, clock=None):
    return FiscalPairings(path=tmp_path / "fiscal-pairings.json", clock=clock or Clock())


def _paired(store, product="petshandler", origin=PAGE, secret=SECRET):
    pending = store.request(product, origin, "Каса 1", verifier_of(secret))
    store.approve(pending.id)
    return f"{pending.id}.{secret}"


def test_a_paired_call_passes_and_every_wrong_part_is_refused(tmp_path):
    store = _store(tmp_path)
    header = _paired(store)
    pairing_id = header.split(".")[0]
    assert store.check(header, "petshandler", PAGE).refusal is None
    refused = {
        "no header": store.check(None, "petshandler", PAGE),
        "malformed": store.check("not-a-pairing", "petshandler", PAGE),
        "unknown id": store.check("x" * 22 + "." + SECRET, "petshandler", PAGE),
        "wrong secret": store.check(f"{pairing_id}.{'t' * 43}", "petshandler", PAGE),
        "other product": store.check(header, "fitstudiocrm", PAGE),
        "other page": store.check(header, "petshandler", "https://app.petshandler.com"),
        "no origin": store.check(header, "petshandler", None),
    }
    codes = {name: v.refusal["code"] for name, v in refused.items()}
    assert codes == {
        "no header": "fiscal_pairing_required",
        "malformed": "fiscal_pairing_required",
        "unknown id": "fiscal_pairing_unknown",
        "wrong secret": "fiscal_pairing_unknown",
        "other product": "fiscal_pairing_unknown",
        "other page": "fiscal_pairing_required",
        "no origin": "fiscal_pairing_required",
    }
    assert store.revoke(pairing_id)
    assert store.check(header, "petshandler", PAGE).refusal["code"] == "fiscal_pairing_unknown"


def test_a_request_expires_and_no_more_than_three_wait(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    first = store.request("petshandler", PAGE, "", verifier_of(SECRET))
    store.request("petshandler", "https://app.petshandler.com", "", verifier_of(SECRET))
    store.request("fitstudiocrm", "https://work.fitshandler.com", "", verifier_of(SECRET))
    with pytest.raises(PairingRefused) as refused:
        store.request("petshandler", "https://admin.petshandler.com", "", verifier_of(SECRET))
    assert refused.value.status == 429
    clock.now += fiscal_pairing.PENDING_TTL_S
    assert store.request_state(first.id, PAGE) == fiscal_pairing.EXPIRED
    with pytest.raises(PairingRefused):
        store.approve(first.id)
    # Expired requests no longer count against the cap.
    store.request("petshandler", "https://admin.petshandler.com", "", verifier_of(SECRET))
    # Another page is told nothing about a request it did not make.
    assert store.request_state(first.id, "https://app.petshandler.com") is None


def test_a_page_holds_one_place_in_the_queue_its_newer_request_replaces_the_older(tmp_path):
    store = _store(tmp_path)
    older = store.request("petshandler", PAGE, "", verifier_of(SECRET))
    newer = store.request("fitstudiocrm", PAGE, "", verifier_of(SECRET))
    assert store.request_state(older.id, PAGE) == fiscal_pairing.EXPIRED
    assert [r["id"] for r in store.waiting()] == [newer.id]
    with pytest.raises(PairingRefused):
        store.approve(older.id)
    # Another page still finds room beside it.
    other = store.request("petshandler", "https://app.petshandler.com", "", verifier_of(SECRET))
    assert {r["id"] for r in store.waiting()} == {newer.id, other.id}


@pytest.mark.parametrize("revoke_all", [False, True], ids=["revoke-one", "switch-product-off"])
def test_a_removal_that_cannot_be_saved_is_refused_and_the_pairing_kept(tmp_path, monkeypatch, revoke_all):
    store = _store(tmp_path)
    header = _paired(store)
    pairing_id = header.split(".")[0]
    monkeypatch.setattr(fiscal_pairing.os, "replace", _fail_write)
    with pytest.raises(PairingRefused) as refused:
        store.forget_product("petshandler") if revoke_all else store.revoke(pairing_id)
    assert refused.value.status == 500
    assert refused.value.detail["code"] == "fiscal_pairing_save_failed"
    # Memory matches the file: the pairing a restart would load still checks.
    assert store.check(header, "petshandler", PAGE).refusal is None
    assert _store(tmp_path).check(header, "petshandler", PAGE).refusal is None


def _fail_write(*_args):
    raise OSError("disk full")


def test_only_the_verifier_is_kept_on_disk_readable_by_this_user_only(tmp_path):
    store = _store(tmp_path)
    header = _paired(store)
    path = tmp_path / "fiscal-pairings.json"
    assert SECRET not in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = _store(tmp_path)
    assert again.check(header, "petshandler", PAGE).refusal is None
    assert "verifier" not in json.dumps(again.pairings())


def test_switching_a_product_off_removes_its_pairings_only(tmp_path):
    store = _store(tmp_path)
    pets = _paired(store)
    fit = _paired(store, product="fitstudiocrm", origin="https://work.fitshandler.com")
    assert store.forget_product("petshandler") == 1
    assert store.check(pets, "petshandler", PAGE).refusal is not None
    assert store.check(fit, "fitstudiocrm", "https://work.fitshandler.com").refusal is None


def test_past_the_cap_the_pairing_used_longest_ago_goes(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    headers = []
    for _ in range(fiscal_pairing.MAX_PAIRINGS_PER_PRODUCT):
        clock.now += 1
        headers.append(_paired(store))
    clock.now += 1
    store.check(headers[0], "petshandler", PAGE)  # the oldest is used again
    clock.now += 1
    _paired(store)
    assert store.check(headers[0], "petshandler", PAGE).refusal is None
    assert store.check(headers[1], "petshandler", PAGE).refusal is not None
    assert len(store.pairings()) == fiscal_pairing.MAX_PAIRINGS_PER_PRODUCT


@pytest.mark.parametrize(
    "origin, fetch_site, method, allowed",
    [
        ("http://localhost:9999", "same-origin", "POST", True),
        ("http://localhost:9999", None, "POST", True),
        (None, "same-origin", "GET", True),
        (None, "same-origin", "POST", False),
        (None, None, "GET", False),
        ("http://localhost:4200", None, "POST", False),
        ("http://127.0.0.1:9898", None, "POST", False),
        ("https://work.petshandler.com", None, "POST", False),
        ("http://localhost:9999", "same-site", "POST", False),
    ],
)
def test_only_the_managers_own_page_may_grant(origin, fetch_site, method, allowed):
    assert own_page(origin, "localhost:9999", fetch_site, method) is allowed


def test_a_page_on_this_machine_may_ask_to_pair_only_when_the_install_allows_it():
    pages = re.compile(r"https://work\.petshandler\.com")
    assert pairing_page(PAGE, pages, allow_local=False)
    assert not pairing_page("http://localhost:4200", pages, allow_local=False)
    assert pairing_page("http://localhost:4200", pages, allow_local=True)
    assert not pairing_page(None, pages, allow_local=True)


@pytest.mark.parametrize("value, enforced", [(None, False), (True, True), (False, False), ("yes", False)])
def test_the_strict_switch_follows_the_release_default_unless_the_install_overrides_it(value, enforced, monkeypatch):
    server = {} if value is None else {cutover.CONFIG_KEY: value}
    assert cutover.strict_checks_enforced({"server": server}) is enforced
    monkeypatch.setattr(cutover, "ENFORCED_BY_DEFAULT", True)
    assert cutover.strict_checks_enforced({"server": server}) is (value if isinstance(value, bool) else True)
