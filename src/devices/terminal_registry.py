"""Persistent POS terminal registry.

Parallels `PrinterRegistry` — same shape, separate file (`terminals.json`
next to `printers.json`). Concrete adapter is instantiated lazily on
each access; SSI is request/response per call so we don't hold sockets
between charges. The mapping `TerminalKind → TerminalAdapter class` is
maintained here so the route layer never imports a specific vendor.
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Type

from src.devices.station_text import (
    keep_unreadable_copy,
    parse_device_list,
    read_station_text,
    store_registry,
)
from src.models.terminal import (
    PREVIOUS_HOSTS_KEPT,
    MerchantBinding,
    RegisteredAgain,
    RegistrationChange,
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalRegistration,
    TerminalRegistrationRequest,
    TerminalTransport,
    legacy_network_terminal_id,
    make_network_terminal_id,
    make_terminal_id,
)
from src.services.terminals.base import TerminalAdapter
from src.services.terminals.bpos import BposTerminalAdapter
from src.services.terminals.oschad import OschadTerminalAdapter
from src.services.terminals.printec import DEFAULT_TCP_PORT as PRINTEC_TCP_PORT
from src.services.terminals.printec import PrintecPosApiAdapter
from src.services.terminals.privatbank import PrivatBankTerminalAdapter
from src.services.terminals.ssi import SSITerminalAdapter

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path("terminals.json")


class UnknownTerminal(Exception):
    """Raised when a route asks for a terminal id we don't know."""


# Adapter selection is per-bank because wire formats diverge:
#   - SSI ECR JSON (TCP 3000, STX+LEN+LRC) — Mono + any SSI-firmware unit
#     (generic_ssi). PrivatBank licenses SSI middleware on some legacy
#     units; those register as generic_ssi.
#   - PrivatBank ECR JSON (TCP 2000, 0x00-terminated) — Ingenico/PAX/
#     NEWLAND with Privat's JSON firmware.
#   - Printec PosAPI, direct LAN (TCP 5001, PosAPI frames + CRC-16) —
#     Raiffeisen, PUMB and any other bank's Printec terminal. Every PosAPI
#     kind maps here: the newline-JSON bridge model in `posapi.py` was never
#     a protocol a real terminal or bridge speaks (PET-1718).
#   - BPOS1 / BPOS Light (bridge, length-prefixed JSON) — Bank Pivdenny
#     and Sense Bank (formerly Alfa) Ingenico terminals.
#   - Oschadbank ECR (bridge, STX/ETX JSON).
# Adding a vendor with a new wire format = new adapter class + one entry
# here (+ a discovery probe/port in scan.py); the route layer is unaffected.
_ADAPTER_FOR_KIND: Dict[TerminalKind, Type[TerminalAdapter]] = {
    # SSI
    TerminalKind.mono_pos: SSITerminalAdapter,
    TerminalKind.generic_ssi: SSITerminalAdapter,
    # PrivatBank
    TerminalKind.privat_pos: PrivatBankTerminalAdapter,
    # Printec PosAPI, direct to the terminal
    TerminalKind.printec_pos: PrintecPosApiAdapter,
    TerminalKind.pumb_pos: PrintecPosApiAdapter,
    TerminalKind.raif_pos: PrintecPosApiAdapter,
    TerminalKind.generic_posapi: PrintecPosApiAdapter,
    # BPOS
    TerminalKind.pivdenny_pos: BposTerminalAdapter,
    TerminalKind.sense_pos: BposTerminalAdapter,
    TerminalKind.generic_bpos: BposTerminalAdapter,
    # Oschadbank
    TerminalKind.oschad_pos: OschadTerminalAdapter,
}


#: The protocol a registration falls back to when none was named, none was
#: probed and none is on file. It is the last step of one chain — see
#: `_kind_for_registration` — and the transport chooses which value that step
#: takes, because what reaches us over each transport differs: a network
#: terminal is probed, so a fallback there is rare and SSI is the broadest
#: wire format; a COM port is never probed (writing to an arbitrary port could
#: disturb another serial device), and a terminal on one is a PrivatBank unit
#: over USB. A transport absent here falls back to `_DEFAULT_LAST_RESORT_KIND`.
_LAST_RESORT_KIND_FOR_TRANSPORT: Dict[TerminalTransport, TerminalKind] = {
    TerminalTransport.serial: TerminalKind.privat_pos,
}
_DEFAULT_LAST_RESORT_KIND = TerminalKind.generic_ssi


#: How the log names where a kind came from. A registration that goes quiet is
#: read back from these lines, so each one names the step of the chain that
#: actually decided — a manual entry and a COM port are not discovery.
_SOURCE_CALLER = "the caller"
_SOURCE_DISCOVERY = "discovery"
_SOURCE_MANUAL_ENTRY = "the manual entry"
_SOURCE_PREVIOUS_REGISTRATION = "the previous registration"
_SOURCE_STORED_DESCRIPTOR = "the stored descriptor"
_SOURCE_LAST_RESORT = "the default for its transport"


#: Before the direct Printec adapter these kinds dialled a local JSON bridge on
#: this port. Nothing speaks that model; the terminal itself listens on
#: `PRINTEC_TCP_PORT`, so a stored registration is moved there on load.
_POSAPI_BRIDGE_PORT = 8080
_KINDS_MOVED_OFF_THE_BRIDGE = frozenset({
    TerminalKind.pumb_pos, TerminalKind.raif_pos, TerminalKind.generic_posapi,
})


def _kind_enum(value: object) -> TerminalKind:
    """A stored `kind` as the enum. `TerminalRegistration` keeps the enum,
    but a model read back with `use_enum_values` hands over the plain
    string, and both reach this module."""
    return TerminalKind(getattr(value, "value", value))


def _descriptor_kind(descriptor: Optional[TerminalDescriptor]) -> Optional[TerminalKind]:
    """The kind a descriptor carries, as the enum, or nothing when the
    descriptor is absent or was filed without one (no probe has read the
    protocol yet). `TerminalDescriptor` is built with `use_enum_values`,
    so the field is a plain string."""
    if descriptor is None or descriptor.kind is None:
        return None
    return _kind_enum(descriptor.kind)


def _last_resort_kind(descriptor: TerminalDescriptor) -> TerminalKind:
    """The protocol to drive this terminal with when nothing is known about
    it at all. Reached only after the named kind, the descriptor and the
    previous registration have all come up empty."""
    transport = descriptor.transport
    return _LAST_RESORT_KIND_FOR_TRANSPORT.get(
        TerminalTransport(getattr(transport, "value", transport)),
        _DEFAULT_LAST_RESORT_KIND,
    )


