"""PrinterRegistry persistence — PET-1304.

Only what this ticket is about: the shop's printers survive a save
that does not finish, and a Cyrillic nickname comes back the way the
operator typed it. The rest of the registry's behaviour is covered by
`test_discover_and_register.py` and `test_tspl_receipt.py`.
"""

from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.devices import station_text
from src.devices.registry import PrinterRegistry
from src.models.printer import PrinterKind, RegistrationRequest
from src.server import create_app


def _registry_with_one_printer(path: Path, nickname: str = "Bar") -> PrinterRegistry:
    registry = PrinterRegistry(path=path)
    descriptor = registry.add_manual_descriptor(host="10.0.0.12", port=9100)
    registry.register(RegistrationRequest(
        id=descriptor.id, kind=PrinterKind.receipt, nickname=nickname,
    ))
    return registry


class _DiesMidWrite:
    """A handle that takes the first few characters and then the power
    goes — the kill, the crash and the power cut this ticket is about,
    all of which land between the truncation and the last byte."""

    def __init__(self, handle: object) -> None:
        self._handle = handle

    def write(self, text: str) -> int:
        self._handle.write(text[:8])
        self._handle.flush()
        raise OSError("the power went out mid-write")

    def __enter__(self) -> "_DiesMidWrite":
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def __getattr__(self, name: str) -> object:
        return getattr(self._handle, name)


