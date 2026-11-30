"""Persistent printer registry.

Holds the operator's role assignments in `printers.json` (next to
`config.yaml`) and opens / caches the physical connections on demand.
Each registered printer is wrapped in a `PrinterDevice` and kept warm
in memory; we close everything on shutdown.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Optional, get_args

from src.devices.printer import PrinterDevice
from src.devices.scan import discover_all
from src.devices.printer_models import (
    looks_like_zebra,
    named_zebra_language,
    protocol_for_model,
    tspl_model_named,
)
from src.devices.zebra import DEFAULT_DOTS_PER_MM, ProbeAnswer, head_dots_for
from src.devices.station_text import (
    keep_unreadable_copy,
    parse_device_list,
    read_station_text,
    store_registry,
)
from src.models.printer import (
    AUTO_PROTOCOL,
    NetworkAddress,
    OperatorRole,
    PrinterSettingsChange,
    check_paper,
    supported_paper_width,
    PrintProtocol,
    PrinterDescriptor,
    PrinterKind,
    PrinterRegistration,
    PrinterTransport,
    RegistrationRequest,
    UsbAddress,
    ZEBRA_LANGUAGES,
    make_id,
)

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path("printers.json")


def _driver_name(descriptor: PrinterDescriptor) -> Optional[str]:
    """The Windows driver name captured at discovery, when there is one."""
    return descriptor.windows.driver_name if descriptor.windows is not None else None


# USB vendor id of Zebra Technologies.
ZEBRA_USB_VENDOR_ID = 0x0A5F


def _is_zebra_device(descriptor: PrinterDescriptor) -> bool:
    """Zebra by USB vendor id, or by its name (brand words, ZebraNet host
    name, LP/TLP 28x4) — never a name the TSPL model table knows."""
    if tspl_model_named(descriptor.label):
        return False
    if descriptor.usb is not None and descriptor.usb.vendor_id == ZEBRA_USB_VENDOR_ID:
        return True
    return looks_like_zebra(descriptor.label, descriptor.manufacturer, _driver_name(descriptor))


def _same_device(before: PrinterDescriptor, now: PrinterDescriptor) -> bool:
    """The same physical printer at an unchanged id: same name, same USB
    vendor and product, same network address, same Windows driver. A value
    one side does not know (a manual entry has no manufacturer) is not a
    difference."""

    def _usb(d: PrinterDescriptor):
        return (d.usb.vendor_id, d.usb.product_id) if d.usb else None

    def _network(d: PrinterDescriptor):
        return (d.network.host, d.network.port) if d.network else None

    pairs = (
        (before.label, now.label),
        (before.manufacturer, now.manufacturer),
        (before.product, now.product),
        (_usb(before), _usb(now)),
        (_network(before), _network(now)),
        (_driver_name(before), _driver_name(now)),
    )
    for old, new in pairs:
        if old is not None and new is not None and old != new:
            logger.info("printer %s: device changed (%r -> %r); the operator's language "
                        "choice no longer applies", now.id, old, new)
            return False
    return True


class UnknownPrinter(Exception):
    """Raised when a route asks for a printer id we don't know."""


class SettingsRefused(Exception):
    """A settings change this printer cannot take."""


OPERATOR_ROLES = frozenset(get_args(OperatorRole))


def _value(enum_or_str) -> str:
    return enum_or_str.value if hasattr(enum_or_str, "value") else str(enum_or_str)


def _changed(current: PrinterRegistration, change: PrinterSettingsChange, name: str):
    """The value `name` will have: the change's when it names one, else the stored."""
    return getattr(change, name) if name in change.model_fields_set else getattr(current, name)


# Where a language came from when it is only a guess from the role (see
# `_detected_protocol` and the label upgrade in `load`), not from the operator,
# the model table or the printer's own reply.
ROLE_GUESS_SOURCES = frozenset({"default", "label-kind", "legacy-upgrade"})