def _descriptor_address(descriptor: TerminalDescriptor) -> str:
    net = descriptor.network
    if net is not None:
        return f"{net.host}:{net.port}"
    com = descriptor.com
    return com.port if com is not None else "no address"


def _address_of(reg: TerminalRegistration) -> Optional[str]:
    """Where the terminal is reached: host:port, its COM port, or None."""
    net = reg.descriptor.network
    if net is not None:
        return f"{net.host}:{net.port}"
    com = reg.descriptor.com
    return com.port if com is not None else None


def _registered_again(
    old: TerminalRegistration, new: TerminalRegistration,
) -> Optional[RegisteredAgain]:
    """What a terminal registered again changed where card payments go
    (its address, protocol or default merchant), or None when nothing.
    A registration pointed elsewhere makes sales look paid while no money
    arrives, so the change is said at warn and kept on the registration
    until someone acknowledges it."""
    changes = [
        RegistrationChange(field=field, from_=before, to=after)
        for field, before, after in (
            ("address", _address_of(old), _address_of(new)),
            ("protocol", getattr(old.kind, "value", old.kind), getattr(new.kind, "value", new.kind)),
            ("default_merchant_id", old.default_merchant_id, new.default_merchant_id),
        )
        if before != after
    ]
    if not changes:
        return None
    logger.warning(
        "terminal %s registered again: %s", new.descriptor.id,
        "; ".join(
            f"{c.field.replace('_id', '').replace('_', ' ')} {c.from_!r} -> {c.to!r}"
            for c in changes
        ),
    )
    return RegisteredAgain(
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        changes=changes,
    )


def _merge_registered_again(
    first: Optional[RegisteredAgain], second: Optional[RegisteredAgain],
) -> Optional[RegisteredAgain]:
    """One note for two unacknowledged re-registrations of one terminal.

    Each field keeps the value from before the earlier change and the
    value after the later one, so A -> B then B -> C reads A -> C and the
    first move is not hidden. A field that came back to where it started
    is left out; when every field did, nothing is kept. `at` is the
    later of the two."""
    if first is None or second is None:
        return first or second
    earlier, later = sorted((first, second), key=lambda note: note.at)
    merged: Dict[str, RegistrationChange] = {
        c.field: c.model_copy() for c in earlier.changes
    }
    for c in later.changes:
        kept = merged.get(c.field)
        merged[c.field] = (
            kept.model_copy(update={"to": c.to}) if kept else c.model_copy()
        )
    changes = [c for c in merged.values() if c.from_ != c.to]
    if not changes:
        return None
    return RegisteredAgain(at=later.at, changes=changes)


def _hosts_left_behind(
    kept: list[str], old_host: Optional[str], new_host: Optional[str],
) -> list[str]:
    """`previous_hosts` after a terminal goes from `old_host` to
    `new_host`: the address it left is added newest last, the one it is
    at now is not listed, no address twice, bounded by
    `PREVIOUS_HOSTS_KEPT`."""
    previous = [h for h in kept if h != new_host]
    if old_host is not None and old_host != new_host:
        previous = [h for h in previous if h != old_host] + [old_host]
    return previous[-PREVIOUS_HOSTS_KEPT:]


def _rekey_winner_first(
    position: int, reg: TerminalRegistration,
) -> tuple[int, int, int, int, int]:
    """Sort key putting the registration that should keep the id first.

    When one terminal is stored under several of its old addresses, one
    of them keeps the id. There is no timestamp in the file to go by, so
    the order is what the shop would lose by picking wrong: the operator's
    own work — the nickname, the named merchant bindings, the default
    merchant. A stale address is NOT part of this on purpose, but it is
    not ignored either: the surviving registration is given the newest
    address of the copies (see `_address_donor`), because nothing in the
    code rewrites a stored address by itself.

    `position` — the place of the entry in terminals.json — is the last
    term, so that two equally-furnished copies still have one answer and
    the same file always gives the same one; dict order was what made
    the loss unpredictable in the first place. Later in the file means
    registered later, which is also the copy whose address is most
    likely to be the live one, so there is nothing left to carry over.
    """
    merchants = reg.merchants or []
    return (
        0 if (reg.nickname or "").strip() else 1,
        -sum(1 for m in merchants if (m.nickname or "").strip()),
        -len(merchants),
        0 if reg.default_merchant_id else 1,
        -position,
    )


def _address_donor(
    candidates: list[tuple[int, str, TerminalRegistration]],
) -> tuple[int, str, TerminalRegistration]:
    """The copy whose address the survivor should end up with.

    The file carries no timestamps, so the only recency signal is the
    order of the entries: a registration is appended when it is written
    under a new id, so a later entry was registered later and its
    address is the one the terminal answered on most recently.

    This matters because nothing else ever fixes it. The address lives
    in `descriptor.network`, and only `register()` — the operator adding
    the terminal by hand — ever replaces a descriptor; neither a
    discovery sweep nor a charge writes it back. So a survivor left
    holding a dead address goes on dialing the dead address, and a
    terminal that worked before the upgrade stops working.
    """
    return max(candidates, key=lambda item: item[0])