def _break_writes_under(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Every file opened for writing in `folder` dies half-done.

    Both seams are patched, because both are a way to write this file:
    `io.open` is what `Path.write_text` goes through, `builtins.open`
    is the bare `open()` in `save()`. Patching only the one `save()`
    happens to use today would let a return to writing the file in
    place pass this test.
    """
    for module, real in ((io, io.open), (builtins, builtins.open)):
        def opener(file, mode="r", *args, _real=real, **kwargs):  # type: ignore[no-untyped-def]
            handle = _real(file, mode, *args, **kwargs)
            if "w" in mode and isinstance(file, (str, bytes, os.PathLike)):
                if Path(os.fsdecode(file)).parent == folder:
                    return _DiesMidWrite(handle)
            return handle

        monkeypatch.setattr(module, "open", opener)


def test_a_save_that_dies_mid_write_leaves_every_printer_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loss this ticket exists for. printers.json used to be
    truncated and then written, so a kill in between left a stub —
    which reads as no printers at all, and the first register() after
    that writes the one new printer over the remains of the shop's
    others."""
    path = tmp_path / "printers.json"
    registry = _registry_with_one_printer(path)
    stored_before = path.read_bytes()
    assert stored_before, "nothing was stored to begin with"

    _break_writes_under(monkeypatch, tmp_path)
    with pytest.raises(OSError):
        registry.save()
    monkeypatch.undo()

    assert path.read_bytes() == stored_before, "the stored file was touched"
    reloaded = PrinterRegistry(path=path)
    reloaded.load()
    assert len(reloaded.all_registrations()) == 1


def _default_text_encoding(monkeypatch: pytest.MonkeyPatch, encoding: str) -> None:
    """Text files opened without an encoding use `encoding` — the ANSI
    code page a Windows station hands Python. Both seams are patched for
    the reason given in `_break_writes_under`."""
    for module, real in ((io, io.open), (builtins, builtins.open)):
        def opener(file, mode="r", *args, _real=real, **kwargs):  # type: ignore[no-untyped-def]
            if "b" not in mode and not args and "encoding" not in kwargs:
                kwargs["encoding"] = encoding
            return _real(file, mode, *args, **kwargs)

        monkeypatch.setattr(module, "open", opener)


def test_a_cyrillic_nickname_is_stored_on_a_western_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a station whose code page is cp1252 a Cyrillic nickname cannot
    be written in that code page. The registration was already changed
    in memory, so the manager answered 500 while its own list showed the
    change: the till never re-read the table, and the printer was gone
    again after the manager restarted."""
    _default_text_encoding(monkeypatch, "cp1252")
    path = tmp_path / "printers.json"
    _registry_with_one_printer(path, nickname="Принтер чеків")

    reloaded = PrinterRegistry(path=path)
    reloaded.load()

    assert [r.nickname for r in reloaded.all_registrations()] == ["Принтер чеків"]


def test_a_file_written_in_the_stations_code_page_is_still_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Up to this version printers.json was written in the station's
    code page. Such a file is on the tills now and has to be read, not
    refused: refused, it counts as no printers and the next register()
    writes over the shop's others."""
    monkeypatch.setattr(station_text, "station_encoding", lambda: "cp1251")
    path = tmp_path / "printers.json"
    registry = _registry_with_one_printer(path, nickname="Бар")
    entry = registry.all_registrations()[0].model_dump(mode="json")
    entry["nickname"] = "Бар «Чорна кава»"
    path.write_bytes(
        json.dumps({"printers": [entry]}, ensure_ascii=False).encode("cp1251")
    )

    reloaded = PrinterRegistry(path=path)
    reloaded.load()

    assert [r.nickname for r in reloaded.all_registrations()] == ["Бар «Чорна кава»"]


def test_a_cyrillic_nickname_round_trips_through_save_and_load(
    tmp_path: Path,
) -> None:
    """`save()` writes UTF-8 and `load()` reads UTF-8 first, so the
    nickname comes back the way the operator typed it."""
    path = tmp_path / "printers.json"
    _registry_with_one_printer(path, nickname="Бар «Чорна кава»")

    reloaded = PrinterRegistry(path=path)
    reloaded.load()

    assert len(reloaded.all_registrations()) == 1
    assert reloaded.all_registrations()[0].nickname == "Бар «Чорна кава»"
    assert "Бар «Чорна кава»" in path.read_bytes().decode("utf-8")


def _saves_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every write of the registry file fails before it reaches the disk:
    a full disk, a read-only folder, an antivirus lock on the rename."""
    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("the disk refused the write")

    monkeypatch.setattr(os, "replace", refuse)


def test_a_register_that_cannot_be_stored_changes_nothing_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change the disk refused must not show in the list: the manager
    answers an error, and a list that still showed the change would lose
    it silently on the next restart."""
    registry = _registry_with_one_printer(tmp_path / "printers.json")
    before = [r.model_dump() for r in registry.all_registrations()]
    second = registry.add_manual_descriptor(host="10.0.0.13", port=9100)
    first_id = registry.all_registrations()[0].descriptor.id
    _saves_fail(monkeypatch)

    with pytest.raises(OSError):
        registry.register(RegistrationRequest(
            id=second.id, kind=PrinterKind.label, nickname="Етикетки",
            paper_width=58, label_height=40,
        ))
    with pytest.raises(OSError):
        registry.register(RegistrationRequest(
            id=first_id, kind=PrinterKind.label, nickname="Інша роль",
            paper_width=58, label_height=40,
        ))

    assert [r.model_dump() for r in registry.all_registrations()] == before


def test_an_unregister_that_cannot_be_stored_keeps_the_printer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _registry_with_one_printer(tmp_path / "printers.json")
    printer_id = registry.all_registrations()[0].descriptor.id
    _saves_fail(monkeypatch)

    with pytest.raises(OSError):
        registry.unregister(printer_id)

    assert [r.descriptor.id for r in registry.all_registrations()] == [printer_id]


def test_a_file_with_a_byte_order_mark_is_read(tmp_path: Path) -> None:
    """Notepad saves UTF-8 with a byte order mark. Refused, the file
    counts as no printers and the next register() writes over them."""
    path = tmp_path / "printers.json"
    _registry_with_one_printer(path, nickname="Бар")
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())

    reloaded = PrinterRegistry(path=path)
    reloaded.load()

    assert [r.nickname for r in reloaded.all_registrations()] == ["Бар"]


