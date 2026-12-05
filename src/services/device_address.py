"""Which addresses a printer or a card terminal may be reached at.

A terminal registered on an internet address that always answers «approved»
makes card sales look paid while no money arrives, and a network printer is
a raw TCP writer: registered on any address, it writes chosen bytes into any
service of the shop's network or of the internet. So a device is accepted
only on an address of the shop's own network:

* IPv4 private ranges (RFC 1918) and IPv4 link-local (169.254.0.0/16, a
  device cabled straight to the computer without DHCP);
* the IPv4 shared address space (100.64.0.0/10), only for an address the
  operator types at registration (`manual=True`): some networks hand out
  addresses from it to their own devices. Discovery sweeps and the
  automatic relocation of a moved terminal never cover it, because the same
  range is carrier-grade NAT space that also holds other customers'
  devices;
* IPv6 unique local addresses (fc00::/7);
* the loopback only when the manager was started for the emulators or the
  tests (see `loopback_allowed`).

Public addresses, multicast, IPv6 link-local (needs an interface scope) and
everything else are refused.

A host name is resolved once, every address it resolves to must pass, and
the registration stores the resolved address instead of the name: a name
resolved again on every connect could be pointed at another address after
the check (DNS rebinding).

The same rule, with `manual=False`, serves terminal discovery, the printer
LAN scan and the relocation of a moved terminal (`terminal_relocation`).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from typing import Callable, Optional, Union

logger = logging.getLogger(__name__)

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

#: RFC 1918 — the shop's own network.
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
#: A device without DHCP, cabled straight to this computer.
LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
#: Shared address space (RFC 6598): accepted only when the operator typed it.
SHARED_V4 = ipaddress.ip_network("100.64.0.0/10")
#: IPv6 unique local addresses.
UNIQUE_LOCAL_V6 = ipaddress.ip_network("fc00::/7")

REFUSAL_CODE = "device_address_not_local"
REFUSAL_MESSAGE = (
    "Пристрій можна зареєструвати лише за адресою локальної мережі закладу. "
    "Вкажіть приватну адресу пристрою, наприклад 192.168.1.20."
)


class AddressNotLocal(ValueError):
    """The host is not an address of the shop's own network."""


#: Set to "1" only where the manager runs next to the emulators
#: (`emulator/`, local only) or under the test suite. No installer sets it.
LOOPBACK_OPT_IN_ENV = "BHM_ALLOW_LOOPBACK_DEVICES"


def loopback_allowed() -> bool:
    """The loopback is accepted only when the manager was started with the
    emulator/test opt-in; a production install, frozen or from source,
    never has it."""
    return os.environ.get(LOOPBACK_OPT_IN_ENV) == "1"


def local_networks_v4(*, manual: bool) -> tuple:
    """The IPv4 ranges a device may lie in: RFC 1918 always, plus the shared
    address space only for an address the operator typed (`manual`). A sweep
    or an automatic move (`manual=False`) stays inside RFC 1918."""
    return PRIVATE_NETWORKS + (SHARED_V4,) if manual else PRIVATE_NETWORKS


def is_local_device_ip(
    address: IPAddress, *, allow_loopback: bool, manual: bool,
) -> bool:
    """True when a device may be reached at `address`; `manual` is True only
    for an address the operator typed at registration."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.is_loopback:
            return allow_loopback
        return address in UNIQUE_LOCAL_V6
    if address.is_loopback:
        return allow_loopback
    return address in LINK_LOCAL_V4 or any(
        address in net for net in local_networks_v4(manual=manual)
    )


def is_local_device_network(
    network: IPNetwork, *, allow_loopback: Optional[bool] = None,
) -> bool:
    """True when a whole subnet may be swept: it lies inside RFC 1918 or
    the IPv6 unique local range (the loopback only with the opt-in). The
    shared address space is never swept."""
    if network.is_loopback:
        return loopback_allowed() if allow_loopback is None else allow_loopback
    if isinstance(network, ipaddress.IPv6Network):
        return network.subnet_of(UNIQUE_LOCAL_V6)
    return any(network.subnet_of(net) for net in local_networks_v4(manual=False))


def _literal(host: str) -> Optional[IPAddress]:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


Resolver = Callable[..., list]


def local_device_host(
    host: str,
    port: int,
    *,
    allow_loopback: Optional[bool] = None,
    resolve: Optional[Resolver] = None,
) -> str:
    """The address to store for a device the operator typed as `host`.

    Raises AddressNotLocal when the host, or any address a name resolves
    to, is not on the shop's own network, or when a name does not resolve.
    Blocking for a name: call it off the event loop.
    """
    if allow_loopback is None:
        allow_loopback = loopback_allowed()
    name = host.strip()
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    literal = _literal(name)
    if literal is not None:
        if not is_local_device_ip(literal, allow_loopback=allow_loopback, manual=True):
            raise AddressNotLocal(f"{literal} is not an address of the local network")
        return str(literal)
    try:
        infos = (resolve or socket.getaddrinfo)(name, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise AddressNotLocal(f"{name!r} could not be resolved: {exc}") from exc
    resolved: list[IPAddress] = []
    for info in infos:
        address = _literal(str(info[4][0]))
        if address is not None and address not in resolved:
            resolved.append(address)
    if not resolved:
        raise AddressNotLocal(f"{name!r} resolved to no address")
    outside = [
        str(a) for a in resolved
        if not is_local_device_ip(a, allow_loopback=allow_loopback, manual=True)
    ]
    if outside:
        raise AddressNotLocal(
            f"{name!r} resolves to {', '.join(outside)}, not an address of the local network"
        )
    return str(resolved[0])


async def checked_device_host(host: str, port: int, device: str) -> str:
    """`local_device_host` for a registration route: the address to store,
    or an HTTP 422 refusal with the code the products translate."""
    from fastapi import HTTPException

    try:
        return await asyncio.to_thread(local_device_host, host, port)
    except AddressNotLocal as exc:
        logger.warning(
            "%s registration refused for %s:%s: %s", device, host[:100], port, exc,
        )
        raise HTTPException(
            status_code=422,
            detail={"code": REFUSAL_CODE, "message": REFUSAL_MESSAGE},
        ) from exc
