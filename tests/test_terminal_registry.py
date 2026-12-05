"""TerminalRegistry persistence + lookup behaviour.

Mirrors the printer-registry tests — registering a discovered
descriptor, reading it back, persistence across instances via the
JSON file, unregister, and the UnknownTerminal error path.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from src.devices import station_text
from src.devices.terminal_registry import TerminalRegistry, UnknownTerminal
from src.models.terminal import (
    MerchantBinding,
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalRegistrationRequest,
    TerminalTransport,
    legacy_network_terminal_id,
    make_network_terminal_id,
)
from src.services.terminals.printec import PrintecPosApiAdapter
from src.services.terminals.privatbank import PrivatBankTerminalAdapter
from src.services.terminals.ssi import SSITerminalAdapter


def _descriptor(host: str = "10.0.0.42", port: int = 3000, sid: str = "abc123") -> TerminalDescriptor:
    return TerminalDescriptor(
        id=sid,
        transport=TerminalTransport.network,
        label=f"Mock @ {host}",
        kind=TerminalKind.mono_pos,
        model="Verifone X990",
        serial="V1E0207420",
        network=TerminalNetworkAddress(host=host, port=port),
    )


def test_register_after_discover_persists_to_disk(tmp_path: Path) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    descriptor = _descriptor()
    registry.remember_descriptors([descriptor])

    reg = registry.register(TerminalRegistrationRequest(
        id=descriptor.id,
        kind=TerminalKind.mono_pos,
        nickname="Бар 1",
        default_merchant_id="000000060007176",
    ))

    assert reg.descriptor.id == descriptor.id
    assert reg.nickname == "Бар 1"
    # File on disk has it too
    raw = json.loads((tmp_path / "terminals.json").read_text())
    assert raw["terminals"][0]["descriptor"]["id"] == descriptor.id
    assert raw["terminals"][0]["default_merchant_id"] == "000000060007176"


def test_register_without_discover_fails(tmp_path: Path) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    with pytest.raises(UnknownTerminal):
        registry.register(TerminalRegistrationRequest(id="never-seen"))


def test_register_picks_up_cached_descriptor_after_reload(tmp_path: Path) -> None:
    """A registered terminal can be re-registered (e.g. to update
    nickname) after a manager restart — no need to redo discovery."""
    path = tmp_path / "terminals.json"
    first = TerminalRegistry(path=path)
    first.remember_descriptors([_descriptor()])
    first.register(TerminalRegistrationRequest(id="abc123", kind=TerminalKind.mono_pos))

    second = TerminalRegistry(path=path)
    second.load()
    reg = second.register(TerminalRegistrationRequest(
        id="abc123",
        kind=TerminalKind.mono_pos,
        nickname="Renamed",
    ))
    assert reg.nickname == "Renamed"


def test_unregister_removes_from_file(tmp_path: Path) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123"))

    registry.unregister("abc123")

    assert registry.all_registrations() == []
    raw = json.loads((tmp_path / "terminals.json").read_text())
    assert raw["terminals"] == []


def test_unregister_unknown_raises(tmp_path: Path) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    with pytest.raises(UnknownTerminal):
        registry.unregister("nope")


def test_load_handles_missing_file(tmp_path: Path) -> None:
    """Fresh install — no terminals.json yet — must not crash."""
    registry = TerminalRegistry(path=tmp_path / "missing.json")
    registry.load()
    assert registry.all_registrations() == []


def test_load_handles_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "terminals.json"
    path.write_text("{ this is not JSON")
    registry = TerminalRegistry(path=path)
    registry.load()
    assert registry.all_registrations() == []  # quietly empty, not crashed


def test_adapter_for_returns_ssi_adapter(tmp_path: Path) -> None:
    """Every TerminalKind we ship today maps to SSITerminalAdapter."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123", kind=TerminalKind.mono_pos))
    adapter = registry.adapter_for("abc123")
    assert isinstance(adapter, SSITerminalAdapter)
    assert adapter.descriptor.id == "abc123"


def test_adapter_for_unknown_id_raises(tmp_path: Path) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    with pytest.raises(UnknownTerminal):
        registry.adapter_for("nope")


def test_update_merchants_replaces_list(tmp_path: Path) -> None:
    """Settings UI sends the full list — registry replaces, doesn't merge."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123"))

    reg = registry.update_merchants("abc123", [
        MerchantBinding(merchant_id="M1", terminal_id="T1", nickname="Бар"),
    ])
    assert len(reg.merchants) == 1
    assert reg.merchants[0].nickname == "Бар"

    # Reload from disk — nicknames persist.
    reload = TerminalRegistry(path=tmp_path / "terminals.json")
    reload.load()
    assert reload.get_registration("abc123").merchants[0].nickname == "Бар"


def test_merge_merchant_list_preserves_nicknames(tmp_path: Path) -> None:
    """Bank-side roster changes; operator-set nicknames stick to their
    merchant_id+terminal_id pair across refreshes."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123"))
    registry.update_merchants("abc123", [
        MerchantBinding(merchant_id="M1", terminal_id="T1", nickname="Бар"),
        MerchantBinding(merchant_id="M2", terminal_id="T1", nickname="Тераса"),
    ])

    # SSI now reports M1 (unchanged) + new M3; M2 is gone.
    merged = registry.merge_merchant_list("abc123", [
        MerchantBinding(merchant_id="M1", terminal_id="T1", merchant_name="ФОП Л"),
        MerchantBinding(merchant_id="M3", terminal_id="T1", merchant_name="ФОП Нове"),
    ])

    by_id = {m.merchant_id: m for m in merged}
    assert by_id["M1"].nickname == "Бар"           # kept
    assert by_id["M1"].merchant_name == "ФОП Л"    # refreshed bank-side name
    assert by_id["M3"].nickname is None             # new — no nickname
    assert "M2" not in by_id                        # removed bank-side


def test_merge_merchant_list_for_unregistered_returns_fresh(tmp_path: Path) -> None:
    """Calling on an unregistered terminal must not raise — returns
    whatever the live SSI list gave us (used during discover/register
    preview flow)."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    fresh = [MerchantBinding(merchant_id="M1", merchant_name="X")]
    out = registry.merge_merchant_list("ghost", fresh)
    assert out == fresh


def test_register_with_initial_merchants(tmp_path: Path) -> None:
    """Single-merchant terminals — UI never shows the editor and just
    pushes the nickname through the initial /register call."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    reg = registry.register(TerminalRegistrationRequest(
        id="abc123",
        merchants=[MerchantBinding(merchant_id="M1", nickname="Каса")],
    ))
    assert reg.merchants[0].nickname == "Каса"