def test_an_unreadable_file_is_kept_aside_before_the_next_save(
    tmp_path: Path,
) -> None:
    """A file this version cannot read is copied aside on load, so the
    next register(), which writes only what is in memory, does not
    destroy the shop's printers for good."""
    path = tmp_path / "printers.json"
    broken = b'{"printers": [ {"nickname": "half'
    path.write_bytes(broken)
    registry = PrinterRegistry(path=path)
    registry.load()
    descriptor = registry.add_manual_descriptor(host="10.0.0.12", port=9100)
    registry.register(RegistrationRequest(
        id=descriptor.id, kind=PrinterKind.receipt, nickname="Bar",
    ))

    kept = [p.read_bytes() for p in tmp_path.glob("printers.json.unreadable-*")]
    assert kept == [broken]


def test_an_unreadable_file_that_cannot_be_kept_aside_is_never_written_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "printers.json"
    broken = b'{"printers": [ {"nickname": "half'
    path.write_bytes(broken)

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("the folder is read-only")

    monkeypatch.setattr("src.devices.station_text.shutil.copyfile", refuse)
    registry = PrinterRegistry(path=path)
    registry.load()
    descriptor = registry.add_manual_descriptor(host="10.0.0.12", port=9100)

    with pytest.raises(OSError):
        registry.register(RegistrationRequest(
            id=descriptor.id, kind=PrinterKind.receipt, nickname="Bar",
        ))

    assert path.read_bytes() == broken
    assert registry.all_registrations() == []


def test_a_file_that_is_not_a_printer_list_is_treated_as_unreadable(tmp_path: Path) -> None:
    """Valid JSON of the wrong shape crashed the manager's start."""
    path = tmp_path / "printers.json"
    path.write_bytes(b"[1, 2]")
    registry = PrinterRegistry(path=path)

    registry.load()

    assert registry.all_registrations() == []
    assert [p.read_bytes() for p in tmp_path.glob("printers.json.unreadable-*")] == [b"[1, 2]"]


def test_registering_a_printer_kept_unparsed_replaces_that_entry(tmp_path: Path) -> None:
    path = tmp_path / "printers.json"
    probe = PrinterRegistry(path=tmp_path / "probe.json")
    printer_id = probe.add_manual_descriptor(host="10.0.0.12", port=9100).id
    unparsed = {"descriptor": {"id": printer_id}, "kind": "a-role-from-the-future"}
    other = {"descriptor": {"id": "future-1"}, "kind": "a-role-from-the-future"}
    path.write_text(json.dumps({"printers": [unparsed, other]}), encoding="utf-8")
    registry = PrinterRegistry(path=path)
    registry.load()

    _register_bar(registry)
    registry.unregister(printer_id)

    assert json.loads(path.read_text(encoding="utf-8"))["printers"] == [other]


def _register_bar(registry: PrinterRegistry) -> None:
    descriptor = registry.add_manual_descriptor(host="10.0.0.12", port=9100)
    registry.register(RegistrationRequest(
        id=descriptor.id, kind=PrinterKind.receipt, nickname="Bar",
    ))


def test_an_unchanged_unreadable_file_is_kept_aside_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every start of a manager over the same broken file added one more copy."""
    stamps = iter(["20261126-120000", "20261126-120500"])
    monkeypatch.setattr("src.devices.station_text.time.strftime", lambda _fmt: next(stamps))
    path = tmp_path / "printers.json"
    path.write_bytes(b'{"printers": [')

    PrinterRegistry(path=path).load()
    PrinterRegistry(path=path).load()

    assert len(list(tmp_path.glob("printers.json.unreadable-*"))) == 1


def test_two_unreadable_files_within_one_second_are_both_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy is named by the second; the second copy in that second
    overwrote the first."""
    monkeypatch.setattr("src.devices.station_text.time.strftime", lambda _fmt: "20261126-120000")
    path = tmp_path / "printers.json"
    path.write_bytes(b'{"printers": [')
    PrinterRegistry(path=path).load()
    path.write_bytes(b'{"printers": [{')
    PrinterRegistry(path=path).load()

    kept = sorted(p.read_bytes() for p in tmp_path.glob("printers.json.unreadable-*"))
    assert kept == [b'{"printers": [', b'{"printers": [{']