def _redetects_language(current: PrinterRegistration, change: PrinterSettingsChange) -> bool:
    """Detect the language again: asked for with "auto", or a new role for a
    printer whose language was only guessed from its old role. A language
    the operator chose, the model table named or the printer reported stays
    across a role change."""
    if change.protocol == AUTO_PROTOCOL:
        return True
    if change.protocol is not None:
        return False
    return (
        "kind" in change.model_fields_set
        and _value(change.kind) != _value(current.kind)
        and current.protocol_source in ROLE_GUESS_SOURCES
    )


def _detected_protocol(
    descriptor: PrinterDescriptor, kind, probe: Optional[ProbeAnswer],
) -> tuple[PrintProtocol, str]:
    """The language a printer nobody chose one for speaks, and where that
    answer came from. See `PrinterRegistry.register`."""
    named = named_zebra_language(descriptor.label, _driver_name(descriptor))
    detected = protocol_for_model(descriptor.label, _driver_name(descriptor))
    if probe is not None and named is None and detected != "tspl":
        return PrintProtocol(probe.language), "printer-reply"
    if detected is not None:
        return PrintProtocol(detected), "model-table"
    if _value(kind) == PrinterKind.label.value:
        return PrintProtocol.tspl, "label-kind"
    return PrintProtocol.escpos, "default"


def _zebra_head(
    protocol, descriptor: PrinterDescriptor, probe: Optional[ProbeAnswer],
) -> tuple[Optional[int], Optional[int]]:
    """(head_dots, head_dots_per_mm) for a Zebra language, else (None, None)."""
    if _value(protocol) not in ZEBRA_LANGUAGES:
        return None, None
    dots_per_mm = (probe.dots_per_mm if probe else None) or DEFAULT_DOTS_PER_MM
    head_dots = head_dots_for(
        probe.model if probe else None, descriptor.label, _driver_name(descriptor),
        dots_per_mm=dots_per_mm,
    )
    return head_dots, dots_per_mm