def _absorb_losing_registration(
    winner: TerminalRegistration, loser: TerminalRegistration,
) -> tuple[list[str], list[str]]:
    """Take into `winner` what only `loser` has; report what moved and
    what was thrown away.

    Both describe the same physical terminal, so the merchant bindings
    are two readings of one device and can be put together. The winner's
    own values are never overwritten — it was chosen for having them.

    Whatever the winner already has its own answer for cannot be kept,
    and the operator typed it once, so it is named in the log with its
    value. Otherwise a nickname or a default merchant the shop chose
    disappears with nothing left to read it off, not even to put it
    back by hand.
    """
    carried: list[str] = []
    dropped: list[str] = []
    if (loser.nickname or "").strip():
        if not (winner.nickname or "").strip():
            winner.nickname = loser.nickname
            carried.append(f"nickname {loser.nickname!r}")
        elif loser.nickname != winner.nickname:
            dropped.append(
                f"nickname {loser.nickname!r} (the surviving one is "
                f"{winner.nickname!r})",
            )
    by_key = {
        (m.merchant_id, m.terminal_id or ""): m for m in winner.merchants
    }
    added = 0
    renamed = 0
    for m in loser.merchants:
        key = (m.merchant_id, m.terminal_id or "")
        kept = by_key.get(key)
        if kept is None:
            winner.merchants.append(m)
            by_key[key] = m
            added += 1
        elif not (kept.nickname or "").strip() and (m.nickname or "").strip():
            kept.nickname = m.nickname
            renamed += 1
        elif (m.nickname or "").strip() and m.nickname != kept.nickname:
            dropped.append(
                f"merchant {m.merchant_id} nickname {m.nickname!r} (the "
                f"surviving one is {kept.nickname!r})",
            )
    if added:
        carried.append(f"{added} merchant binding(s)")
    if renamed:
        carried.append(f"{renamed} merchant nickname(s)")
    if loser.default_merchant_id:
        if not winner.default_merchant_id:
            winner.default_merchant_id = loser.default_merchant_id
            winner.default_terminal_id = (
                winner.default_terminal_id or loser.default_terminal_id
            )
            carried.append(
                f"default merchant {loser.default_merchant_id}"
                + (
                    f"/{loser.default_terminal_id}"
                    if loser.default_terminal_id else ""
                ),
            )
        elif loser.default_merchant_id != winner.default_merchant_id:
            dropped.append(
                f"default merchant {loser.default_merchant_id} (the "
                f"surviving one is {winner.default_merchant_id})",
            )
    if loser.registered_again is not None:
        # Not acknowledged yet on the copy that gives way: the change it
        # describes is still where card payments go, so it stays shown.
        winner.registered_again = _merge_registered_again(
            winner.registered_again, loser.registered_again,
        )
        carried.append(
            f"re-registration from {loser.registered_again.at} not yet "
            f"acknowledged",
        )
    if loser.kind != winner.kind:
        # The kind picks the wire adapter, so it is never taken over on
        # a guess — but two readings of one device disagreeing about its
        # bank is worth saying out loud, with both values.
        dropped.append(
            f"kind {getattr(loser.kind, 'value', loser.kind)} (the "
            f"surviving one speaks "
            f"{getattr(winner.kind, 'value', winner.kind)})",
        )
    return carried, dropped


def serialless_duplicates(
    registrations: list[TerminalRegistration],
    serials_seen_at: Dict[str, str],
) -> Dict[str, str]:
    """Registrations without a serial number that are a device already
    registered with one: id of the serial-less copy -> id of the other.

    PET-1759. A terminal added by hand by its address has no serial, so its
    id is the address, and it goes stale with every DHCP move while the
    registration found by the scan follows the device. The two are the same
    device when the serial-less one is at the address the other one has
    now, at an address the other one has had, or at an address where its
    serial number was seen by a scan.
    """
    serial_owner: Dict[str, str] = {}
    host_owner: Dict[str, str] = {}
    for reg in registrations:
        d = reg.descriptor
        if d.serial and d.network is not None:
            serial_owner.setdefault(d.serial, d.id)
            for host in [*reg.previous_hosts, d.network.host]:
                host_owner[host] = d.id
    duplicates: Dict[str, str] = {}
    for reg in registrations:
        d = reg.descriptor
        serialless_on_network = not d.serial and d.network is not None
        if serialless_on_network:
            host = d.network.host
            twin = host_owner.get(host) or serial_owner.get(
                serials_seen_at.get(host, ""),
            )
            if twin is not None and twin != d.id:
                duplicates[d.id] = twin
    return duplicates