def test_re_register_preserves_merchants_when_omitted(tmp_path: Path) -> None:
    """Re-registering to change nickname/default must not blow away
    the merchant list silently."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(
        id="abc123",
        merchants=[MerchantBinding(merchant_id="M1", nickname="Бар")],
    ))
    reg = registry.register(TerminalRegistrationRequest(
        id="abc123", nickname="Каса 1",  # only changing terminal nickname
    ))
    assert reg.nickname == "Каса 1"
    assert reg.merchants[0].nickname == "Бар"  # untouched


def test_first_returns_only_registered_terminal(tmp_path: Path) -> None:
    """Operators with a single terminal don't need to pass terminal_id
    — the route uses `first()` as a sensible default."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    assert registry.first() is None  # empty
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123"))
    reg = registry.first()
    assert reg is not None
    assert reg.descriptor.id == "abc123"


# ---------------------------------------------------------------------------
# PET-1304 — the id of a network terminal
# ---------------------------------------------------------------------------


def test_one_serial_keeps_one_id_across_a_dhcp_move() -> None:
    """A serial identifies the device, so a new lease must not mint a new
    id — and two devices must never share one."""
    at_first_lease = make_network_terminal_id("192.168.1.100", 3000, "V1E0207420")
    at_second_lease = make_network_terminal_id("192.168.1.109", 3000, "V1E0207420")
    assert at_first_lease == at_second_lease

    other_device = make_network_terminal_id("192.168.1.100", 3000, "V1E0207421")
    assert other_device != at_first_lease


def test_without_a_serial_the_id_still_follows_the_address() -> None:
    """Nothing better exists before a probe reads the serial, so the
    address is the identity there, as it always was."""
    here = make_network_terminal_id("192.168.1.100", 3000, None)
    there = make_network_terminal_id("192.168.1.109", 3000, None)
    assert here != there


def test_terminal_registered_before_the_rekeying_is_still_found(tmp_path: Path) -> None:
    """The upgrade: a terminal added by an older manager is stored under
    the old host-based id. After loading it must answer to that id (the
    till kept it) and to the id discovery computes now, without anyone
    re-adding the terminal."""
    path = tmp_path / "terminals.json"
    host, port, serial = "192.168.1.109", 3000, "V1E0207420"
    legacy_id = legacy_network_terminal_id(host, port, serial)
    current_id = make_network_terminal_id(host, port, serial)
    assert legacy_id != current_id  # otherwise this test proves nothing

    descriptor = _descriptor(host=host, port=port, sid=legacy_id)
    path.write_text(json.dumps({"terminals": [{
        "descriptor": descriptor.model_dump(),
        "kind": "mono_pos",
        "nickname": "Бар 1",
    }]}))

    registry = TerminalRegistry(path=path)
    registry.load()

    assert registry.get_registration(legacy_id).nickname == "Бар 1"
    assert registry.get_registration(current_id).nickname == "Бар 1"
    assert [r.descriptor.id for r in registry.all_registrations()] == [current_id]

    # And after the rewritten file is loaded again — the id the till
    # holds still resolves, because the old id is derived, not stored.
    reloaded = TerminalRegistry(path=path)
    reloaded.load()
    assert reloaded.get_registration(legacy_id).nickname == "Бар 1"
    assert reloaded.get_registration(current_id).nickname == "Бар 1"


# ---------------------------------------------------------------------------
# PET-1304 — collapsing the old ids onto one, without losing a registration
# ---------------------------------------------------------------------------


_SERIAL = "V1E0207420"


def _stored_under_its_legacy_id(host: str, **fields) -> dict:
    """One terminals.json entry as an older manager wrote it: keyed by
    the hash of the address it had at the time."""
    descriptor = _descriptor(
        host=host, sid=legacy_network_terminal_id(host, 3000, _SERIAL),
    )
    entry = {"descriptor": descriptor.model_dump(), "kind": "mono_pos"}
    entry.update(fields)
    return entry


