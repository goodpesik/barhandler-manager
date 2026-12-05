"""Which addresses a printer or a terminal may be registered at."""

from __future__ import annotations

import ipaddress
import socket

import pytest

from src.services import device_address
from src.services.device_address import (
    AddressNotLocal,
    is_local_device_ip,
    is_local_device_network,
    local_device_host,
)


def _resolver(*addresses: str):
    def resolve(host, port, type=0):  # noqa: A002 — getaddrinfo's own name
        family = lambda a: socket.AF_INET6 if ":" in a else socket.AF_INET  # noqa: E731
        return [(family(a), socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]
    return resolve


def _no_resolver(host, port, type=0):  # noqa: A002
    raise AssertionError("a literal address must not be resolved")


@pytest.mark.parametrize("host, allowed", [
    ("10.0.0.5", True),
    ("172.16.0.1", True),
    ("172.31.255.254", True),
    ("192.168.1.20", True),
    ("169.254.10.3", True),           # cabled straight, no DHCP
    ("[fd12:3456::1]", True),         # IPv6 unique local
    ("172.32.0.1", False),            # just past 172.16.0.0/12
    ("8.8.8.8", False),
    ("100.64.3.7", True),             # shared space, typed by the operator
    ("100.127.255.254", True),        # last address of 100.64.0.0/10
    ("100.128.0.1", False),           # just past 100.64.0.0/10
    ("100.63.255.255", False),        # just before it
    ("224.0.0.251", False),
    ("0.0.0.0", False),
    ("fe80::1", False),               # IPv6 link-local
    ("2001:db8::1", False),
    ("::ffff:8.8.8.8", False),        # public IPv4 written as IPv6
])
def test_a_literal_address_is_accepted_only_on_the_local_network(host, allowed) -> None:
    if allowed:
        assert local_device_host(host, 9100, allow_loopback=False, resolve=_no_resolver)
    else:
        with pytest.raises(AddressNotLocal):
            local_device_host(host, 9100, allow_loopback=False, resolve=_no_resolver)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.8.0.1", "::1"])
def test_the_loopback_only_where_the_caller_allows_it(host) -> None:
    with pytest.raises(AddressNotLocal):
        local_device_host(host, 3000, allow_loopback=False, resolve=_no_resolver)
    assert local_device_host(host, 3000, allow_loopback=True, resolve=_no_resolver)


@pytest.mark.parametrize("value", [None, "", "0", "true"])
def test_the_loopback_is_refused_without_the_emulator_opt_in(monkeypatch, value) -> None:
    """A production install, frozen or run from source, has no opt-in."""
    if value is None:
        monkeypatch.delenv(device_address.LOOPBACK_OPT_IN_ENV, raising=False)
    else:
        monkeypatch.setenv(device_address.LOOPBACK_OPT_IN_ENV, value)
    with pytest.raises(AddressNotLocal):
        local_device_host("127.0.0.1", 3000, resolve=_no_resolver)
    assert not is_local_device_network(ipaddress.ip_network("127.0.0.0/29"))


def test_the_loopback_is_allowed_with_the_emulator_opt_in(monkeypatch) -> None:
    monkeypatch.setenv(device_address.LOOPBACK_OPT_IN_ENV, "1")
    assert local_device_host("127.0.0.1", 3000, resolve=_no_resolver) == "127.0.0.1"
    assert is_local_device_network(ipaddress.ip_network("127.0.0.0/29"))


def test_a_name_is_stored_as_the_address_it_resolved_to() -> None:
    """Pinned: a name looked up again on every connect could be pointed
    elsewhere after the check."""
    assert local_device_host(
        "printer.lan", 9100, allow_loopback=False, resolve=_resolver("192.168.1.30"),
    ) == "192.168.1.30"


@pytest.mark.parametrize("addresses", [
    ("93.184.216.34",),
    ("192.168.1.30", "93.184.216.34"),  # one bad address is enough
    ("8.8.4.4", "100.64.0.9"),
])
def test_a_name_resolving_outside_the_local_network_is_refused(addresses) -> None:
    with pytest.raises(AddressNotLocal):
        local_device_host(
            "pay.example", 3000, allow_loopback=False, resolve=_resolver(*addresses),
        )


def test_a_name_that_does_not_resolve_is_refused() -> None:
    def fails(host, port, type=0):  # noqa: A002
        raise socket.gaierror("Name or service not known")

    with pytest.raises(AddressNotLocal):
        local_device_host("nowhere.lan", 3000, allow_loopback=False, resolve=fails)


@pytest.mark.parametrize("network, sweepable", [
    ("192.168.0.0/24", True),
    ("10.20.30.0/24", True),
    ("100.64.3.0/24", False),         # shared space: carrier, never swept
    ("172.16.5.0/24", True),
    ("100.0.0.0/8", False),           # wider than 100.64.0.0/10
    ("203.0.113.0/24", False),
    ("169.254.1.0/24", False),        # discovery never sweeps link-local
])
def test_only_a_private_subnet_may_be_swept(network, sweepable) -> None:
    assert is_local_device_network(ipaddress.ip_network(network)) is sweepable


@pytest.mark.parametrize("address, manual, allowed", [
    ("100.64.3.7", True, True),
    ("100.64.3.7", False, False),     # an automatic move never goes there
    ("192.168.1.20", False, True),
    ("169.254.10.3", False, True),
])
def test_the_shared_address_space_is_local_only_when_typed_by_hand(
    address, manual, allowed,
) -> None:
    assert is_local_device_ip(
        ipaddress.ip_address(address), allow_loopback=False, manual=manual,
    ) is allowed