def _released_entry(printer_id: str, host: str, **settings: object) -> dict:
    """One printers.json entry exactly as the released 2.0.0 wrote it: every
    PrinterRegistration field of that version, nothing added since."""
    entry = {
        "descriptor": {
            "id": printer_id, "transport": "network", "label": f"Printer {host}",
            "manufacturer": None, "product": None, "usb": None,
            "network": {"host": host, "port": 9100}, "bluetooth": None, "windows": None,
        },
        "kind": "receipt", "nickname": None, "paper_width": 58,
        "render_mode": "bitmap", "code_page": None, "drawer_pin": 0,
        "protocol": "escpos", "protocol_source": "default",
        "label_height": 40, "label_gap": 2.25,
        "head_dots": None, "head_dots_per_mm": None,
    }
    entry.update(settings)
    return entry


RELEASED_PRINTERS = [
    _released_entry("aaaaaaaaaa58", "10.0.0.58", nickname="Каса 58", paper_width=58, drawer_pin=1),
    _released_entry("aaaaaaaaaa80", "10.0.0.80", kind="kitchen", nickname="Кухня", paper_width=80,
                    render_mode="native", code_page="CP866", drawer_pin=None),
    _released_entry("aaaaaaaaaa76", "10.0.0.76", nickname="Бар", paper_width=76),
    _released_entry("aaaaaaaazpl1", "10.0.0.91", kind="label", nickname="Етикетки ZPL",
                    paper_width=58, label_height=30, label_gap=3.0, protocol="zpl",
                    protocol_source="printer-reply", head_dots=448, head_dots_per_mm=8),
    _released_entry("aaaaaaaatspl", "10.0.0.92", kind="label", nickname="Етикетки TSPL",
                    paper_width=40, label_height=25, protocol="tspl", protocol_source="operator"),
    _released_entry("aaaaaafiscal", "10.0.0.93", kind="fiscal_it", nickname="Фіскальний"),
]


RELEASED_BY_ID = {entry["descriptor"]["id"]: entry for entry in RELEASED_PRINTERS}


def _stored_settings(registration: object) -> dict:
    """The stored values of every field the released entry with the same id
    carries, so a field only one released entry has is compared as well."""
    stored = registration.model_dump(mode="json") if hasattr(registration, "model_dump") else registration
    return {name: stored[name] for name in RELEASED_BY_ID[stored["descriptor"]["id"]]}


def test_a_printer_list_from_the_released_version_keeps_every_setting(tmp_path: Path) -> None:
    """Updating to this version must not change any printer the shop set up
    on 2.0.0: receipt rolls of 58, 80 and a width in between, Zebra and TSPL
    label printers with their head, and the fiscal printer."""
    path = tmp_path / "printers.json"
    path.write_text(json.dumps({"printers": RELEASED_PRINTERS}), encoding="utf-8")

    registry = PrinterRegistry(path=path)
    registry.load()

    loaded = {reg.descriptor.id: _stored_settings(reg) for reg in registry.all_registrations()}
    assert loaded == RELEASED_BY_ID


def test_a_settings_change_on_a_released_list_leaves_the_other_printers_alone(
    config: dict, tmp_registry: Path, auth_headers: dict,
) -> None:
    tmp_registry.write_text(json.dumps({"printers": RELEASED_PRINTERS}), encoding="utf-8")
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]):
        with TestClient(create_app(config)) as client:
            answer = client.patch("/devices/aaaaaaaaaa76", json={"paper_width": 72},
                                  headers=auth_headers)

    assert answer.status_code == 200, answer.text
    on_disk = {_entry["descriptor"]["id"]: _stored_settings(_entry)
               for _entry in json.loads(tmp_registry.read_text(encoding="utf-8"))["printers"]}
    expected = dict(RELEASED_BY_ID)
    expected["aaaaaaaaaa76"] = {**expected["aaaaaaaaaa76"], "paper_width": 72}
    assert on_disk == expected