def test_one_terminal_stored_under_two_addresses_loses_nothing(
    tmp_path: Path,
) -> None:
    """The same device is in the file twice, once per address it has
    held, and both collapse onto one id. Overwriting one with the other
    threw away a nickname and merchant bindings nobody could get back."""
    path = tmp_path / "terminals.json"
    path.write_text(json.dumps({"terminals": [
        _stored_under_its_legacy_id(
            "10.0.0.5",
            nickname="Бар 1",
            default_merchant_id="000000060007176",
            merchants=[MerchantBinding(
                merchant_id="60007176", nickname="Каса",
            ).model_dump()],
        ),
        _stored_under_its_legacy_id(
            "10.0.0.9",
            merchants=[MerchantBinding(merchant_id="60007999").model_dump()],
        ),
    ]}))
    first_id = legacy_network_terminal_id("10.0.0.5", 3000, _SERIAL)
    second_id = legacy_network_terminal_id("10.0.0.9", 3000, _SERIAL)
    current_id = make_network_terminal_id("10.0.0.5", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    # One registration left, under the id this code computes now.
    assert [r.descriptor.id for r in registry.all_registrations()] == [current_id]
    # The furnished copy keeps the id — the operator's own work is what
    # cannot be recovered, a stale address is rewritten by the next scan.
    winner = registry.get_registration(current_id)
    assert winner.nickname == "Бар 1"
    assert winner.default_merchant_id == "000000060007176"
    assert winner.descriptor.network.host == "10.0.0.9", (
        "the furnished copy keeps the registration, but the address comes "
        "from the copy registered after it — nothing else corrects it"
    )
    # And the one that gave way is not gone: a till holding either old id
    # is still answered, and the merchant bindings of both are kept.
    assert registry.get_registration(first_id).nickname == "Бар 1"
    assert registry.get_registration(second_id).nickname == "Бар 1"
    assert sorted(m.merchant_id for m in winner.merchants) == [
        "60007176", "60007999",
    ]


def test_a_registration_already_on_the_current_id_is_not_overwritten(
    tmp_path: Path,
) -> None:
    """The worst case of the same collision: one copy is already stored
    under the id we compute now (it has been through this once), and a
    legacy copy of the same device would land on top of it."""
    path = tmp_path / "terminals.json"
    current_id = make_network_terminal_id("10.0.0.9", 3000, _SERIAL)
    already_current = _descriptor(host="10.0.0.9", sid=current_id)
    path.write_text(json.dumps({"terminals": [
        {
            "descriptor": already_current.model_dump(),
            "kind": "mono_pos",
            "nickname": "Бар 1",
            "default_merchant_id": "000000060007176",
        },
        _stored_under_its_legacy_id("10.0.0.5", nickname="Стара адреса"),
    ]}))
    legacy_id = legacy_network_terminal_id("10.0.0.5", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    assert [r.descriptor.id for r in registry.all_registrations()] == [current_id]
    kept = registry.get_registration(current_id)
    assert kept.nickname == "Бар 1"
    assert kept.default_merchant_id == "000000060007176"
    assert registry.get_registration(legacy_id).nickname == "Бар 1"


def test_a_failed_save_during_load_does_not_stop_the_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`load()` runs inside the server's lifespan, and the re-keying
    writes the file. A read-only file or an antivirus holding it open
    must cost the rewrite, not the whole start-up."""
    path = tmp_path / "terminals.json"
    path.write_text(json.dumps({"terminals": [
        _stored_under_its_legacy_id("10.0.0.5", nickname="Бар 1"),
    ]}))
    legacy_id = legacy_network_terminal_id("10.0.0.5", 3000, _SERIAL)
    current_id = make_network_terminal_id("10.0.0.5", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)

    def refuses_to_write() -> None:
        raise PermissionError(path)

    monkeypatch.setattr(registry, "save", refuses_to_write)
    registry.load()

    # Started, and usable by both ids for the whole of this run.
    assert registry.get_registration(legacy_id).nickname == "Бар 1"
    assert registry.get_registration(current_id).nickname == "Бар 1"


def test_the_id_the_pos_holds_survives_an_address_change(tmp_path: Path) -> None:
    """The sequence this ticket exists for. A shop upgrades while the
    terminal is at one address, its lease then moves, and it is
    re-registered at the new one. The id the POS has held all along has
    to keep working after the next restart — the old id derived from the
    stored address stops being derivable the moment that address
    changes."""
    path = tmp_path / "terminals.json"
    path.write_text(json.dumps({"terminals": [
        _stored_under_its_legacy_id("10.0.0.5", nickname="Бар 1"),
    ]}))
    pos_id = legacy_network_terminal_id("10.0.0.5", 3000, _SERIAL)
    current_id = make_network_terminal_id("10.0.0.5", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    # The lease moves; the scan reports the same device at the new
    # address, and the operator re-registers with the id they have.
    registry.remember_descriptors([_descriptor(host="10.0.0.99", sid=current_id)])
    reg = registry.register(TerminalRegistrationRequest(
        id=pos_id, kind=TerminalKind.mono_pos, nickname="Бар 1",
    ))
    assert reg.descriptor.network.host == "10.0.0.99", (
        "re-registering through the old id must take the freshly "
        "discovered address, not the stored one"
    )

    restarted = TerminalRegistry(path=path)
    restarted.load()
    assert restarted.get_registration(pos_id).descriptor.id == current_id
    assert restarted.get_registration(pos_id).descriptor.network.host == "10.0.0.99"


def test_merchant_refresh_through_an_old_id_is_stored(tmp_path: Path) -> None:
    """`GET /terminal/{id}/merchants` refreshes the bank-side roster and
    keeps it. Asked with the id the POS holds, the list was answered but
    never written down, so the registration stayed empty."""
    path = tmp_path / "terminals.json"
    path.write_text(json.dumps({"terminals": [
        _stored_under_its_legacy_id("10.0.0.5", nickname="Бар 1"),
    ]}))
    pos_id = legacy_network_terminal_id("10.0.0.5", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    merged = registry.merge_merchant_list(pos_id, [
        MerchantBinding(merchant_id="60007176", merchant_name="ФОП Один"),
    ])

    assert [m.merchant_id for m in merged] == ["60007176"]
    stored = registry.get_registration(pos_id)
    assert [m.merchant_id for m in stored.merchants] == ["60007176"]
    reloaded = TerminalRegistry(path=path)
    reloaded.load()
    assert [m.merchant_id for m in reloaded.get_registration(pos_id).merchants] == [
        "60007176",
    ]


# ---------------------------------------------------------------------------
# PET-1304 — the file is UTF-8 on both halves
# ---------------------------------------------------------------------------


def test_a_cyrillic_nickname_round_trips_through_save_and_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`save()` writes UTF-8, so `load()` has to read UTF-8 — whatever
    the station's own code page is. Read as ANSI instead, «Каса 1»
    comes back as mojibake on a Ukrainian Windows and the next save
    writes the mojibake back; on a Western one the same bytes raise and
    the file reads as no terminals at all, after which the first
    registration writes over every terminal the shop had."""
    monkeypatch.setattr(
        station_text, "station_encoding", lambda: "cp1251",
    )
    path = tmp_path / "terminals.json"
    registry = TerminalRegistry(path=path)
    descriptor = _descriptor()
    registry.remember_descriptors([descriptor])
    registry.register(TerminalRegistrationRequest(
        id=descriptor.id, kind=TerminalKind.mono_pos, nickname="Каса 1",
    ))

    reloaded = TerminalRegistry(path=path)
    reloaded.load()

    assert reloaded.get_registration(descriptor.id).nickname == "Каса 1"


def test_a_file_written_in_the_stations_code_page_is_still_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upgrade from v1.0.10: that manager wrote the file in the
    station's code page, and it is sitting on the till right now. It
    has to be read, not refused — refusing it reads as zero
    registrations, and the next register() overwrites it — and it is
    put back as UTF-8 so this is the last start that has to guess."""
    monkeypatch.setattr(
        station_text, "station_encoding", lambda: "cp1251",
    )
    path = tmp_path / "terminals.json"
    descriptor = _descriptor()
    path.write_bytes(json.dumps({"terminals": [{
        "descriptor": descriptor.model_dump(),
        "kind": "mono_pos",
        "nickname": "Каса 1",
    }]}, ensure_ascii=False).encode("cp1251"))

    registry = TerminalRegistry(path=path)
    registry.load()

    assert registry.get_registration(descriptor.id).nickname == "Каса 1"
    # Rewritten as UTF-8, so the guessing stops here.
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert rewritten["terminals"][0]["nickname"] == "Каса 1"
    # And the file as the shop had it is kept, in case the code page
    # guessed above was the wrong one.
    assert (tmp_path / "terminals.json.bak").read_bytes().decode("cp1251")


# ---------------------------------------------------------------------------
# PET-1304 — which address the survivor of a merge dials
# ---------------------------------------------------------------------------


def test_the_surviving_registration_carries_the_live_address(
    tmp_path: Path,
) -> None:
    """The operator's typed work decides WHICH registration survives,
    and that can easily be the copy sitting at an address the terminal
    has since left. Nothing in the manager rewrites a stored address,
    so the survivor must come out of the merge holding the newest one
    — the later entry in the file — or a terminal that worked before
    the upgrade starts sending every charge to a dead address."""
    path = tmp_path / "terminals.json"
    path.write_bytes(json.dumps({"terminals": [
        _stored_under_its_legacy_id("10.0.0.1", nickname="Бар"),
        _stored_under_its_legacy_id("10.0.0.2"),
    ]}, ensure_ascii=False).encode("utf-8"))
    current_id = make_network_terminal_id("10.0.0.1", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    winner = registry.get_registration(current_id)
    # The nickname still decides who survives...
    assert winner.nickname == "Бар"
    # ...but not which address that survivor talks to.
    assert winner.descriptor.network.host == "10.0.0.2"


def test_the_winners_own_old_ids_still_resolve_after_a_rekey(
    tmp_path: Path,
) -> None:
    """A registration can already carry ids of its own from an earlier
    move. The re-key points the id it is leaving today at its new key,
    and `_resolve` takes a single hop — so the earlier ones have to be
    re-pointed in the same go, or a till holding one of them is told
    the terminal is not registered."""
    path = tmp_path / "terminals.json"
    path.write_bytes(json.dumps({"terminals": [
        _stored_under_its_legacy_id(
            "10.0.0.5", nickname="Бар 1", known_ids=["an-even-older-id"],
        ),
    ]}, ensure_ascii=False).encode("utf-8"))
    current_id = make_network_terminal_id("10.0.0.5", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    kept = registry.get_registration("an-even-older-id")
    assert kept.descriptor.id == current_id
    assert kept.nickname == "Бар 1"


def _refuse_writes(*args: object, **kwargs: object) -> None:
    """A full disk, a read-only folder, an antivirus lock on the rename."""
    raise OSError("the disk refused the write")


_CHANGES = {
    "register": lambda r, pos_id: r.register(TerminalRegistrationRequest(
        id=pos_id, kind=TerminalKind.mono_pos, nickname="Інша назва",
    )),
    "register_moving_the_id": lambda r, pos_id: (
        r.remember_descriptors([_descriptor(host="10.0.0.99", sid=pos_id)]),
        r.register(TerminalRegistrationRequest(id=pos_id, nickname="Бар 2")),
    ),
    "update_merchants": lambda r, pos_id: r.update_merchants(pos_id, [
        MerchantBinding(merchant_id="M9", terminal_id="T9", nickname="Нова"),
    ]),
    "merge_merchant_list": lambda r, pos_id: r.merge_merchant_list(pos_id, [
        MerchantBinding(merchant_id="M9", terminal_id="T9"),
    ]),
    "unregister": lambda r, pos_id: r.unregister(pos_id),
}


@pytest.mark.parametrize("change", sorted(_CHANGES))
def test_a_change_that_cannot_be_stored_changes_nothing_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """A change the disk refused must not show: the route answers an
    error, and a registry that still showed the change would lose it
    silently on the next restart. The old id the POS holds keeps
    resolving to the same registration too."""
    path = tmp_path / "terminals.json"
    path.write_text(json.dumps({"terminals": [
        _stored_under_its_legacy_id(
            "10.0.0.5", nickname="Бар 1",
            merchants=[{"merchant_id": "M1", "terminal_id": "T1", "nickname": "Бар"}],
        ),
    ]}))
    pos_id = legacy_network_terminal_id("10.0.0.5", 3000, _SERIAL)
    registry = TerminalRegistry(path=path)
    registry.load()
    current_id = registry.get_registration(pos_id).descriptor.id
    before = [r.model_dump() for r in registry.all_registrations()]
    monkeypatch.setattr("src.devices.station_text.os.replace", _refuse_writes)

    with pytest.raises(OSError):
        _CHANGES[change](registry, pos_id)

    assert [r.model_dump() for r in registry.all_registrations()] == before
    assert registry.get_registration(pos_id).descriptor.id == current_id


def _registry_over_a_broken_file(path: Path) -> TerminalRegistry:
    path.write_bytes(b'{"terminals": [ {"nickname": "half')
    registry = TerminalRegistry(path=path)
    registry.load()
    registry.remember_descriptors([_descriptor()])
    return registry


def test_an_unreadable_file_is_kept_aside_before_the_next_save(tmp_path: Path) -> None:
    """The next register() writes only what is in memory; without the copy
    the shop's terminals in the broken file would be gone for good."""
    path = tmp_path / "terminals.json"
    registry = _registry_over_a_broken_file(path)
    broken = path.read_bytes()

    registry.register(TerminalRegistrationRequest(id="abc123"))

    kept = [p.read_bytes() for p in tmp_path.glob("terminals.json.unreadable-*")]
    assert kept == [broken]


def test_an_unreadable_file_that_cannot_be_kept_aside_is_never_written_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.devices.station_text.shutil.copyfile", _refuse_writes)
    path = tmp_path / "terminals.json"
    registry = _registry_over_a_broken_file(path)
    broken = path.read_bytes()

    with pytest.raises(OSError):
        registry.register(TerminalRegistrationRequest(id="abc123"))

    assert path.read_bytes() == broken
    assert registry.all_registrations() == []


def test_an_entry_this_version_cannot_parse_survives_the_next_save(tmp_path: Path) -> None:
    """Skipped on load and missing from memory, such an entry was simply not
    written by the next register() — the shop's terminal deleted by an
    unrelated change."""
    path = tmp_path / "terminals.json"
    unknown = {"descriptor": {"id": "future-1", "kind": "a-bank-from-the-future"}}
    path.write_text(json.dumps({"terminals": [unknown]}), encoding="utf-8")
    registry = TerminalRegistry(path=path)
    registry.load()
    registry.remember_descriptors([_descriptor()])

    registry.register(TerminalRegistrationRequest(id="abc123"))

    stored = json.loads(path.read_text(encoding="utf-8"))["terminals"]
    assert unknown in stored
    assert len(stored) == 2


@pytest.mark.parametrize("contents", [b"[1, 2]", b'"terminals"', b'{"terminals": {"a": 1}}'])
def test_a_file_that_is_not_a_terminal_list_is_treated_as_unreadable(
    tmp_path: Path, contents: bytes,
) -> None:
    """Valid JSON of the wrong shape crashed the manager's start: `load()`
    runs in the lifespan, unguarded. It is an unreadable file like any
    other — copied aside, and the start goes on with no terminals."""
    path = tmp_path / "terminals.json"
    path.write_bytes(contents)
    registry = TerminalRegistry(path=path)

    registry.load()

    assert registry.all_registrations() == []
    kept = [p.read_bytes() for p in tmp_path.glob("terminals.json.unreadable-*")]
    assert kept == [contents]


def test_registering_an_id_kept_unparsed_replaces_that_entry(tmp_path: Path) -> None:
    """The unparsed entry rode along beside the fresh registration of the
    same terminal, and the file then held two entries for one id."""
    path = tmp_path / "terminals.json"
    unparsed = {"descriptor": {"id": "abc123", "kind": "a-bank-from-the-future"}}
    other = {"descriptor": {"id": "future-1", "kind": "a-bank-from-the-future"}}
    path.write_text(json.dumps({"terminals": [unparsed, other]}), encoding="utf-8")
    registry = TerminalRegistry(path=path)
    registry.load()
    registry.remember_descriptors([_descriptor()])

    registry.register(TerminalRegistrationRequest(id="abc123"))
    registry.unregister("abc123")

    stored = json.loads(path.read_text(encoding="utf-8"))["terminals"]
    assert stored == [other]


def test_a_printec_terminal_saved_on_the_old_bridge_port_moves_to_5001(tmp_path: Path) -> None:
    """PET-1718 — PosAPI kinds dialled a JSON bridge on 8080; the Printec
    terminal itself listens on 5001. A saved registration is moved on load,
    and every id the till may hold keeps resolving."""
    path = tmp_path / "terminals.json"

    def entry(host: str, kind: str, sid: str, serial=None, port: int = 8080) -> dict:
        descriptor = _descriptor(host=host, port=port, sid=sid).model_copy(
            update={"kind": kind, "serial": serial},
        )
        return {"descriptor": descriptor.model_dump(), "kind": kind, "nickname": host}

    pumb_old = make_network_terminal_id("10.0.0.7", 8080, None)
    raif_legacy = legacy_network_terminal_id("10.0.0.8", 8080, _SERIAL)
    raif_8080 = make_network_terminal_id("10.0.0.8", 8080, _SERIAL)
    ssi_id = make_network_terminal_id("10.0.0.9", 8080, None)
    path.write_text(json.dumps({"terminals": [
        entry("10.0.0.7", "pumb_pos", pumb_old),
        entry("10.0.0.8", "raif_pos", raif_legacy, serial=_SERIAL),
        entry("10.0.0.9", "generic_ssi", ssi_id),
    ]}))

    first_start = TerminalRegistry(path=path)
    first_start.load()
    # The move is written, not only made in memory on every start.
    stored = json.loads(path.read_text(encoding="utf-8"))["terminals"]
    assert sorted(t["descriptor"]["network"]["port"] for t in stored) == [5001, 5001, 8080]
    next_start = TerminalRegistry(path=path)  # reads back what was written
    next_start.load()

    pumb_new = make_network_terminal_id("10.0.0.7", 5001, None)
    raif_new = make_network_terminal_id("10.0.0.8", 5001, _SERIAL)
    for registry in (first_start, next_start):
        for held, current in [(pumb_old, pumb_new), (raif_legacy, raif_new), (raif_8080, raif_new)]:
            reg = registry.get_registration(held)
            assert (reg.descriptor.id, reg.descriptor.network.port) == (current, 5001), held
        # Not a PosAPI kind: an SSI unit on 8080 is left where it is.
        assert registry.get_registration(ssi_id).descriptor.network.port == 8080


def _printec_descriptor(host: str = "127.0.0.1", port: int = 5001) -> TerminalDescriptor:
    """What discovery files for a Printec terminal: the probe spoke PosAPI
    to it, so the descriptor carries `printec_pos`. No serial is read over
    that protocol, so the id is the address alone."""
    return TerminalDescriptor(
        id=make_network_terminal_id(host, port, None),
        transport=TerminalTransport.network,
        label=f"Printec PosAPI @ {host}",
        kind=TerminalKind.printec_pos,
        network=TerminalNetworkAddress(host=host, port=port),
    )


def test_a_discovered_printec_terminal_is_registered_as_printec(
    tmp_path: Path, caplog,
) -> None:
    """The caller may know nothing but the id — the POS "Add" button sends
    `id` and `nickname`. The kind then comes from the descriptor the probe
    identified, not from a default: registered as SSI, a Printec terminal
    is driven by the SSI adapter and every call to it ends as unreachable.
    """
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    descriptor = _printec_descriptor()
    registry.remember_descriptors([descriptor])

    with caplog.at_level("INFO", logger="src.devices.terminal_registry"):
        reg = registry.register(TerminalRegistrationRequest(id=descriptor.id))

    assert reg.kind == TerminalKind.printec_pos
    assert isinstance(registry.adapter_for(descriptor.id), PrintecPosApiAdapter)
    # The pick is in the log, with the kind and where it came from, at a
    # level production keeps.
    picked = [r for r in caplog.records if "registered as kind=" in r.getMessage()]
    assert len(picked) == 1 and picked[0].levelno >= logging.INFO
    assert "kind=printec_pos" in picked[0].getMessage()
    assert "discovery" in picked[0].getMessage()


def test_a_kind_named_by_the_caller_wins_over_the_probed_one(tmp_path: Path) -> None:
    """A bank whose terminals are normally Printec can have an SSI-firmware
    unit; the operator picks that kind in the dashboard and it must hold."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    descriptor = _printec_descriptor()
    registry.remember_descriptors([descriptor])

    reg = registry.register(TerminalRegistrationRequest(
        id=descriptor.id, kind=TerminalKind.generic_ssi,
    ))

    assert reg.kind == TerminalKind.generic_ssi
    assert isinstance(registry.adapter_for(descriptor.id), SSITerminalAdapter)


def test_a_stored_kind_that_disagrees_with_the_descriptor_is_refreshed(
    tmp_path: Path, caplog,
) -> None:
    """Without a serial the id is the address alone, so a terminal
    registered under one kind and a terminal discovered at that address
    now share an id. Re-registering takes the kind discovery reports and
    says in the log that the stored one was replaced — left in place, the
    disagreement is invisible and the terminal answers nothing."""
    path = tmp_path / "terminals.json"
    descriptor = _printec_descriptor()
    stale = TerminalRegistry(path=path)
    stale.remember_descriptors([descriptor])
    stale.register(TerminalRegistrationRequest(
        id=descriptor.id, kind=TerminalKind.generic_ssi, nickname="Бар",
    ))

    registry = TerminalRegistry(path=path)
    registry.load()
    registry.remember_descriptors([descriptor])
    with caplog.at_level("INFO", logger="src.devices.terminal_registry"):
        reg = registry.register(TerminalRegistrationRequest(id=descriptor.id))

    assert reg.kind == TerminalKind.printec_pos
    assert isinstance(registry.adapter_for(descriptor.id), PrintecPosApiAdapter)
    replaced = [r for r in caplog.records if "changes kind" in r.getMessage()]
    assert len(replaced) == 1 and replaced[0].levelno >= logging.WARNING
    assert "generic_ssi" in replaced[0].getMessage()
    assert "printec_pos" in replaced[0].getMessage()


def test_re_registering_with_no_descriptor_keeps_the_stored_kind(tmp_path: Path) -> None:
    """Re-register after a restart without a fresh scan — renaming the
    terminal must not drop it back to the default kind."""
    path = tmp_path / "terminals.json"
    descriptor = _printec_descriptor()
    first = TerminalRegistry(path=path)
    first.remember_descriptors([descriptor])
    first.register(TerminalRegistrationRequest(id=descriptor.id))

    second = TerminalRegistry(path=path)
    second.load()
    reg = second.register(TerminalRegistrationRequest(
        id=descriptor.id, nickname="Каса 1",
    ))

    assert (reg.kind, reg.nickname) == (TerminalKind.printec_pos, "Каса 1")


def test_a_terminal_entered_by_address_keeps_the_kind_the_scan_identified(
    tmp_path: Path,
) -> None:
    """The operator types the address of a terminal the scan has already
    identified (the scan reached it, the dashboard's "add by address" form
    is the one in front of them, and that form may be sent with no
    protocol). Entered with no protocol named, the registration must still
    be the identified one, and the descriptor staged for that address must
    keep it — the id is the address alone, so the very next registration
    at that id, the till's `id` + `nickname` Add, reads this descriptor."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    discovered = _printec_descriptor()
    registry.remember_descriptors([discovered])

    staged = registry.add_manual_descriptor(host="127.0.0.1", port=5001)
    manual = registry.register(TerminalRegistrationRequest(
        id=staged.id, nickname="Бар",
    ))
    from_the_till = registry.register(TerminalRegistrationRequest(
        id=staged.id, nickname="Бар",
    ))

    assert staged.id == discovered.id
    assert staged.kind == TerminalKind.printec_pos
    assert (manual.kind, from_the_till.kind) == (
        TerminalKind.printec_pos, TerminalKind.printec_pos,
    )
    assert isinstance(registry.adapter_for(staged.id), PrintecPosApiAdapter)


def test_a_kind_named_by_address_wins_and_holds(tmp_path: Path) -> None:
    """Registration by address exists for the terminal the scan cannot
    reach or has read wrong, so a protocol named in that form is the one
    used — and it stays used: the till's next Add must not take the
    terminal back off the named protocol."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_printec_descriptor()])

    staged = registry.add_manual_descriptor(
        host="127.0.0.1", port=5001, kind=TerminalKind.generic_ssi,
    )
    named = registry.register(TerminalRegistrationRequest(
        id=staged.id, kind=TerminalKind.generic_ssi,
    ))
    from_the_till = registry.register(TerminalRegistrationRequest(
        id=staged.id, nickname="Бар",
    ))

    assert (named.kind, from_the_till.kind) == (
        TerminalKind.generic_ssi, TerminalKind.generic_ssi,
    )
    assert isinstance(registry.adapter_for(staged.id), SSITerminalAdapter)


def test_a_com_port_entered_again_keeps_the_kind_it_is_registered_under(
    tmp_path: Path,
) -> None:
    """A COM port is never probed, so what is known about it is what its
    last registration left. Re-entering the port — the operator corrects
    the baud rate or the nickname — with no protocol named must keep that
    kind instead of taking the port back to a default."""
    path = tmp_path / "terminals.json"
    registry = TerminalRegistry(path=path)
    first = registry.add_manual_descriptor_serial(
        port="COM4", kind=TerminalKind.mono_pos,
    )
    registry.register(TerminalRegistrationRequest(
        id=first.id, kind=TerminalKind.mono_pos,
    ))

    # A fresh manager process: the discovery cache is empty, the file is all.
    restarted = TerminalRegistry(path=path)
    restarted.load()
    staged = restarted.add_manual_descriptor_serial(port="COM4", baudrate=9600)
    reg = restarted.register(TerminalRegistrationRequest(
        id=staged.id, nickname="Каса 1",
    ))

    assert staged.kind == TerminalKind.mono_pos
    assert reg.kind == TerminalKind.mono_pos
    assert reg.descriptor.com is not None and reg.descriptor.com.baudrate == 9600


def test_the_log_names_the_source_the_kind_really_came_from(
    tmp_path: Path, caplog,
) -> None:
    """Both lines that report a kind being overridden or replaced name the
    source the chain used. A fixed phrase there sends whoever reads the log
    after a terminal has gone quiet to the wrong place: the caller is asked
    to stop naming a kind it never named."""
    path = tmp_path / "terminals.json"
    descriptor = _printec_descriptor()

    registry = TerminalRegistry(path=path)
    registry.remember_descriptors([descriptor])
    with caplog.at_level("INFO", logger="src.devices.terminal_registry"):
        registry.register(TerminalRegistrationRequest(
            id=descriptor.id, kind=TerminalKind.generic_ssi,
        ))
    overridden = [
        r.getMessage() for r in caplog.records
        if "although its descriptor" in r.getMessage()
    ]
    assert len(overridden) == 1, overridden
    assert "from the caller wins" in overridden[0]

    # Nothing named this time: the kind comes from the descriptor, so the
    # line about the replaced kind must say that and not "the caller".
    caplog.clear()
    restarted = TerminalRegistry(path=path)
    restarted.load()
    restarted.remember_descriptors([descriptor])
    with caplog.at_level("INFO", logger="src.devices.terminal_registry"):
        reg = restarted.register(TerminalRegistrationRequest(
            id=descriptor.id, nickname="Бар",
        ))

    assert reg.kind == TerminalKind.printec_pos
    replaced = [
        r.getMessage() for r in caplog.records if "changes kind" in r.getMessage()
    ]
    assert len(replaced) == 1, replaced
    assert "from discovery" in replaced[0]
    assert "the caller" not in replaced[0]


def test_the_log_does_not_call_a_manual_entry_discovery(
    tmp_path: Path, caplog,
) -> None:
    """A manual stager files its descriptor into the same cache a scan
    fills, so the line that reports the pick must not read that cache as
    proof of a scan: a COM port is never probed, and "from discovery" on
    one sends whoever reads the log after the terminal has gone quiet to
    look for a scan result that cannot exist. Here the kind comes from the
    registration the port already had."""
    path = tmp_path / "terminals.json"
    registry = TerminalRegistry(path=path)
    first = registry.add_manual_descriptor_serial(
        port="COM4", kind=TerminalKind.mono_pos,
    )
    registry.register(TerminalRegistrationRequest(
        id=first.id, kind=TerminalKind.mono_pos,
    ))

    # A fresh manager process: nothing is cached, the file is all there is.
    restarted = TerminalRegistry(path=path)
    restarted.load()
    staged = restarted.add_manual_descriptor_serial(port="COM4", baudrate=9600)
    # `at_level` only lowers the level, it does not drop what was captured
    # before it: the first registration above already said "registered as
    # kind=", and counted in, it makes the line below read as two picks.
    caplog.clear()
    with caplog.at_level("INFO", logger="src.devices.terminal_registry"):
        reg = restarted.register(TerminalRegistrationRequest(
            id=staged.id, nickname="Каса 1",
        ))

    assert reg.kind == TerminalKind.mono_pos
    picked = [
        r.getMessage() for r in caplog.records
        if "registered as kind=" in r.getMessage()
    ]
    assert len(picked) == 1, picked
    assert "kind=mono_pos from the previous registration" in picked[0]
    assert "discovery" not in picked[0]


def test_a_com_port_with_nothing_on_file_is_driven_over_its_own_protocol(
    tmp_path: Path,
) -> None:
    """A COM port nothing is known about is a terminal plugged in over USB,
    and that is a PrivatBank unit: the registry-wide SSI last resort frames
    every call to it in another bank's protocol, and a COM descriptor
    carries no network address, so there is no probe to recover it from —
    the terminal is simply dead. A direct caller sends `port` alone."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")

    staged = registry.add_manual_descriptor_serial(port="COM9")
    reg = registry.register(TerminalRegistrationRequest(id=staged.id))

    assert staged.kind is None
    assert reg.kind == TerminalKind.privat_pos
    assert isinstance(registry.adapter_for(staged.id), PrivatBankTerminalAdapter)


def test_a_kind_on_file_for_a_com_port_beats_its_last_resort(
    tmp_path: Path,
) -> None:
    """The last resort is the last step of the chain, not a default that
    shadows the steps before it: a port registered as SSI and re-entered
    with no protocol named — the operator corrects the baud rate — stays
    SSI rather than going to the protocol a kindless port falls back to."""
    path = tmp_path / "terminals.json"
    registry = TerminalRegistry(path=path)
    first = registry.add_manual_descriptor_serial(
        port="COM9", kind=TerminalKind.generic_ssi,
    )
    registry.register(TerminalRegistrationRequest(
        id=first.id, kind=TerminalKind.generic_ssi,
    ))

    restarted = TerminalRegistry(path=path)
    restarted.load()
    staged = restarted.add_manual_descriptor_serial(port="COM9", baudrate=9600)
    reg = restarted.register(TerminalRegistrationRequest(id=staged.id))

    assert reg.kind == TerminalKind.generic_ssi
    assert isinstance(restarted.adapter_for(staged.id), SSITerminalAdapter)


def test_a_manual_entry_keeps_what_only_a_probe_could_read(
    tmp_path: Path,
) -> None:
    """The operator types an address and nothing else. The model and the
    plain-JSON-over-HTTP detail of that address are read by a probe, never
    typed, and the label on file was written from the model, so a typed
    descriptor that replaced them would lose all three at the one id the
    till's later Add reads back."""
    host, port = "127.0.0.1", 5001
    probed = TerminalDescriptor(
        id=make_network_terminal_id(host, port, None),
        transport=TerminalTransport.network,
        label="Printec PosAPI (P400) @ 127.0.0.1",
        kind=TerminalKind.printec_pos,
        model="P400",
        network=TerminalNetworkAddress(host=host, port=port, use_http=True),
    )
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([probed])

    staged = registry.add_manual_descriptor(host=host, port=port)
    reg = registry.register(TerminalRegistrationRequest(id=staged.id))

    assert staged.model == "P400"
    assert staged.label == "Printec PosAPI (P400) @ 127.0.0.1"
    assert staged.network is not None and staged.network.use_http is True
    assert reg.descriptor.model == "P400"
    assert reg.descriptor.network is not None
    assert reg.descriptor.network.use_http is True


# ---------- a terminal found at a new address (PET-1759) ----------


def _registered_with_serial(registry: TerminalRegistry, host: str) -> str:
    serial = "VG20014861"
    descriptor = _descriptor(host=host).model_copy(update={
        "id": make_network_terminal_id(host, 3000, serial), "serial": serial,
    })
    registry.remember_descriptors([descriptor])
    registry.register(TerminalRegistrationRequest(
        id=descriptor.id, nickname="Каса 1", default_merchant_id="M1",
        merchants=[MerchantBinding(merchant_id="M1", nickname="Бар")],
    ))
    return descriptor.id


def test_a_moved_terminal_keeps_its_id_and_operator_work_and_remembers_the_old_address(
    tmp_path: Path,
) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    terminal_id = _registered_with_serial(registry, "10.198.140.214")
    found = _descriptor(host="10.144.171.214").model_copy(update={
        "id": terminal_id, "serial": "VG20014861",
    })

    registry.move_to_address(terminal_id, found)

    reloaded = TerminalRegistry(path=tmp_path / "terminals.json")
    reloaded.load()
    reg = reloaded.get_registration(terminal_id)
    assert reg.descriptor.id == terminal_id
    assert reg.descriptor.network.host == "10.144.171.214"
    assert reg.previous_hosts == ["10.198.140.214"]
    assert (reg.nickname, reg.default_merchant_id) == ("Каса 1", "M1")
    assert reg.merchants[0].nickname == "Бар"
    assert reg.kind == TerminalKind.mono_pos


def test_a_serialless_registration_of_a_device_registered_with_its_serial_is_named(
    tmp_path: Path,
) -> None:
    """Three ways the same device shows: at the address the serial
    registration has now, at one it has left (kept across a restart), at
    one where a scan read its serial. A serial-less registration anywhere
    else is its own device, and a terminal registered with a serial of its
    own is never a copy, even at an address it shares with another one."""
    first_run = TerminalRegistry(path=tmp_path / "terminals.json")
    terminal_id = _registered_with_serial(first_run, "10.117.38.214")
    first_run.move_to_address(terminal_id, _descriptor(host="10.198.140.214").model_copy(
        update={"id": terminal_id, "serial": "VG20014861"},
    ))
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.load()
    # Two terminals behind one bridge: one address, a serial each.
    bridged = [
        _descriptor(host="10.0.0.8", port=port).model_copy(update={
            "id": make_network_terminal_id("10.0.0.8", port, serial),
            "serial": serial,
        })
        for port, serial in ((8888, "BRIDGED-1"), (7777, "BRIDGED-2"))
    ]
    registry.remember_descriptors(bridged)
    for descriptor in bridged:
        registry.register(TerminalRegistrationRequest(id=descriptor.id))
    registry.note_serials_seen([_descriptor(host="10.0.0.9").model_copy(
        update={"serial": "VG20014861"},
    )])
    manual = {
        host: registry.add_manual_descriptor(host, 2000, TerminalKind.privat_pos).id
        for host in ("10.198.140.214", "10.117.38.214", "10.0.0.9", "10.0.0.50")
    }
    for staged in manual.values():
        registry.register(TerminalRegistrationRequest(id=staged))

    duplicates = registry.serialless_duplicates()

    assert duplicates == {
        manual["10.198.140.214"]: terminal_id,
        manual["10.117.38.214"]: terminal_id,
        manual["10.0.0.9"]: terminal_id,
    }


def test_a_terminal_registered_again_elsewhere_is_said_at_warn(tmp_path: Path, caplog) -> None:
    """A registration pointed at another protocol or merchant changes where
    card money goes; repeating the same registration (the till's Add on
    every start) is not worth a warning."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    staged = registry.add_manual_descriptor(host="192.168.1.50", port=3000)
    registry.register(TerminalRegistrationRequest(id=staged.id, kind=TerminalKind.mono_pos))
    caplog.clear()

    registry.register(TerminalRegistrationRequest(id=staged.id, kind=TerminalKind.mono_pos))
    assert not [r for r in caplog.records if r.levelname == "WARNING"]

    registry.register(TerminalRegistrationRequest(
        id=staged.id, kind=TerminalKind.mono_pos, default_merchant_id="M2",
    ))
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "default merchant None -> 'M2'" in warnings[0]


def test_registering_again_where_payments_go_differently_is_kept(tmp_path: Path) -> None:
    """A manual re-registration with a new address and default merchant is
    kept on the registration, on disk too, until acknowledged."""
    path = tmp_path / "terminals.json"
    registry = TerminalRegistry(path=path)
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(
        id="abc123", kind=TerminalKind.mono_pos, default_merchant_id="M1",
    ))
    registry.remember_descriptors([_descriptor(host="10.0.0.77")])

    reg = registry.register(TerminalRegistrationRequest(
        id="abc123", kind=TerminalKind.mono_pos, default_merchant_id="M2",
    ))

    stored = json.loads(path.read_text())["terminals"][0]["registered_again"]
    assert stored["changes"] == [
        {"field": "address", "from": "10.0.0.42:3000", "to": "10.0.0.77:3000"},
        {"field": "default_merchant_id", "from": "M1", "to": "M2"},
    ]
    assert stored["at"]
    reloaded = TerminalRegistry(path=path)
    reloaded.load()
    assert reloaded.get_registration("abc123").registered_again == reg.registered_again


def test_registering_again_with_nothing_changed_keeps_what_was_kept(tmp_path: Path) -> None:
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    request = TerminalRegistrationRequest(
        id="abc123", kind=TerminalKind.mono_pos, default_merchant_id="M1",
    )
    assert registry.register(request).registered_again is None
    assert registry.register(request).registered_again is None

    changed = registry.register(request.model_copy(update={"default_merchant_id": "M2"}))
    again = registry.register(request.model_copy(update={"default_merchant_id": "M2"}))
    assert again.registered_again == changed.registered_again is not None


def test_acknowledging_clears_the_kept_change_once(tmp_path: Path) -> None:
    path = tmp_path / "terminals.json"
    registry = TerminalRegistry(path=path)
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123", default_merchant_id="M1"))
    registry.register(TerminalRegistrationRequest(id="abc123", default_merchant_id="M2"))

    assert registry.acknowledge_registered_again("abc123") is True
    assert registry.acknowledge_registered_again("abc123") is False
    assert json.loads(path.read_text())["terminals"][0]["registered_again"] is None
    with pytest.raises(UnknownTerminal):
        registry.acknowledge_registered_again("nobody")


def test_a_second_change_before_acknowledging_is_added_not_replaced(tmp_path: Path) -> None:
    """A -> B then B -> C reads A -> C, so the first move stays visible;
    a field back where it started stays listed."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123", default_merchant_id="M1"))
    registry.remember_descriptors([_descriptor(host="10.0.0.77")])
    registry.register(TerminalRegistrationRequest(id="abc123", default_merchant_id="M2"))
    registry.remember_descriptors([_descriptor(host="10.0.0.99")])

    reg = registry.register(TerminalRegistrationRequest(id="abc123", default_merchant_id="M1"))

    assert [c.model_dump(by_alias=True) for c in reg.registered_again.changes] == [
        {"field": "address", "from": "10.0.0.42:3000", "to": "10.0.0.99:3000"},
        {"field": "default_merchant_id", "from": "M1", "to": "M1"},
    ]