class TerminalRegistry:
    """In-memory map of registered terminals, backed by a JSON file.

    Discovery results are cached in `_last_discovery` between
    `/terminal/discover` and `/terminal/register` so the frontend
    doesn't have to round-trip the full descriptor — same trick as
    PrinterRegistry.
    """

    def __init__(self, path: Path = DEFAULT_PATH) -> None:
        self.path = path
        self._registrations: Dict[str, TerminalRegistration] = {}
        self._last_discovery: Dict[str, TerminalDescriptor] = {}
        # Where the kind in each cached descriptor came from, as the phrase
        # the log names. A scan fills it with "discovery"; a manual entry
        # carries over whatever the descriptor it merged onto was filed
        # under, because a manual stager files into the same cache and the
        # log would otherwise report a COM port nobody ever scanned as
        # having come from discovery.
        self._descriptor_source: Dict[str, str] = {}
        # Old id the POS may still be holding -> the id we use now.
        # Filled by `load()` when a stored registration predates
        # PET-1304. Lookups accept both so nobody has to re-add a
        # terminal that already works.
        self._legacy_ids: Dict[str, str] = {}
        # Whether the file we read was already UTF-8. A file written by
        # a manager older than PET-1304 is in the station's own code
        # page, and it is rewritten as UTF-8 once — see `_read_text`.
        self._stored_as_utf8 = True
        # Set when terminals.json could not be read nor copied aside:
        # saving then would destroy the only copy of the shop's terminals.
        self._save_refused: Optional[str] = None
        # Entries of terminals.json this version cannot parse. Kept verbatim
        # so every save puts them back, as the printer registry does: an
        # unrelated change must not delete a terminal we could not read.
        self._unreadable: list = []
        # Address -> serial number a scan read there (PET-1759), so a
        # serial-less registration at that address is recognised as a
        # device registered a second time.
        self._serials_seen_at: Dict[str, str] = {}

    # ---------- persistence ----------

    def _read_text(self) -> str:
        """The contents of terminals.json, whichever way it was written.

        `save()` writes UTF-8. Up to v1.0.10 both halves used the
        station's own code page, which round-tripped as long as they
        agreed — and they no longer do. Read as ANSI, a UTF-8 «Каса 1»
        comes back as `РљР°СЃР° 1` on a Ukrainian Windows and the next
        save writes the mojibake back for good; on a Western one the
        same bytes raise, the file reads as no terminals at all, and
        the first registration writes over the shop's others.

        So: UTF-8 first, and only a file that is not valid UTF-8 is
        tried in the station's code page — which is what v1.0.10 wrote.
        Cyrillic in a single-byte code page is valid UTF-8 only by rare
        accident, so the two are practically never confused. Such a file is marked for one
        rewrite, after which it is UTF-8 like every other.
        """
        text, self._stored_as_utf8 = read_station_text(self.path)
        return text

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            entries = parse_device_list(self._read_text(), "terminals")
        except Exception as exc:  # noqa: BLE001
            logger.warning("terminals.json unreadable: %s", exc)
            self._save_refused = keep_unreadable_copy(self.path)
            return
        self._unreadable = []
        for entry in entries:
            try:
                reg = TerminalRegistration.model_validate(entry)
            except Exception as exc:  # noqa: BLE001
                logger.warning("skipping bad terminal registration (kept in the file): %s", exc)
                self._unreadable.append(entry)
                continue
            self._registrations[reg.descriptor.id] = reg
        logger.info("loaded %d registered terminals", len(self._registrations))
        self._index_stored_known_ids()
        try:
            self._index_legacy_network_ids(
                rewrite_file=not self._stored_as_utf8,
            )
        except Exception as exc:  # noqa: BLE001
            # The re-keying rewrites terminals.json, and `load()` runs
            # inside the server's lifespan, before the work journal and
            # the station settings are loaded. A failed write — read-only
            # file, antivirus holding it open, full disk — would stop the
            # manager from starting at all, which is far worse than one
            # terminal keeping its old id for one more run. Both ids
            # resolve in memory either way, and the next start tries the
            # rewrite again.
            logger.warning(
                "%s not rewritten this start (re-keyed ids, UTF-8 "
                "normalisation): %s — what is stored there keeps working, "
                "the rewrite is tried again on a later start",
                self.path, exc,
            )
        try:
            if self._move_posapi_off_the_bridge_port():
                self._backup_once()
                self.save()
        except Exception as exc:  # noqa: BLE001 — same reason as above
            logger.warning(
                "%s not rewritten this start (Printec port move): %s — the "
                "move holds in memory and is written on a later start",
                self.path, exc,
            )

    def _move_posapi_off_the_bridge_port(self) -> bool:
        """Point a Printec terminal saved with the old bridge port at the
        terminal's own port.

        Up to PET-1718 `pumb_pos`, `raif_pos` and `generic_posapi` dialled
        a JSON bridge on 8080; now the adapter speaks to the terminal, which
        listens on `PRINTEC_TCP_PORT`. Left alone, such a registration dials
        8080 and every charge fails as unreachable. The port is part of the
        network id, so a registration stored under the id computed from
        the old port moves to the new one, and the old id keeps resolving
        (a till still holding it is answered). An id we cannot account for
        keeps its id and only gets the port. A terminal already registered
        under the new id is left to the operator: two copies of one device.
        Answers whether anything changed.
        """
        changed = False
        moved: Dict[str, TerminalRegistration] = {}
        rekeyed: list[tuple[TerminalRegistration, str, str]] = []
        for stored_id, reg in self._registrations.items():
            net = reg.descriptor.network
            kind = TerminalKind(getattr(reg.kind, "value", reg.kind))
            if (
                kind not in _KINDS_MOVED_OFF_THE_BRIDGE
                or net is None
                or net.port != _POSAPI_BRIDGE_PORT
            ):
                moved[stored_id] = reg
                continue
            serial = reg.descriptor.serial
            old_port_id = make_network_terminal_id(net.host, net.port, serial)
            new_id = make_network_terminal_id(net.host, PRINTEC_TCP_PORT, serial)
            rekey = stored_id == old_port_id
            if rekey and new_id in self._registrations:
                logger.warning(
                    "terminal %s (%s, %s) stays on the old bridge port: the "
                    "same terminal is already registered on port %s as %s — "
                    "remove the old one from the dashboard",
                    stored_id, kind.value, _address_of(reg), PRINTEC_TCP_PORT, new_id,
                )
                moved[stored_id] = reg
                continue
            reg.descriptor.network = net.model_copy(update={"port": PRINTEC_TCP_PORT})
            changed = True
            if not rekey:
                logger.warning(
                    "terminal %s (%s) moved from port %s to %s, the Printec "
                    "terminal's own port; its id is kept",
                    stored_id, kind.value, _POSAPI_BRIDGE_PORT, PRINTEC_TCP_PORT,
                )
                moved[stored_id] = reg
                continue
            reg.descriptor.id = new_id
            moved[new_id] = reg
            rekeyed.append((reg, stored_id, new_id))
            logger.warning(
                "terminal %s (%s) moved from port %s to %s, the Printec "
                "terminal's own port; new id %s, the old id still resolves",
                stored_id, kind.value, _POSAPI_BRIDGE_PORT, PRINTEC_TCP_PORT, new_id,
            )
        self._registrations = moved
        # After the swap, so the old key no longer counts as a live
        # registration claiming its own aliases.
        for reg, old_id, new_id in rekeyed:
            self._remember_old_id(reg, old_id, new_id)
            for alias, target in list(self._legacy_ids.items()):
                if target == old_id:
                    self._remember_old_id(reg, alias, new_id)
        return changed

    def _index_stored_known_ids(self) -> None:
        """Accept the ids a registration carries from its own past.

        Written down by whoever moved the registration (see
        `known_ids`), because the alias derived below only holds while
        the stored address is still the one the old id was hashed from.
        A live registration key is never shadowed by someone's alias.
        """
        for stored_id, reg in self._registrations.items():
            for old_id in reg.known_ids:
                if old_id == stored_id or old_id in self._registrations:
                    continue
                self._claim_legacy_id(old_id, stored_id)

    def _index_legacy_network_ids(self, rewrite_file: bool = False) -> None:
        """Make a terminal registered by an older manager keep working.

        Before PET-1304 the host address was hashed into the id even
        when the serial was known, so a terminal that already works on a
        shop's till carries an id this code would no longer compute.
        Left alone it would read as a device nobody ever registered, and
        the operator would have to add it again — the exact complaint
        the id change is fixing.

        Two things happen here, for every stored network terminal that
        has a serial:

        * the old host-based id is derived from the registration's own
          address and kept as an alias, so a till that still asks with
          it is answered. It is derived and not stored, so it goes on
          working after this file has been rewritten with the new id;
        * if the stored id IS that old hash, the registration moves to
          the id we compute now, and the file is written once. From then
          on discovery and the file agree, and a DHCP move no longer
          changes anything.

        A stored id we cannot account for is left exactly as it is.

        One physical terminal can be stored two or three times over, once
        per address it has held, and all of those collapse onto one id
        here. They are therefore merged, never overwritten: see
        `_rekey_winner_first` for which one keeps the id,
        `_absorb_losing_registration` for what is carried out of the
        others and `_address_donor` for whose address the survivor ends
        up with. Nothing is dropped without a line in the log.

        `rewrite_file` saves even when no id moved — used to put a file
        written in the station's own code page back as UTF-8, see
        `_read_text`.
        """
        groups: dict[str, list[tuple[int, str, TerminalRegistration]]] = {}
        derived_aliases: list[tuple[str, str]] = []
        # Where each entry sits in the file. The file has no timestamps,
        # so this is the only recency signal there is: see
        # `_address_donor`.
        positions: dict[str, int] = {}
        for position, (stored_id, reg) in enumerate(self._registrations.items()):
            positions[stored_id] = position
            net = reg.descriptor.network
            serial = reg.descriptor.serial
            if net is None or not serial:
                continue
            current_id = make_network_terminal_id(net.host, net.port, serial)
            legacy_id = legacy_network_terminal_id(net.host, net.port, serial)
            if legacy_id != current_id:
                derived_aliases.append((legacy_id, current_id))
            if stored_id == current_id or stored_id != legacy_id:
                continue
            groups.setdefault(current_id, []).append((position, stored_id, reg))
        for legacy_id, current_id in derived_aliases:
            if legacy_id in self._registrations:
                continue
            self._legacy_ids.setdefault(legacy_id, current_id)
        changed = False
        # Sorted so the whole pass is reproducible, not just each group.
        for current_id, group in sorted(groups.items()):
            group.sort(key=lambda item: _rekey_winner_first(item[0], item[2]))
            incumbent = self._registrations.get(current_id)
            candidates = list(group)
            if incumbent is not None:
                # Already stored under the id we compute now: it is the
                # one discovery and this code agree on, so it keeps the
                # id and every legacy copy gives way to it.
                winner = incumbent
                losers = group
                candidates.append(
                    (positions[current_id], current_id, incumbent),
                )
            else:
                _, winner_id, winner = group[0]
                losers = group[1:]
                self._registrations.pop(winner_id, None)
                winner.descriptor.id = current_id
                self._registrations[current_id] = winner
                self._remember_old_id(winner, winner_id, current_id)
                # And every id this registration had already left behind
                # before today. `_index_stored_known_ids` pointed those
                # at the key just popped, `_resolve` takes a single hop,
                # so left alone they answer nothing at all — a till
                # holding one of them would be told the terminal is not
                # registered. The losing copies below get the same
                # treatment; the survivor was the one left out.
                for older in list(winner.known_ids):
                    self._remember_old_id(winner, older, current_id)
                winner.known_ids = [
                    i for i in winner.known_ids if i != current_id
                ]
                logger.info(
                    "terminal %s (s/n %s) re-keyed to %s: the address is no "
                    "longer part of the id, the old id still resolves",
                    winner_id, winner.descriptor.serial, current_id,
                )
            changed = True
            self._carry_newest_address(current_id, winner, candidates)
            for _, loser_id, loser in losers:
                self._registrations.pop(loser_id, None)
                self._remember_old_id(winner, loser_id, current_id)
                for older in loser.known_ids:
                    self._remember_old_id(winner, older, current_id)
                carried, dropped = _absorb_losing_registration(winner, loser)
                logger.warning(
                    "terminal s/n %s was stored twice, as %s (address %s) "
                    "and as %s (address %s) — the same device under two of "
                    "its addresses. %s keeps the registration and answers "
                    "to both ids; carried over from the other: %s; thrown "
                    "away with it: %s",
                    winner.descriptor.serial,
                    current_id, _address_of(winner),
                    loser_id, _address_of(loser),
                    current_id,
                    ", ".join(carried) if carried else "nothing it lacked",
                    ", ".join(dropped) if dropped else "nothing",
                )
        if not (changed or rewrite_file):
            return
        # One copy of the file as the shop had it, before anything in
        # here replaces it.
        self._backup_once()
        # This is the only write `load()` performs, and it can fail for
        # reasons that have nothing to do with us: a read-only file, an
        # antivirus or a backup agent holding terminals.json open on
        # Windows, a full disk. It is guarded by the caller, and it has
        # to stay that way — see the comment there.
        self.save()

    def _carry_newest_address(
        self,
        current_id: str,
        winner: TerminalRegistration,
        candidates: list[tuple[int, str, TerminalRegistration]],
    ) -> None:
        """Give the surviving registration the newest address of the lot.

        Which copy keeps the registration is decided by the operator's
        own work, and that copy can easily be the one sitting at the
        address the terminal has since left. Nothing in the manager
        rewrites a stored address by itself — the adapters read
        `descriptor.network` on every charge and only `register()` ever
        replaces the descriptor — so the survivor would go on dialing a
        dead address, and a terminal that worked before the upgrade
        would stop working.
        """
        _, _, donor = _address_donor(candidates)
        if donor is winner or donor.descriptor.network is None:
            return
        if donor.descriptor.network == winner.descriptor.network:
            return
        was = _address_of(winner)
        winner.descriptor.network = donor.descriptor.network.model_copy()
        winner.descriptor.label = donor.descriptor.label
        logger.warning(
            "terminal %s (s/n %s) keeps the registration but takes the "
            "address of the copy registered after it: %s instead of %s — "
            "the later entry in the file is the one the terminal answered "
            "on last, and nothing else would ever correct this",
            current_id, winner.descriptor.serial, _address_of(winner), was,
        )

    def _backup_once(self) -> None:
        """Keep one copy of terminals.json as the shop had it.

        Both rewrites this file can get on start-up — the re-keyed ids
        and the UTF-8 normalisation — happen unattended, and leave a
        file an older manager reads differently. One copy of the
        original bytes is the difference between a shop that can be put
        back by hand and a shop re-adding every terminal it has. Only
        the first rewrite takes it: a later one would copy the already
        converted file over the original. Failing to take it must not
        cost the rewrite, let alone the start-up.
        """
        backup = self.path.with_suffix(self.path.suffix + ".bak")
        try:
            if backup.exists():
                return
            shutil.copy2(self.path, backup)
            logger.info(
                "%s kept as it was before the manager rewrote it, in %s",
                self.path, backup,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "no backup of %s taken before rewriting it (%s) — the "
                "rewrite goes ahead, there is just nothing to restore from",
                self.path, exc,
            )

    def _remember_old_id(
        self, reg: TerminalRegistration, old_id: str, current_id: str,
    ) -> None:
        """Keep answering to an id this registration has left behind."""
        if not old_id or old_id == current_id:
            return
        if old_id not in reg.known_ids:
            reg.known_ids.append(old_id)
        self._claim_legacy_id(old_id, current_id)

    def _claim_legacy_id(self, old_id: str, current_id: str) -> None:
        """Point an old id at the registration that answers for it.

        Two registrations can claim the same old id — a file edited by
        hand, or one written while a rewrite was interrupted. Whoever
        came first in the file used to win, so the answer depended on
        the order the file happened to be in and nothing said that a
        choice had been made. The lower of the two ids wins instead, so
        every start of every station gives the same answer, and the
        collision is logged: only a re-registration can really settle
        which device that till is holding an id for.

        Overwriting a pointer to an id that is no longer stored is not
        a collision — that is the re-keying moving a whole chain of old
        ids onto the survivor, and it is the point of the exercise.
        """
        held = self._legacy_ids.get(old_id)
        if held is not None and held != current_id and held in self._registrations:
            settled = min(held, current_id)
            logger.warning(
                "old terminal id %s is claimed by two registrations, %s and "
                "%s — it resolves to %s (the lower id, so every start "
                "answers the same); a till holding %s may be talking to the "
                "wrong one, re-register it from the dashboard",
                old_id, held, current_id, settled, old_id,
            )
            self._legacy_ids[old_id] = settled
            return
        self._legacy_ids[old_id] = current_id

    def _resolve(self, terminal_id: str) -> Optional[str]:
        """The id we store this terminal under, accepting an id from
        before the re-keying. None when we know neither."""
        if terminal_id in self._registrations:
            return terminal_id
        current = self._legacy_ids.get(terminal_id)
        if current is not None and current in self._registrations:
            return current
        return None

    def save(self) -> None:
        """Store the registrations held in memory."""
        self._unreadable = self._write(self._registrations)

    def _commit(
        self,
        registrations: Dict[str, TerminalRegistration],
        legacy_ids: Dict[str, str],
    ) -> None:
        """Write `registrations` to disk, and only then make them current.

        A write the disk refuses (full disk, read-only folder, an
        antivirus lock on the rename) leaves memory as it was, so the
        error the route answers is the truth and a restart loses nothing
        the dashboard showed.
        """
        # An unparsed entry replaced by this change is gone for good from
        # here on: an unregister later must not bring it back.
        self._unreadable = self._write(registrations)
        self._registrations = registrations
        self._legacy_ids = legacy_ids

    def _write(self, registrations: Dict[str, TerminalRegistration]) -> list:
        """Replace terminals.json in one step.

        Writing over the file in place truncates it first, so a power cut
        or a kill in the middle left a half-written file behind — and
        that reads as zero registrations on the next start, after which
        the first `register()` writes the shop's only terminal over the
        remains of all of them. The temporary file is in the same folder
        so the rename stays on one filesystem and is therefore atomic.
        Same shape as `station_settings` and `offline_offer` already use.

        The bytes are forced to the disk before the rename, because the
        rename being atomic only says that the file is either the old
        one or the new one — not that the new one has reached the
        platter. Written and renamed inside the cache, a power cut right
        after can leave NTFS holding the new name over a zero-length
        file, which is the very loss the temporary file is here to
        prevent.

        UTF-8 explicitly, and `load()` reads it the same way. Up to
        v1.0.10 both halves used the station's code page; agreeing with
        each other is the whole requirement, and a nickname is Cyrillic
        in every shop we have.
        """
        # Answers the unparsed entries it wrote back, for `_commit` to keep.
        return store_registry(
            self.path, "terminals", registrations, self._unreadable, self._save_refused,
        )

    # ---------- discovery cache ----------

    def remember_descriptors(self, descriptors: list[TerminalDescriptor]) -> None:
        self._last_discovery = {d.id: d for d in descriptors}
        self._descriptor_source = {d.id: _SOURCE_DISCOVERY for d in descriptors}
        self.note_serials_seen(descriptors)

    def note_serials_seen(self, descriptors: list[TerminalDescriptor]) -> None:
        """Remember which serial number answered at which address."""
        for d in descriptors:
            if d.serial and d.network is not None:
                self._serials_seen_at[d.network.host] = d.serial

    def serialless_duplicates(self) -> Dict[str, str]:
        """See `serialless_duplicates`."""
        return serialless_duplicates(
            self.all_registrations(), self._serials_seen_at,
        )

    # ---------- lookups ----------

    def get_registration(self, terminal_id: str) -> TerminalRegistration:
        resolved = self._resolve(terminal_id)
        if resolved is None:
            raise UnknownTerminal(terminal_id)
        return self._registrations[resolved]

    def all_registrations(self) -> list[TerminalRegistration]:
        return list(self._registrations.values())

    def first(self) -> TerminalRegistration | None:
        """Convenience for routes that take terminal_id as optional —
        falls back to the only registered terminal."""
        for reg in self._registrations.values():
            return reg
        return None

    # ---------- mutations ----------

    def _descriptor_on_file(
        self, terminal_id: str,
    ) -> tuple[Optional[TerminalDescriptor], Optional[str]]:
        """What is already known about this id — the descriptor the last
        scan filed for it, else the one kept with its registration — and
        the phrase naming where that descriptor's kind came from.

        Both are richer than anything an operator can type — they come
        from a probe that has spoken a protocol to the device — so a
        manually entered terminal is merged onto them instead of over
        them. The source travels with the descriptor because the merge
        inherits its kind, and a line that reports the wrong source is
        read as "the scan saw this" on a terminal nobody ever scanned.
        """
        known = self._last_discovery.get(terminal_id)
        if known is not None:
            return known, self._descriptor_source.get(terminal_id, _SOURCE_DISCOVERY)
        resolved = self._resolve(terminal_id)
        if resolved is None:
            return None, None
        return (
            self._registrations[resolved].descriptor,
            _SOURCE_PREVIOUS_REGISTRATION,
        )

    def add_manual_descriptor(
        self,
        host: str,
        port: int,
        kind: Optional[TerminalKind] = None,
        label: Optional[str] = None,
    ) -> TerminalDescriptor:
        """Stage a TerminalDescriptor from operator-provided host/port
        without going through `/terminal/discover` — needed when the
        terminal is reachable but on a subnet our scan can't enumerate
        (carrier CGNAT, mobile hotspot with non-standard subnet, VLAN
        across switches). Same shape as discovery — the descriptor goes
        into `_last_discovery` so the existing `register()` path picks
        it up.

        `kind` is what the operator named, and nothing when the operator
        named nothing. Without a serial the id is the address alone, so
        it is the same id the scan files its own descriptor under: a
        typed descriptor written over that one drops the kind the probe
        identified, and every later registration at that id — including
        an `id` + `nickname` one from the till — is then driven by the
        default adapter. So what the operator typed is merged onto what
        is on file: the address, and the kind and label only where they
        were given. The kind left out stays the one on file, and the
        model and the HTTP-or-framed detail of the address stay too.

        Serial is unknown here — the operator types an address, nobody
        has talked to the device yet — so the id can only be the address
        itself, and it does change if the terminal later moves to a new
        IP. That is the same fallback discovery uses when its probe
        could not read a serial; both go through one helper so the two
        paths cannot drift apart. It also means a descriptor on file
        under this id carries no serial of its own to keep."""
        terminal_id = make_network_terminal_id(host, port, None)
        known, known_source = self._descriptor_on_file(terminal_id)
        descriptor = TerminalDescriptor(
            id=terminal_id,
            transport=TerminalTransport.network,
            label=label or self._manual_label(known, kind, host),
            kind=kind if kind is not None else _descriptor_kind(known),
            model=known.model if known is not None else None,
            network=TerminalNetworkAddress(
                host=host,
                port=port,
                use_http=bool(
                    known is not None
                    and known.network is not None
                    and known.network.use_http
                ),
            ),
        )
        self._stage(descriptor, kind, known_source)
        return descriptor

    def add_manual_descriptor_serial(
        self,
        port: str,
        baudrate: int = 115200,
        kind: Optional[TerminalKind] = None,
        label: Optional[str] = None,
    ) -> TerminalDescriptor:
        """Stage a serial/COM terminal (USB terminal on Windows = virtual COM
        port). Same JSON protocol as TCP, driven over the port. Caches into
        `_last_discovery` so the existing `register()` path binds it — mirrors
        add_manual_descriptor for network, down to the merge: a kind the
        operator did not name is taken from what is on file for the port
        rather than replaced by a default."""
        from src.models.terminal import TerminalSerialAddress

        terminal_id = make_terminal_id(TerminalTransport.serial, port, "")
        known, known_source = self._descriptor_on_file(terminal_id)
        descriptor = TerminalDescriptor(
            id=terminal_id,
            transport=TerminalTransport.serial,
            label=label or self._manual_label(known, kind, port),
            kind=kind if kind is not None else _descriptor_kind(known),
            model=known.model if known is not None else None,
            com=TerminalSerialAddress(port=port, baudrate=baudrate),
        )
        self._stage(descriptor, kind, known_source)
        return descriptor

    def _stage(
        self,
        descriptor: TerminalDescriptor,
        named_kind: Optional[TerminalKind],
        known_source: Optional[str],
    ) -> None:
        """Put a manually entered descriptor into the same cache a scan
        fills, so `register()` binds it, and record where its kind came
        from: the operator when they named one, otherwise whatever the
        descriptor it was merged onto was filed under."""
        self._last_discovery[descriptor.id] = descriptor
        self._descriptor_source[descriptor.id] = (
            _SOURCE_MANUAL_ENTRY if named_kind is not None
            else (known_source or _SOURCE_MANUAL_ENTRY)
        )

    @staticmethod
    def _manual_label(
        known: Optional[TerminalDescriptor],
        kind: Optional[TerminalKind],
        address: str,
    ) -> str:
        """Label for a manually entered terminal: the named kind and the
        address, else the label on file, else the address alone. The kind
        is part of the label, so a kind the operator names relabels; a
        kind the operator leaves out keeps the label as it is."""
        if kind is not None:
            return f"{kind.value} @ {address}"
        if known is not None and known.label:
            return known.label
        return f"POS terminal @ {address}"

    def _kind_for_registration(
        self,
        req: TerminalRegistrationRequest,
        descriptor: TerminalDescriptor,
        existing: Optional[TerminalRegistration],
        descriptor_source: str,
    ) -> TerminalKind:
        """Pick the protocol family this registration is driven by.

        `kind` is what `adapter_for` turns into a wire adapter, so a
        wrong one frames every call to the terminal in another bank's
        protocol and the terminal answers nothing: the operator sees
        "unreachable" on a terminal that is on the network and talking.

        Order: the kind the caller named, else the kind the probe wrote
        into the descriptor, else the one this terminal was registered
        under before, else the last resort for the descriptor's
        transport. A caller that names nothing — the POS "Add" button
        sends `id` and `nickname` — therefore gets the probed protocol
        rather than a default. This is the only place the order is
        decided; registration by address and by COM port reach it
        through the descriptor they stage, and the last resort is the
        one step of it the transport answers for, so a kindless
        registration on a COM port lands on the protocol a terminal
        arrives over USB speaking instead of on the network one.

        `descriptor_source` is where the descriptor's own kind came
        from, named in the log as the step that decided.

        A stored kind that disagrees with the descriptor is replaced,
        and the replacement is logged. Both the chosen kind and where it
        came from go to the log at a level production keeps, because
        this is the one decision that makes a live terminal look dead.
        """
        probed = _descriptor_kind(descriptor)
        stored = _kind_enum(existing.kind) if existing is not None else None
        if req.kind is not None:
            kind, source = req.kind, _SOURCE_CALLER
        elif probed is not None:
            kind, source = probed, descriptor_source
        elif stored is not None:
            kind, source = stored, _SOURCE_PREVIOUS_REGISTRATION
        else:
            kind, source = _last_resort_kind(descriptor), _SOURCE_LAST_RESORT
        if probed is not None and kind is not probed:
            # The source is the one the chain above actually used, never a
            # fixed phrase: named in the line, a source that did not decide
            # this registration sends whoever reads the log after the
            # terminal has gone quiet looking in the wrong place.
            logger.warning(
                "terminal %s (%s) is registered as %s although its descriptor "
                "says %s: the kind from %s wins",
                descriptor.id, _descriptor_address(descriptor),
                kind.value, probed.value, source,
            )
        if stored is not None and kind is not stored:
            logger.warning(
                "terminal %s (%s) changes kind: stored as %s, registered now "
                "as %s from %s — the stored kind is replaced",
                descriptor.id, _descriptor_address(descriptor),
                stored.value, kind.value, source,
            )
        logger.info(
            "terminal %s (%s) registered as kind=%s from %s, driven by %s",
            descriptor.id, _descriptor_address(descriptor), kind.value, source,
            _ADAPTER_FOR_KIND.get(kind, SSITerminalAdapter).__name__,
        )
        return kind

    def register(self, req: TerminalRegistrationRequest) -> TerminalRegistration:
        resolved = self._resolve(req.id)
        existing = self._registrations[resolved] if resolved else None
        descriptor = self._last_discovery.get(req.id)
        descriptor_source = self._descriptor_source.get(req.id, _SOURCE_DISCOVERY)
        if descriptor is None and resolved is not None and resolved != req.id:
            # The caller asked with an id this terminal used to have, so
            # the scan filed its fresh descriptor under the id we use
            # now. Without this the stored descriptor is reused and the
            # address just discovered — the whole point of the scan — is
            # thrown away, leaving the adapter aimed at the old one.
            descriptor = self._last_discovery.get(resolved)
            descriptor_source = self._descriptor_source.get(
                resolved, _SOURCE_DISCOVERY,
            )
        if descriptor is None:
            # Allow re-register after a manager restart — operator can
            # then update nickname / default merchant without redoing
            # a full network scan.
            if existing is None:
                raise UnknownTerminal(
                    f"{req.id}: run /terminal/discover first or provide a known id",
                )
            descriptor = existing.descriptor
            descriptor_source = _SOURCE_STORED_DESCRIPTOR
        # Preserve operator-set nicknames across re-registration: if
        # the caller didn't supply a fresh merchants list, keep the
        # one we already had so nicknames don't get wiped.
        merchants = (
            req.merchants
            if req.merchants is not None
            else (existing.merchants if existing else [])
        )
        known_ids = list(existing.known_ids) if existing else []
        registrations = dict(self._registrations)
        legacy_ids = dict(self._legacy_ids)
        if resolved is not None and resolved != descriptor.id:
            # Re-registering moved this terminal to another id: drop the
            # old key instead of leaving a second copy behind, and keep
            # answering to it.
            registrations.pop(resolved, None)
            if resolved not in known_ids:
                known_ids.append(resolved)
            legacy_ids = {
                old: (descriptor.id if new == resolved else new)
                for old, new in legacy_ids.items()
            }
            legacy_ids[resolved] = descriptor.id
        known_ids = [i for i in known_ids if i != descriptor.id]
        reg = TerminalRegistration(
            descriptor=descriptor,
            kind=self._kind_for_registration(
                req, descriptor, existing, descriptor_source,
            ),
            nickname=req.nickname,
            default_merchant_id=req.default_merchant_id,
            default_terminal_id=req.default_terminal_id,
            merchants=merchants,
            known_ids=known_ids,
        )
        if existing is not None:
            # The address list feeds the serial-less duplicate hint, so a
            # hand-made address change must not wipe it.
            reg.previous_hosts = _hosts_left_behind(
                existing.previous_hosts,
                existing.descriptor.network.host
                if existing.descriptor.network else None,
                descriptor.network.host if descriptor.network else None,
            )
            # A re-registration that changes nothing keeps a change not
            # yet acknowledged; one that changes something is added to it.
            reg.registered_again = _merge_registered_again(
                existing.registered_again, _registered_again(existing, reg),
            )
        registrations[descriptor.id] = reg
        self._commit(registrations, legacy_ids)
        return reg

    def acknowledge_registered_again(self, terminal_id: str) -> bool:
        """Clear the kept re-registration change. True when there was one;
        acknowledging when nothing is kept changes nothing."""
        resolved = self._resolve(terminal_id)
        if resolved is None:
            raise UnknownTerminal(terminal_id)
        reg = self._registrations[resolved]
        if reg.registered_again is None:
            logger.info(
                "terminal %s: re-registration acknowledged, nothing was kept",
                resolved,
            )
            return False
        self._commit(
            {**self._registrations, resolved: reg.model_copy(update={"registered_again": None})},
            self._legacy_ids,
        )
        logger.info(
            "terminal %s: re-registration from %s acknowledged and cleared",
            resolved, reg.registered_again.at,
        )
        return True

    def update_merchants(
        self, terminal_id: str, merchants: list[MerchantBinding],
    ) -> TerminalRegistration:
        """Replace the merchant binding list — used by the Settings UI
        after the operator fills in nicknames."""
        resolved = self._resolve(terminal_id)
        if resolved is None:
            raise UnknownTerminal(terminal_id)
        updated = self._registrations[resolved].model_copy(update={"merchants": merchants})
        self._commit(
            {**self._registrations, resolved: updated},
            self._legacy_ids,
        )
        return updated

    def merge_merchant_list(
        self,
        terminal_id: str,
        fresh: list[MerchantBinding],
    ) -> list[MerchantBinding]:
        """Refresh the bank-side merchant list while keeping nicknames.

        Called from `GET /terminal/{id}/merchants` so the SSI roster
        stays current (a new merchant added bank-side appears here)
        but the operator's nicknames survive. Match is by
        merchant_id+terminal_id pair; unmatched stored entries are
        dropped (merchant removed bank-side).

        The lookup goes through `_resolve`, like every other one: asked
        with an id the terminal used to have, a direct dict read found
        nothing, so the merged list was answered to the POS but never
        stored — the refresh was silently thrown away.
        """
        resolved = self._resolve(terminal_id)
        reg = self._registrations[resolved] if resolved else None
        if reg is None:
            logger.info(
                "merchant list of %s refreshed but not stored: no such "
                "terminal registered (discover/register not finished yet)",
                terminal_id,
            )
        nickname_index: dict[tuple[str, str], str] = {}
        if reg is not None:
            for m in reg.merchants:
                key = (m.merchant_id, m.terminal_id or "")
                if m.nickname:
                    nickname_index[key] = m.nickname
        merged: list[MerchantBinding] = []
        for m in fresh:
            key = (m.merchant_id, m.terminal_id or "")
            merged.append(MerchantBinding(
                merchant_id=m.merchant_id,
                terminal_id=m.terminal_id,
                merchant_name=m.merchant_name,
                nickname=nickname_index.get(key) or m.nickname,
            ))
        if reg is not None:
            self._commit(
                {**self._registrations, resolved: reg.model_copy(update={"merchants": merged})},
                self._legacy_ids,
            )
        return merged

    def move_to_address(
        self, terminal_id: str, found: TerminalDescriptor,
    ) -> TerminalRegistration:
        """Point a registration at the address its terminal answers on now.

        PET-1759. `found` is what a sweep read from the same serial number
        on the same port, so the id does not change: only the address, the
        label that names it, and the list of addresses the terminal has
        left. The kind, nickname and merchants stay as the operator left
        them. Written to disk before it is used, like every other change.
        """
        resolved = self._resolve(terminal_id)
        if resolved is None:
            raise UnknownTerminal(terminal_id)
        reg = self._registrations[resolved]
        old_host = reg.descriptor.network.host if reg.descriptor.network else None
        descriptor = reg.descriptor.model_copy(update={
            "network": found.network,
            "label": found.label or reg.descriptor.label,
        })
        moved = reg.model_copy(update={
            "descriptor": descriptor,
            "previous_hosts": _hosts_left_behind(
                reg.previous_hosts, old_host, found.network.host,
            ),
        })
        self._commit({**self._registrations, resolved: moved}, self._legacy_ids)
        self.note_serials_seen([found])
        return moved

    def unregister(self, terminal_id: str) -> None:
        resolved = self._resolve(terminal_id)
        if resolved is None:
            raise UnknownTerminal(terminal_id)
        self._commit(
            {k: v for k, v in self._registrations.items() if k != resolved},
            {old: new for old, new in self._legacy_ids.items() if new != resolved},
        )

    # ---------- adapter access ----------

    def adapter_for(self, terminal_id: str) -> TerminalAdapter:
        """Instantiate the right adapter for a registered terminal.

        Adapters are stateless beyond the registration, so we make a
        fresh instance per call — keeps the hot path simple and avoids
        any held-socket invalidation when terminals reboot / DHCP-shift.
        """
        registration = self.get_registration(terminal_id)
        return self.adapter_class(terminal_id)(registration)

    def adapter_class(self, terminal_id: str) -> Type[TerminalAdapter]:
        """The adapter class a registered terminal is driven by."""
        registration = self.get_registration(terminal_id)
        kind_enum = (
            registration.kind
            if isinstance(registration.kind, TerminalKind)
            else TerminalKind(registration.kind)
        )
        return _ADAPTER_FOR_KIND.get(kind_enum, SSITerminalAdapter)