class PrinterRegistry:
    def __init__(self, path: Path = DEFAULT_PATH) -> None:
        self.path = path
        self._registrations: Dict[str, PrinterRegistration] = {}
        # PrinterDevice instances are reused across prints.
        self._devices: Dict[str, PrinterDevice] = {}
        # Задачі роз'єднання, які ще не добігли — тримаємо посилання, див.
        # `_drop_cached_device`.
        self._pending_disconnects: set = set()
        self._draining: set = set()
        # Discoveries cached in-memory between a /discover and a /register
        # call so the frontend doesn't have to round-trip the full descriptor.
        self._last_discovery: Dict[str, PrinterDescriptor] = {}
        # Entries of printers.json this version cannot parse. Kept verbatim so
        # every save() puts them back: nobody asked us to delete a registration
        # just because we could not read it (BH-178).
        self._unreadable: list = []
        # Set when printers.json could not be read nor copied aside: saving
        # then would destroy the only copy of the shop's printers.
        self._save_refused: Optional[str] = None

    # ---------- persistence ----------

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            entries = parse_device_list(read_station_text(self.path)[0], "printers")
        except Exception as exc:
            logger.warning("printers.json unreadable: %s", exc)
            self._save_refused = keep_unreadable_copy(self.path)
            return
        upgraded = False
        self._unreadable = []
        for entry in entries:
            try:
                reg = PrinterRegistration.model_validate(entry)
            except Exception as exc:
                logger.warning("skipping bad registration: %s", exc)
                self._unreadable.append(entry)
                continue
            kind_value = reg.kind.value if hasattr(reg.kind, "value") else reg.kind
            # BH-178 — a label printer that was never told which protocol to
            # speak. Two ways to end up here: registered before PrintProtocol
            # existed (no field at all), or registered while the fallback was
            # a blanket ESC/POS, which left it silent on TSPL hardware. Both
            # are our guess, not the operator's, so both get corrected.
            #
            # Read the RAW entry, never the validated object: pydantic fills a
            # missing `protocol_source` with "default", so asking the model
            # cannot tell "we guessed" from "the file predates the field". In
            # that older era `kind == label` already defaulted to TSPL, so an
            # ESC/POS label printer from back then is a DELIBERATE choice — a
            # receipt printer running labels on continuous tape, say. Flipping
            # it would destroy that setup, and the rewrite below makes it
            # unrecoverable (found by review).
            had_protocol = "protocol" in entry
            ours = entry.get("protocol_source") == "default"
            if kind_value == "label" and reg.protocol == PrintProtocol.escpos and (
                not had_protocol or ours
            ):
                reg.protocol = PrintProtocol.tspl
                # Not "the ESC/POS default" — this is a migrated registration,
                # and support should be able to see that at a glance.
                reg.protocol_source = "legacy-upgrade"
                upgraded = True
            self._registrations[reg.descriptor.id] = reg
        if upgraded:
            try:
                self.save()
            except Exception as exc:  # noqa: BLE001 — a read-only path, a gone directory
                # Losing the migration is a printer that needs re-registering.
                # Failing here would take the whole manager down with it:
                # `load()` runs inside the app's lifespan, unguarded.
                logger.warning(
                    "could not write the migrated printers.json (%s) — "
                    "the correction holds for this run only", exc,
                )
        logger.info("loaded %d registered printers", len(self._registrations))

    def save(self) -> None:
        """Store the registrations held in memory."""
        self._unreadable = self._write(self._registrations)

    def _write(self, registrations: Dict[str, PrinterRegistration]) -> list:
        """Replace printers.json in one step.

        Writing over the file in place truncates it first, so a power cut
        or a kill in the middle left a half-written file behind — and that
        reads as zero printers on the next start, after which the first
        `register()` writes the shop's one printer over the remains of all
        of them. The temporary file sits in the same folder so the rename
        stays on one filesystem and is therefore atomic. Same shape as
        `terminal_registry`, `station_settings` and `offline_offer`.

        The bytes are forced to the disk before the rename, because the
        rename being atomic only says that the file is either the old one
        or the new one — not that the new one has reached the platter.
        Written and renamed inside the cache, a power cut right after can
        leave NTFS holding the new name over a zero-length file, which is
        the very loss the temporary file is here to prevent.

        Written as UTF-8, never in the station's code page: on a Western
        Windows (cp1252) a Cyrillic nickname cannot be encoded at all, and
        the write raised after the registration had already changed in
        memory — the manager answered 500, the till did not re-read its
        table, and the change was lost on the next restart. `load()`
        reads UTF-8 first and the code page only for a file an older
        manager wrote (`read_station_text`).
        """
        # Entries we could not parse ride along untouched. Writing only what we
        # understood would delete them, and every registration change calls
        # this — so the loss would arrive later, by an unrelated hand (BH-178,
        # found by the second review round).
        # Answers the unparsed entries it wrote back, for `_commit` to keep.
        return store_registry(
            self.path, "printers", registrations, self._unreadable, self._save_refused,
        )

    # ---------- discovery ----------

    def discover(self, usb_report: Optional[dict] = None) -> list[PrinterDescriptor]:
        """`usb_report`, when given, is filled with what the USB scan saw —
        the caller's own copy, so two overlapping discoveries cannot hand each
        other's numbers to the wrong request (BH-179)."""
        descriptors = discover_all(usb_report=usb_report)
        self._last_discovery = {d.id: d for d in descriptors}
        return descriptors

    def get_registration(self, printer_id: str) -> PrinterRegistration:
        reg = self._registrations.get(printer_id)
        if reg is None:
            raise UnknownPrinter(printer_id)
        return reg

    def all_registrations(self) -> list[PrinterRegistration]:
        return list(self._registrations.values())

    def for_kind(self, kind: PrinterKind) -> Optional[PrinterRegistration]:
        """Pick the first registration matching `kind` — used as the
        default for /print/receipt when no explicit printer_id is given."""
        kind_value = kind.value if isinstance(kind, PrinterKind) else kind
        for reg in self._registrations.values():
            reg_kind = reg.kind.value if isinstance(reg.kind, PrinterKind) else reg.kind
            if reg_kind == kind_value:
                return reg
        return None

    # ---------- mutations ----------

    def _descriptor_for(self, printer_id: str) -> Optional[PrinterDescriptor]:
        descriptor = self._last_discovery.get(printer_id)
        if descriptor is None:
            existing = self._registrations.get(printer_id)
            descriptor = existing.descriptor if existing is not None else None
        return descriptor

    def language_probe_target(self, req: RegistrationRequest) -> Optional[PrinterDescriptor]:
        """The printer to ask `~HI` / `UQ` before registering it; None when it
        must not be asked or the answer is already known.

        Asked only for a label printer that nobody named a language for,
        whose identity says Zebra (USB vendor id, brand in the name, ZebraNet
        host name) but whose name does not state the language, over a
        transport that can answer (USB, network). Anything else is never
        asked: an ESC/POS printer — even one registered as a label printer —
        prints unknown bytes as text.
        """
        if req.protocol is not None:
            return None
        return self._probe_target(req.id, req.kind)

    def _probe_target(self, printer_id: str, kind) -> Optional[PrinterDescriptor]:
        kind_value = kind.value if hasattr(kind, "value") else kind
        if kind_value != PrinterKind.label.value:
            return None
        descriptor = self._descriptor_for(printer_id)
        if descriptor is None:
            return None
        transport = getattr(descriptor.transport, "value", descriptor.transport)
        if transport not in (PrinterTransport.usb.value, PrinterTransport.network.value):
            return None
        if not _is_zebra_device(descriptor):
            return None
        if named_zebra_language(descriptor.label, _driver_name(descriptor)) is not None:
            return None
        return descriptor

    def register(
        self, req: RegistrationRequest, probe: Optional[ProbeAnswer] = None,
    ) -> PrinterRegistration:
        """`probe` is the printer's own answer to the language probe
        (`language_probe_target`), when it was asked and answered."""
        descriptor = self._descriptor_for(req.id)
        if descriptor is None:
            # Allow re-registering a printer we've seen before without a
            # fresh discovery (e.g. on a manager restart).
            raise UnknownPrinter(
                f"{req.id}: run /devices/discover first or provide a known id"
            )
        # Which wire protocol this printer speaks, in falling order of
        # confidence, recording WHERE the answer came from so support never
        # has to guess.
        #
        # BH-160 took the protocol from the DEVICE rather than the role:
        # picking "receipt" on label hardware used to hand it ESC/POS, which
        # the firmware accepts and throws away while we report success.
        #
        # BH-178 — but dropping the role entirely was too much. A model this
        # table has never seen (every network printer is discovered as plain
        # "Network printer <ip>") fell through to ESC/POS, so a label printer
        # registered as one printed NOTHING and the manager still answered
        # "printed". The role is a weaker signal than the model, not a useless
        # one: someone registering a label printer is telling us what it is.
        #
        # A Zebra's own answer to `~HI` / `UQ` beats its name, except a name
        # that states the language outright. An auto-detected value is never
        # carried over from an earlier registration: a probe that got no
        # answer falls back to the name, not to what some reply said before.
        # Only the operator's choice is sticky, and only for the same device:
        # another printer at the same id (a TSPL printer on the Zebra's
        # address or USB id) is detected afresh.
        previous = self._registrations.get(descriptor.id)
        if req.protocol is not None:
            protocol = req.protocol
            protocol_source = "operator"
        elif (
            previous is not None
            and previous.protocol_source == "operator"
            and _same_device(previous.descriptor, descriptor)
        ):
            # A re-registration that names no language (the till app never
            # sends one) keeps what the operator chose in the dashboard.
            protocol = previous.protocol
            protocol_source = "operator"
        else:
            protocol, protocol_source = _detected_protocol(descriptor, req.kind, probe)
        head_dots, head_dots_per_mm = _zebra_head(protocol, descriptor, probe)
        # Released apps send a receipt printer the width it had as a label
        # printer: store the nearest width the paper rule allows, so a later
        # settings change never meets a printer that is already off the rule.
        paper_width = supported_paper_width(req.kind, protocol, req.paper_width)
        if paper_width != req.paper_width:
            logger.warning(
                "printer %s: paper width %s mm is not supported for a %s printer speaking %s; stored as %s mm",
                descriptor.id, req.paper_width, _value(req.kind), _value(protocol), paper_width,
            )
        kwargs = dict(
            descriptor=descriptor,
            kind=req.kind,
            nickname=req.nickname,
            paper_width=paper_width,
            render_mode=req.render_mode,
            code_page=req.code_page,
            drawer_pin=req.drawer_pin,
            protocol=protocol,
            protocol_source=protocol_source,
            head_dots=head_dots,
            head_dots_per_mm=head_dots_per_mm,
        )
        if req.label_height is not None:
            kwargs["label_height"] = req.label_height
        if req.label_gap is not None:
            kwargs["label_gap"] = req.label_gap
        reg = PrinterRegistration(**kwargs)
        # Stored first, swapped in after: a write the disk refuses leaves
        # the list as it was, so the error the route answers is the truth.
        self._commit({**self._registrations, descriptor.id: reg})
        # BH-160 — закешований пристрій тримає СТАРИЙ конфіг: ширину паперу,
        # протокол, режим рендеру, пін каси. Доти `register()` його не чіпав
        # (на відміну від `unregister()`), тож перереєстрація з іншою роллю чи
        # мовою не діяла до перезапуску менеджера: оператор міняв налаштування,
        # тиснув тест — і отримував стару поведінку. Знайдено живим прогоном:
        # реєстрація на 58 мм лишала джоби 80-мілімитровими.
        self._drop_cached_device(descriptor.id)
        return reg

    def settings_probe_target(
        self, printer_id: str, change: PrinterSettingsChange,
    ) -> Optional[PrinterDescriptor]:
        """The printer to ask `~HI` / `UQ` before `change_settings`, when the
        change makes the language be detected again; else None."""
        current = self.get_registration(printer_id)
        if not _redetects_language(current, change):
            return None
        return self._probe_target(printer_id, _changed(current, change, "kind"))

    def change_settings(
        self,
        printer_id: str,
        change: PrinterSettingsChange,
        probe: Optional[ProbeAnswer] = None,
    ) -> tuple[PrinterRegistration, dict]:
        """Apply the fields `change` names to a registered printer; the rest
        stays as stored. Answers the printer as stored now and
        {field: (before, after)} for every value that changed.

        Raises UnknownPrinter, SettingsRefused (anything but a nickname on a
        fiscal_it printer) or ValueError (paper the role and language cannot
        print on).
        """
        current = self.get_registration(printer_id)
        given = change.model_fields_set
        if _value(current.kind) not in OPERATOR_ROLES and given - {"nickname"}:
            # The fiscal printer's language, paper and render are its own
            # protocol's, not the operator's.
            raise SettingsRefused(
                f"a {_value(current.kind)} printer takes only a new nickname, not {sorted(given - {'nickname'})}"
            )
        kind = _changed(current, change, "kind")
        updates = {
            name: getattr(change, name)
            for name in given - {"protocol"}
        }
        descriptor = current.descriptor
        if change.protocol is not None and change.protocol != AUTO_PROTOCOL:
            protocol = PrintProtocol(change.protocol)
            updates["protocol"], updates["protocol_source"] = protocol, "operator"
            keeps_head = (
                _value(protocol) in ZEBRA_LANGUAGES and current.head_dots_per_mm is not None
            )
            if not keeps_head:
                # The head a Zebra reported at registration stays; anything
                # else takes the head its name says, or none.
                updates["head_dots"], updates["head_dots_per_mm"] = _zebra_head(protocol, descriptor, None)
        elif _redetects_language(current, change):
            protocol, source = _detected_protocol(descriptor, kind, probe)
            updates["protocol"], updates["protocol_source"] = protocol, source
            updates["head_dots"], updates["head_dots_per_mm"] = _zebra_head(protocol, descriptor, probe)
        if given & {"kind", "paper_width", "label_height", "protocol"}:
            self._check_changed_paper(current, change, kind, updates)
        before = current.model_dump(mode="json")
        reg = PrinterRegistration.model_validate({**current.model_dump(), **updates})
        after = reg.model_dump(mode="json")
        changed = {
            name: (before.get(name), after[name])
            for name in after
            if name != "descriptor" and before.get(name) != after[name]
        }
        if not changed:
            return current, {}
        self._commit({**self._registrations, printer_id: reg})
        # The cached device holds the old settings (see `register`).
        self._drop_cached_device(printer_id)
        return reg, changed

    @staticmethod
    def _check_changed_paper(
        current: PrinterRegistration, change: PrinterSettingsChange, kind, updates: dict,
    ) -> None:
        """Apply the paper rule to the printer as it will be after `change`.

        A width stored before the rule existed (released versions stored any
        width) is first moved to the nearest one the CURRENT role and language
        allow, as registration does now; a width the change names is taken
        as sent. A printer that becomes a label printer names its label size:
        the stored one is a receipt's.
        """
        given = change.model_fields_set
        protocol = updates.get("protocol", current.protocol)
        becomes_label = (
            _value(kind) == PrinterKind.label.value
            and _value(current.kind) != PrinterKind.label.value
        )
        if "paper_width" in given:
            width = change.paper_width
        elif becomes_label:
            width = None
        else:
            width = supported_paper_width(current.kind, current.protocol, current.paper_width)
            if width != current.paper_width:
                logger.warning(
                    "printer %s: stored paper width %s mm is not supported for a %s printer speaking %s; "
                    "stored as %s mm",
                    current.descriptor.id, current.paper_width, _value(current.kind),
                    _value(current.protocol), width,
                )
                updates["paper_width"] = width
        if "label_height" in given:
            height = change.label_height
        else:
            height = None if becomes_label else current.label_height
        check_paper(kind, protocol, width, height)

    def _commit(self, registrations: Dict[str, PrinterRegistration]) -> None:
        """Write `registrations` to disk, and only then make them current."""
        # An unparsed entry replaced by this change is gone for good from
        # here on: an unregister later must not bring it back.
        self._unreadable = self._write(registrations)
        self._registrations = registrations

    def _drop_cached_device(self, printer_id: str) -> None:
        """Викинути закешований пристрій, щоб наступний друк зібрав його
        наново з актуальної реєстрації."""
        device = self._devices.pop(printer_id, None)
        if device is None:
            return
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Синхронний виклик (тест, CLI) — циклу немає, і роз'єднувати
            # нічого: пристрій уже викинуто з кешу, а з'єднання підбере
            # збирач сміття. Головне — не впасти тут.
            return
        # Посилання на задачу треба ТРИМАТИ: `create_task` не володіє нею, і
        # збирач сміття може знести її до завершення — зʼєднання лишиться
        # відкритим, а в лозі буде «Task was destroyed but it is pending».
        # Раніше це стосувалось лише видалення принтера, тепер — кожної
        # перереєстрації, тобто на порядок частіше.
        task = asyncio.create_task(device.disconnect())
        self._pending_disconnects.add(task)
        task.add_done_callback(self._pending_disconnects.discard)
        # BH-168, друге коло ревʼю: пристрій зникає з кешу ДО того, як
        # `disconnect()` хоча б почався, а запис, що вже йде в потоці пристрою,
        # доїде лише за десятки секунд. Для `/busy` (BH-164) такий пристрій
        # мусить лишатись видимим, доки не допише.
        self._draining.add(device)

    def devices_for_busy(self) -> list:
        """Пристрої, про чиї джоби треба питати перед тим, як убити процес:
        живі в кеші плюс викинуті, що ще дописують."""
        self._draining = {
            d for d in self._draining
            if callable(getattr(d, "pending_jobs", None)) and d.pending_jobs() > 0
        }
        return [*self._devices.values(), *self._draining]

    def add_manual_descriptor(
        self,
        *,
        host: str,
        port: int,
        label: Optional[str] = None,
    ) -> PrinterDescriptor:
        """Register-by-IP for a NETWORK printer that discovery can't find
        (e.g. an Epson RT fiscal printer on the EpsonFPMate HTTP port, or the
        fiscal_epos emulator). Builds a stable network descriptor and caches it
        so `register()` can bind it — mirrors TerminalRegistry.add_manual_descriptor."""
        descriptor = PrinterDescriptor(
            id=make_id(PrinterTransport.network, host, str(port)),
            transport=PrinterTransport.network,
            label=label or f"{host}:{port}",
            network=NetworkAddress(host=host, port=port),
        )
        self._last_discovery[descriptor.id] = descriptor
        return descriptor

    def add_manual_descriptor_usb(
        self,
        *,
        vendor_id: int,
        product_id: int,
        in_ep: int,
        out_ep: int,
        serial: Optional[str] = None,
        label: Optional[str] = None,
    ) -> PrinterDescriptor:
        """Register-by-VID/PID for a USB printer that discovery can't see —
        a vendor-specific-class unit the scan skips, or one CUPS is holding.
        Read the values off `scripts/usb_probe.py`. The id is computed exactly
        like discover_usb() would, so if a later scan does surface the printer
        it reuses this same registration instead of creating a duplicate.
        Mirrors add_manual_descriptor (which is network-only)."""
        descriptor = PrinterDescriptor(
            id=make_id(
                PrinterTransport.usb,
                f"{vendor_id:04x}",
                f"{product_id:04x}",
                serial or "",
            ),
            transport=PrinterTransport.usb,
            label=label or f"USB printer {vendor_id:04x}:{product_id:04x}",
            usb=UsbAddress(
                vendor_id=vendor_id,
                product_id=product_id,
                in_ep=in_ep,
                out_ep=out_ep,
                serial=serial,
            ),
        )
        self._last_discovery[descriptor.id] = descriptor
        return descriptor

    def unregister(self, printer_id: str) -> None:
        if printer_id not in self._registrations:
            raise UnknownPrinter(printer_id)
        self._commit({k: v for k, v in self._registrations.items() if k != printer_id})
        self._drop_cached_device(printer_id)

    # ---------- device access ----------

    async def get_device(self, printer_id: str) -> PrinterDevice:
        device = self._devices.get(printer_id)
        if device is not None:
            # Reconnect a cached device whose handle dropped — e.g. a previous
            # print hit a socket/USB error and the worker cleared it — instead
            # of handing back a dead one, so the next print self-heals rather
            # than failing with "printer unavailable". connect() never raises.
            if not device.is_connected():
                await device.connect()
            return device
        reg = self.get_registration(printer_id)
        device = self._build_device(reg)
        if reg.descriptor.transport in (
            PrinterTransport.usb.value,
            PrinterTransport.network.value,
            PrinterTransport.windows_spooler.value,
        ):
            await device.connect()
        # bluetooth: Phase 2 — device stays disconnected
        self._devices[printer_id] = device
        return device

    async def disconnect_all(self) -> None:
        for device in list(self._devices.values()):
            await device.disconnect()
        self._devices.clear()

    # ---------- helpers ----------

    @staticmethod
    def _build_device(reg: PrinterRegistration) -> PrinterDevice:
        descriptor = reg.descriptor
        cfg: dict = {
            "enabled": True,
            "paper_width": reg.paper_width,
            "render_mode": reg.render_mode,
            "code_page": reg.code_page,
            "drawer_pin": reg.drawer_pin,
            # BH-160 — пристрою треба знати, якою мовою з ним говорити. Доти
            # протокол читав ЛИШЕ `/print/label`, тож TSPL-принтер не міг
            # надрукувати ні чек, ні кухонний квиток: решта маршрутів жорстко
            # слали ESC/POS, а прошивка їх мовчки ковтала.
            "protocol": (
                reg.protocol.value if hasattr(reg.protocol, "value") else reg.protocol
            ),
            "label_gap": getattr(reg, "label_gap", 2.25),
            "head_dots": getattr(reg, "head_dots", None),
            "head_dots_per_mm": getattr(reg, "head_dots_per_mm", None),
        }
        transport = descriptor.transport
        if isinstance(transport, PrinterTransport):
            transport = transport.value
        if transport == "usb":
            usb = descriptor.usb
            cfg.update({
                "connection": "usb",
                "vendor_id": usb.vendor_id,
                "product_id": usb.product_id,
                "in_ep": usb.in_ep,
                "out_ep": usb.out_ep,
            })
        elif transport == "network":
            net = descriptor.network
            cfg.update({"connection": "network", "host": net.host, "port": net.port})
        elif transport == "windows_spooler":
            win = descriptor.windows
            cfg.update({
                "connection": "windows_spooler",
                "printer_name": win.printer_name if win else "",
            })
        elif transport == "bluetooth":
            raise NotImplementedError("bluetooth transport is Phase 2")
        return PrinterDevice(descriptor.id, cfg)