def test_an_address_changed_and_changed_back_before_acknowledging_stays_noted(
    tmp_path: Path,
) -> None:
    """A -> B -> A: card payments went to B for a while, so the note stays
    until acknowledged instead of disappearing."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    registry.remember_descriptors([_descriptor()])
    registry.register(TerminalRegistrationRequest(id="abc123"))
    registry.remember_descriptors([_descriptor(host="10.0.0.77")])
    registry.register(TerminalRegistrationRequest(id="abc123"))
    registry.remember_descriptors([_descriptor()])

    reg = registry.register(TerminalRegistrationRequest(id="abc123"))

    assert reg.registered_again is not None
    assert [c.model_dump(by_alias=True) for c in reg.registered_again.changes] == [
        {"field": "address", "from": "10.0.0.42:3000", "to": "10.0.0.42:3000"},
    ]


def test_an_unacknowledged_change_on_the_losing_duplicate_is_kept_at_load(
    tmp_path: Path,
) -> None:
    path = tmp_path / "terminals.json"
    first = {"at": "2026-12-01T10:00:00+00:00", "changes": [
        {"field": "address", "from": "10.0.0.9:3000", "to": "10.0.0.1:3000"},
        {"field": "default_merchant_id", "from": "M0", "to": "M1"},
    ]}
    second = {"at": "2026-12-02T10:00:00+00:00", "changes": [
        {"field": "address", "from": "10.0.0.1:3000", "to": "10.0.0.2:3000"},
    ]}
    path.write_text(json.dumps({"terminals": [
        _stored_under_its_legacy_id("10.0.0.1", nickname="Бар", registered_again=second),
        _stored_under_its_legacy_id("10.0.0.2", registered_again=first),
    ]}, ensure_ascii=False), encoding="utf-8")
    current_id = make_network_terminal_id("10.0.0.1", 3000, _SERIAL)

    registry = TerminalRegistry(path=path)
    registry.load()

    kept = registry.get_registration(current_id).registered_again
    assert kept.at == second["at"]
    assert [c.model_dump(by_alias=True) for c in kept.changes] == [
        {"field": "address", "from": "10.0.0.9:3000", "to": "10.0.0.2:3000"},
        {"field": "default_merchant_id", "from": "M0", "to": "M1"},
    ]


def test_registering_at_a_new_address_by_hand_keeps_the_addresses_left(
    tmp_path: Path,
) -> None:
    """The serial-less duplicate hint reads `previous_hosts`, so a manual
    re-registration elsewhere adds the old address instead of wiping it."""
    registry = TerminalRegistry(path=tmp_path / "terminals.json")
    terminal_id = _registered_with_serial(registry, "10.0.0.1")
    registry.move_to_address(terminal_id, _descriptor(host="10.0.0.2").model_copy(
        update={"id": terminal_id, "serial": "VG20014861"},
    ))
    registry.remember_descriptors([_descriptor(host="10.0.0.3").model_copy(
        update={"id": terminal_id, "serial": "VG20014861"},
    )])

    reg = registry.register(TerminalRegistrationRequest(id=terminal_id))

    assert reg.previous_hosts == ["10.0.0.1", "10.0.0.2"]
