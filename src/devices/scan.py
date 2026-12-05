"""Discover printers across transports.

USB walks the bus and picks every device exposing a printer-class
interface (`bInterfaceClass == 7`). Network combines mDNS browsing
(printers that announce themselves) with a raw-print-port scan (9100–9102)
of the host's own /24 (anything not announcing but listening on a raw port).
Bluetooth stays best-effort for now — the cross-platform Python BT
story is fiddly enough that the operator hand-registers paired devices.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import ipaddress
import logging
import socket
import time
from typing import Optional

import usb.core
import usb.util

from src.devices import win_queue
from src.services.device_address import is_local_device_network
from src.models.printer import (
    NetworkAddress,
    PrinterDescriptor,
    PrinterTransport,
    UsbAddress,
    WindowsSpoolerAddress,
    make_id,
)

logger = logging.getLogger(__name__)

USB_CLASS_PRINTER = 0x07          # standard USB Printer Class
USB_CLASS_VENDOR_SPECIFIC = 0xff  # where cheap ESC/POS clones hide
USB_CLASS_UNSPECIFIED = 0x00      # "see interface descriptors" — some too
EP_TRANSFER_BULK = 0x02

# USB vendor IDs of thermal-printer controllers that commonly enumerate as
# vendor-specific (class 0xff) or a USB-serial bridge instead of the standard
# Printer class (0x07) — so the strict class-0x07 filter would silently skip
# them. A bulk in+out interface on any of these is treated as a printer even
# when the class byte doesn't say so. Extend as new hardware is field-tested.
KNOWN_PRINTER_VENDORS = {
    0x0416,  # Winbond / Nuvoton — SP-POS58 family & generic 58mm POS clones
    0x0483,  # STMicroelectronics — SPRT / STM32-based thermals (SP-POS58IV)
    0x0fe6,  # ICS Advent / Zjiang — Rongta RP58 / RG-P58D & Zjiang clones
    0x28e9,  # GigaDevice (GD32) — generic thermal clones
    0x1a86,  # QinHeng CH340 — USB-serial bridge on serial-attached thermals
}


def _safe_string(dev, idx) -> Optional[str]:
    if not idx:
        return None
    try:
        return usb.util.get_string(dev, idx).strip() or None
    except Exception:
        return None


def _bulk_endpoints(iface) -> tuple[Optional[int], Optional[int]]:
    in_ep = out_ep = None
    for ep in iface:
        if (ep.bmAttributes & 0x03) != EP_TRANSFER_BULK:
            continue
        if (ep.bEndpointAddress & 0x80) and in_ep is None:
            in_ep = ep.bEndpointAddress
        elif not (ep.bEndpointAddress & 0x80) and out_ep is None:
            out_ep = ep.bEndpointAddress
    return in_ep, out_ep


def _is_termux() -> bool:
    """True iff we're running under Termux on Android. Marker env var
    is set by Termux itself in every shell."""
    import os
    return os.environ.get("PREFIX", "").startswith("/data/data/com.termux/")


def _select_printer_interface(dev):
    """Pick the first printer-ish interface on `dev`.

    Returns `(in_ep, out_ep, match_kind)` or None. A standard USB
    Printer-class interface always wins over a heuristic match on the same
    device, so we scan every interface before settling on a fallback:

      1. ``printer-class``   — bInterfaceClass 0x07. Unambiguous, taken
         immediately.
      2. ``vendor-specific`` — class 0xff / 0x00 with bulk in+out endpoints.
         This is where cheap ESC/POS thermals (STMicro / Winbond / Rongta
         clones) that skip the Printer class enumerate. Gated on bulk
         endpoints so we don't list HID / storage / hub interfaces.
      3. ``known-vendor``    — any bulk in+out interface whose device VID is
         in ``KNOWN_PRINTER_VENDORS`` (covers CDC/serial-bridge units whose
         class byte isn't 0xff).

    Both a bulk-IN and a bulk-OUT endpoint are required because
    ``escpos.printer.Usb`` (and status reads) need both — unidirectional
    (bulk-OUT-only) printers still fall through to manual registration.
    """
    fallback = None
    for cfg in dev:
        for iface in cfg:
            in_ep, out_ep = _bulk_endpoints(iface)
            if in_ep is None or out_ep is None:
                continue
            cls = iface.bInterfaceClass
            if cls == USB_CLASS_PRINTER:
                return in_ep, out_ep, "printer-class"
            if fallback is not None:
                continue  # already have a fallback; keep looking for class 0x07
            if cls in (USB_CLASS_VENDOR_SPECIFIC, USB_CLASS_UNSPECIFIED):
                fallback = (in_ep, out_ep, "vendor-specific")
            elif dev.idVendor in KNOWN_PRINTER_VENDORS:
                fallback = (in_ep, out_ep, "known-vendor")
    return fallback


#: Why a USB device the scan walked past is not in the result. Kept as codes
#: so the frontend can phrase them; the text here is what support reads in the
#: log and in `/devices/discover`.
SKIP_REASONS = {
    "descriptor_unreadable": (
        "не вдалось прочитати опис пристрою — найчастіше його тримає інший "
        "драйвер (на маку це принтер, доданий у Системних параметрах)"
    ),
    "no_bulk_in": (
        "є лише вихідний канал даних, а для друку потрібні обидва — такий "
        "принтер реєструють вручну"
    ),
    "unrecognised_class": (
        "клас інтерфейсу не схожий на принтер, і вендор невідомий"
    ),
    "split_interfaces": (
        "вхідний і вихідний канали на різних інтерфейсах — такий принтер "
        "реєструють вручну"
    ),
}

#: How many skipped devices to name. A hub full of peripherals would otherwise
#: push the real answer out of sight, in the response and in the log alike.
MAX_REPORTED_SKIPS = 10


def _usb_skip_reason(dev) -> Optional[str]:
    """Why this device was skipped — or None when it is simply not a printer.

    BH-179. A device with no bulk OUT endpoint anywhere cannot be a printer
    (keyboards, hubs, cameras), and listing every one of those would bury the
    answer support is looking for. Everything that COULD be a printer and was
    still skipped gets named.

    The reason is worked out the way `_select_printer_interface` decides, i.e.
    per INTERFACE. Asking "does the device have a bulk IN somewhere and a bulk
    OUT somewhere" answers a different question and gets the diagnosis wrong
    for a device whose two channels sit on separate interfaces (found by
    review).
    """
    any_out = any_in = paired = False
    for cfg in dev:
        for iface in cfg:
            in_ep, out_ep = _bulk_endpoints(iface)
            any_in = any_in or in_ep is not None
            any_out = any_out or out_ep is not None
            paired = paired or (in_ep is not None and out_ep is not None)
    if not any_out:
        return None
    if paired:
        # An interface offers both channels, so the class is what disqualified
        # it — and a known vendor would already have been accepted, which is
        # why this reason can say the vendor is unknown.
        return "unrecognised_class"
    if not any_in:
        return "no_bulk_in"
    return "split_interfaces"


def _usb_device_summary(dev, reason: str) -> dict:
    """Describe a skipped device. Never raises: a scan must not die while
    explaining itself, and this runs on devices we already know are odd."""
    summary = {"id": "????:????", "label": "", "reason": reason,
               "message": SKIP_REASONS.get(reason, reason)}
    try:
        summary["id"] = (
            f"{int(getattr(dev, 'idVendor', 0)):04x}"
            f":{int(getattr(dev, 'idProduct', 0)):04x}"
        )
        summary["label"] = (
            _safe_string(dev, getattr(dev, "iProduct", 0))
            or _safe_string(dev, getattr(dev, "iManufacturer", 0))
            or ""
        )
    except Exception:  # noqa: BLE001 — a device that just went away
        pass
    return summary


def discover_usb(report: Optional[dict] = None) -> list[PrinterDescriptor]:
    # On Termux/Android pyusb's libusb backend can't reach the system
    # USB stack without per-device termux-usb permissions, and even
    # then the workflow is one-at-a-time + user-prompted. We've
    # decided to support only network printers on Android — skip
    # cleanly so the operator doesn't see noisy NoBackendError logs.
    if report is not None:
        # Filled in before anything can go wrong: a caller must never read a
        # report that belongs to some earlier, luckier scan (found by review).
        report.clear()
        report.update({"seen": 0, "matched": 0, "skipped": [], "skipped_total": 0})
    if _is_termux():
        logger.debug("USB discovery skipped on Termux/Android (use network printers)")
        return []
    found: list[PrinterDescriptor] = []
    skipped: list[dict] = []
    seen = 0
    for dev in usb.core.find(find_all=True):
        seen += 1
        try:
            selection = _select_printer_interface(dev)
        except Exception as exc:  # noqa: BLE001 — libusb can throw per-iface
            logger.info(
                "USB scan: skipping %04x:%04x (descriptor read failed: %s)",
                getattr(dev, "idVendor", 0), getattr(dev, "idProduct", 0), exc,
            )
            skipped.append(_usb_device_summary(dev, "descriptor_unreadable"))
            continue
        if selection is None:
            reason = None
            try:
                reason = _usb_skip_reason(dev)
            except Exception:  # noqa: BLE001 — the descriptors just went away
                reason = "descriptor_unreadable"
            if reason is not None:
                logger.info(
                    "USB scan: skipping %04x:%04x (%s)",
                    getattr(dev, "idVendor", 0), getattr(dev, "idProduct", 0), reason,
                )
                skipped.append(_usb_device_summary(dev, reason))
            continue
        in_ep, out_ep, match_kind = selection
        manufacturer = _safe_string(dev, dev.iManufacturer)
        product = _safe_string(dev, dev.iProduct)
        serial = _safe_string(dev, dev.iSerialNumber)
        label_parts = [p for p in (manufacturer, product) if p] or [
            f"USB printer {dev.idVendor:04x}:{dev.idProduct:04x}"
        ]
        descriptor = PrinterDescriptor(
            id=make_id(
                PrinterTransport.usb,
                f"{dev.idVendor:04x}",
                f"{dev.idProduct:04x}",
                serial or "",
            ),
            transport=PrinterTransport.usb,
            label=" ".join(label_parts),
            manufacturer=manufacturer,
            product=product,
            usb=UsbAddress(
                vendor_id=dev.idVendor,
                product_id=dev.idProduct,
                in_ep=in_ep,
                out_ep=out_ep,
                serial=serial,
            ),
        )
        if match_kind != "printer-class":
            logger.info(
                "USB scan: %04x:%04x matched via %s (non-standard class) — %s",
                dev.idVendor, dev.idProduct, match_kind, descriptor.label,
            )
        found.append(descriptor)
    named = skipped[:MAX_REPORTED_SKIPS]
    if report is not None:
        report.update({
            "seen": seen,
            "matched": len(found),
            "skipped": named,
            "skipped_total": len(skipped),
        })
    logger.info(
        "USB scan: %d device(s) on the bus, %d printer(s), %d skipped%s",
        seen, len(found), len(skipped),
        "" if not named else ": " + ", ".join(
            f"{d['id']} ({d['reason']})" for d in named
        ),
    )
    return found


RAW_PRINT_PORT = 9100  # ESC/POS / PCL raw socket port, universal across vendors
# Multi-port HP JetDirect units expose extra raw sinks on 9101/9102, and a
# receipt + label printer (or their emulators) co-located on ONE host can only
# hold 9100 once — the second falls back to the next port. Scanning this short
# range lets both be discovered instead of only whichever grabbed 9100 first.
RAW_PRINT_PORTS = (9100, 9101, 9102)
IPP_PORT = 631
MDNS_SERVICES = (
    "_pdl-datastream._tcp.local.",  # HP / generic raw-9100 printers
    "_ipp._tcp.local.",  # Apple AirPrint / IPP printers (Epson TM-i, Star)
    "_printer._tcp.local.",  # Generic LPR
    "_escpos._tcp.local.",  # Our own future broadcast — Phase 2
)


def _local_subnet() -> Optional[ipaddress.IPv4Network]:
    """Find the host's primary /24 via UDP-connect to a public IP.

    Kept for backwards-compatibility — internally we now use
    `_local_subnets()` which enumerates ALL local interfaces, but a few
    older call sites (printer LAN scan + tests) still expect the
    "outgoing default route" single-subnet behavior.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        # Guarded: raising out of a `finally` replaces the answer the caller
        # was about to get, and here that would lose a subnet that had just
        # been read successfully.
        with contextlib.suppress(OSError):
            s.close()
    try:
        return ipaddress.ip_network(f"{local_ip}/24", strict=False)
    except ValueError:
        return None


def _local_subnets() -> list[ipaddress.IPv4Network]:
    """All local /24 subnets the host has an interface on.

    Why not just `_local_subnet()`: the UDP-connect trick returns the
    *outgoing* default-route IP only. On a tablet with both cellular
    (default outgoing) and Wi-Fi/hotspot (separate subnet for local
    devices), it misses the subnet where the POS terminal actually
    lives.

    Three independent sources, deduplicated:
      1. UDP-connect default-route IP (handles most desktops/Pi setups
         and confirms a working interface)
      2. `socket.if_nameindex()` + per-interface `ioctl(SIOCGIFADDR)`
         via fcntl — covers Linux/Android/macOS
      3. `getaddrinfo(gethostname())` — fallback for stdlib-only hosts

    Each detected IP becomes a /24. Loopback and link-local (169.254.x)
    are dropped. Result is ordered: default-route first, others after,
    so terminals on the "primary" network are still found fastest.
    """
    out: list[ipaddress.IPv4Network] = []
    seen: set[ipaddress.IPv4Network] = set()

    def _add(ip: str) -> None:
        try:
            addr = ipaddress.IPv4Address(ip)
        except (ipaddress.AddressValueError, ValueError):
            return
        if addr.is_loopback or addr.is_link_local or addr.is_multicast:
            return
        try:
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
        except ValueError:
            return
        if net not in seen:
            seen.add(net)
            out.append(net)

    # Source 1 — UDP-connect (default outgoing route, e.g. cellular on
    # a phone or Wi-Fi on a desktop). First so it stays the primary.
    default = _local_subnet()
    if default is not None:
        seen.add(default)
        out.append(default)

    # Source 2 — per-interface ioctl. Linux/Android/macOS friendly,
    # avoids needing `iproute2` / netifaces. On Android, `if_nameindex`
    # OR the ioctl can raise PermissionError under the sandbox — catch
    # broadly so we just skip this source and fall through to source 3.
    try:
        import fcntl
        import struct
        SIOCGIFADDR = 0x8915
        try:
            iface_list = list(socket.if_nameindex())
        except (OSError, PermissionError):
            iface_list = []
        for _, name in iface_list:
            try:
                ifname_bytes = name.encode("utf-8")[:15]
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    packed = fcntl.ioctl(
                        s.fileno(),
                        SIOCGIFADDR,
                        struct.pack("256s", ifname_bytes),
                    )
                    ip = socket.inet_ntoa(packed[20:24])
                    _add(ip)
                finally:
                    s.close()
            except (OSError, ValueError, PermissionError):
                continue
    except (ImportError, AttributeError):
        # fcntl not available on Windows / some embedded Pythons.
        pass

    # Source 3 — /proc/net/route fallback. Linux/Android friendly, no
    # ioctl permissions needed; Termux reads it as the unprivileged
    # user. Format: each line is a routing entry with hex destination
    # + genmask. We collect every non-default-route destination, treat
    # its /24 as a candidate subnet.
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as fh:
            for raw in fh.readlines()[1:]:  # skip header
                parts = raw.strip().split()
                if len(parts) < 3:
                    continue
                dest_hex = parts[1]
                if dest_hex == "00000000":
                    continue  # default route — no useful subnet
                try:
                    # little-endian hex per kernel convention
                    dest = ".".join(
                        str(int(dest_hex[i:i + 2], 16))
                        for i in (6, 4, 2, 0)
                    )
                    _add(dest)
                except (ValueError, IndexError):
                    continue
    except (OSError, IOError):
        pass

    # Source 4 — fallback via gethostname. On Android emulator this
    # usually only resolves to loopback (which we'll filter), but on
    # desktops it picks up the LAN IP when ioctl + /proc both missed.
    try:
        for info in socket.getaddrinfo(
            socket.gethostname(), None, family=socket.AF_INET,
        ):
            _add(info[4][0])
    except (socket.gaierror, OSError):
        pass

    return out


def _sweepable(subnets: list, what: str) -> list:
    """The subnets a sweep may cover: only the shop's own network.

    An interface can sit on a public address; its /24 is other people's
    devices, and a device found there could then be registered by id. The
    shared address space (100.64.0.0/10) is not swept either: it is carrier
    space that may hold other customers' devices (`device_address`).
    """
    kept = [sn for sn in subnets if is_local_device_network(sn)]
    for sn in subnets:
        if sn not in kept:
            logger.warning(
                "%s: subnet %s is not a private network and is not swept", what, sn,
            )
    return kept


def _probe_tcp(host: str, port: int, timeout: float = 0.3) -> bool:
    """True iff `host:port` accepts a TCP connect within `timeout`.

    The answer is decided by the connect and the release cannot change it.
    Under the `with` the close ran inside the `except OSError`, so a close that
    raised on a half-dead socket turned a port that had just accepted the
    connect into False — the same shape as the terminal transports, where it
    reported a reachable device as down.
    """
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except (OSError, socket.timeout):
        return False
    with contextlib.suppress(OSError):
        sock.close()
    return True


def _reverse_dns(host: str) -> Optional[str]:
    try:
        name, *_ = socket.gethostbyaddr(host)
        return name
    except (socket.herror, OSError):
        return None


def _network_descriptor(host: str, port: int, label: str) -> PrinterDescriptor:
    return PrinterDescriptor(
        id=make_id(PrinterTransport.network, host, str(port)),
        transport=PrinterTransport.network,
        label=label,
        manufacturer=None,
        product=None,
        network=NetworkAddress(host=host, port=port),
    )


def _discover_mdns(timeout: float = 2.0) -> list[PrinterDescriptor]:
    """Browse mDNS for printer services. Quiet timeout — printers that
    don't announce themselves fall through to the port-scan path."""
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
    except Exception:  # noqa: BLE001
        logger.warning("zeroconf unavailable, skipping mDNS discovery")
        return []

    found: dict[str, PrinterDescriptor] = {}

    class _Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            info = zc.get_service_info(type_, name, timeout=int(timeout * 1000))
            if not info:
                return
            for raw in info.parsed_addresses():
                host = raw
                # Raw-9100 stays raw-9100; everything else mDNS sends us is
                # an IPP/LPR endpoint — still printable via the same socket
                # for ESC/POS-capable units, but the user picks the port
                # via the registration form if needed.
                port = (
                    RAW_PRINT_PORT
                    if "_pdl-datastream" in type_ or "_escpos" in type_
                    else info.port or IPP_PORT
                )
                label = info.name.split("._", 1)[0] if "._" in info.name else info.name
                descriptor = _network_descriptor(host, port, label)
                found[f"{host}:{port}"] = descriptor

        def update_service(self, zc, type_, name):
            self.add_service(zc, type_, name)

        def remove_service(self, zc, type_, name):
            return

    zc = Zeroconf()
    try:
        listener = _Listener()
        for service in MDNS_SERVICES:
            ServiceBrowser(zc, service, listener)
        # Synchronous wait — zeroconf populates `found` from background
        # threads, we just sleep through the discovery window.
        import time

        time.sleep(timeout)
    finally:
        try:
            zc.close()
        except Exception:  # noqa: BLE001
            pass
    return list(found.values())


def _discover_lan_scan(timeout: float = 0.3) -> list[PrinterDescriptor]:
    """Probe every host on the local /24 for the raw print ports
    (`RAW_PRINT_PORTS`, 9100–9102). Concurrent so the full sweep finishes in
    roughly `timeout` seconds, not hosts×ports×timeout."""
    subnet = _local_subnet()
    if subnet is None or not _sweepable([subnet], "printer LAN scan"):
        return []
    hosts = [str(h) for h in subnet.hosts()]
    found: list[PrinterDescriptor] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        future_to_target = {
            pool.submit(_probe_tcp, host, port, timeout): (host, port)
            for host in hosts
            for port in RAW_PRINT_PORTS
        }
        for future in concurrent.futures.as_completed(future_to_target):
            host, port = future_to_target[future]
            try:
                if not future.result():
                    continue
            except Exception:  # noqa: BLE001
                continue
            base = _reverse_dns(host) or f"Network printer {host}"
            # Append the port for the non-default sinks so two printers on
            # one host stay distinguishable in the registration picker.
            label = base if port == RAW_PRINT_PORT else f"{base}:{port}"
            found.append(_network_descriptor(host, port, label))
    return found


def discover_network() -> list[PrinterDescriptor]:
    """Combined mDNS + port-9100 sweep. Dedupes on `host:port` so a
    printer that announces over mDNS and also answers raw-9100 only
    shows up once.

    Manager is local; we only scan the host's own /24 — never the
    internet, never an arbitrary CIDR. Operators on multi-VLAN setups
    can run the manager on each segment they care about.
    """
    found: list[PrinterDescriptor] = []
    found.extend(_discover_mdns())
    found.extend(_discover_lan_scan())
    # Dedupe — preserve insertion order so mDNS hits (richer labels) win.
    seen: set[str] = set()
    unique: list[PrinterDescriptor] = []
    for d in found:
        key = f"{d.network.host}:{d.network.port}" if d.network else d.id
        if key in seen:
            continue
        seen.add(key)
        unique.append(d)
    return unique


LOOPBACK_HOST = "127.0.0.1"


def _without_loopback_twins(descriptors: list) -> list:
    """PET-1159 — the same terminal, found twice.

    A terminal (or its software emulator) bound to 0.0.0.0 answers both on
    127.0.0.1 and on this machine's own LAN address, which is in the swept /24.
    The identifier carries the host, so the till would see two terminals, and
    the one registered under one id would look unknown under the other. Found
    by the review.

    The LAN address wins: it is reachable from the machine itself as well, so
    nothing is lost by dropping the loopback copy. Only a REAL twin is dropped
    — same serial and same port; without a serial there is nothing to match on
    and both stay.
    """
    twins = {
        (d.serial, d.network.port)
        for d in descriptors
        if d.serial and d.network and d.network.host != LOOPBACK_HOST
    }
    kept = []
    for d in descriptors:
        on_loopback = bool(d.network) and d.network.host == LOOPBACK_HOST
        if on_loopback and d.serial and (d.serial, d.network.port) in twins:
            logger.info(
                "terminal discovery: %s answers on %s as well — keeping the "
                "address of the network, not the loopback",
                d.serial, LOOPBACK_HOST,
            )
            continue
        kept.append(d)
    return kept
SSI_TCP_PORT = 3000     # SSI ECR JSON framed-TCP transport (doc §1.1)
PB_TCP_PORT = 2000      # PrivatBank ECR JSON direct-terminal port (spec §1)
PRINTEC_TCP_PORT = 5001  # Printec PosAPI spoken by the terminal itself
BPOS_TCP_PORT = 8888    # BPOS1 / BPOS Light bridge (Pivdenny / Sense)
OSCHAD_TCP_PORT = 7777  # Oschadbank ECR bridge


def _terminal_port_adapters() -> dict[int, list]:
    """Map scan port → adapter classes whose `probe()` to try on it.

    The bank-JSON ports (2000/3000) are cross-probed with SSI *and* PB
    because either protocol can end up on either port depending on the
    unit; each bridge port maps to its one protocol. The handshake inside
    `probe()` is what confirms a real terminal vs. "something listening".
    Imported lazily to avoid a start-up import cycle (adapters import
    models which import nothing from scan, but keep the original lazy
    style for parity).
    """
    from src.services.terminals.bpos import BposTerminalAdapter
    from src.services.terminals.oschad import OschadTerminalAdapter
    from src.services.terminals.printec import PrintecPosApiAdapter
    from src.services.terminals.privatbank import PrivatBankTerminalAdapter
    from src.services.terminals.ssi import SSITerminalAdapter

    return {
        SSI_TCP_PORT: [SSITerminalAdapter, PrivatBankTerminalAdapter],
        PB_TCP_PORT: [PrivatBankTerminalAdapter, SSITerminalAdapter],
        PRINTEC_TCP_PORT: [PrintecPosApiAdapter],
        BPOS_TCP_PORT: [BposTerminalAdapter],
        OSCHAD_TCP_PORT: [OschadTerminalAdapter],
    }


TERMINAL_SWEEP_WORKERS = 256   # parallel TCP connects per sweep pass
# Budget of the sweep behind the dashboard's «Сканувати термінали».
# Nobody is counting the seconds behind that button, but something in
# front of it is: the sweep used to cost some 6 s and now costs 25–27 s
# per /24 and some 80 s across four subnets, which is past the default
# read timeout of every proxy a station could ever sit behind — and
# then the operator gets a gateway error instead of the terminals that
# WERE found. Bounded well under a minute, with the same partial answer
# the remote command gives.
DASHBOARD_SWEEP_BUDGET_S = 45.0
SLOW_SWEEP_TIMEOUT_S = 5.0     # connect timeout of the second pass
# A single probe's hard ceiling. The slowest handshake we ship is 2.5 s
# of ping plus 5 s of info (BPOS / Oschad / PosAPI; SSI is 2 + 5), so
# anything past this is not a terminal taking its time, it is a socket
# that will not finish. Without the ceiling the budget is only checked
# BEFORE a probe starts, and one probe begun with 2 s left could still
# run 7 s and land the whole answer outside the window the server waits
# in — exactly the slow-but-answering terminal this ticket is about.
PROBE_CEILING_S = 9.0
# Kept back from a budget for the probes: the sweep only says who is
# listening, the probes are what turns that into a terminal, so spending
# the whole budget on sweeping would answer «nothing found». One full
# probe's worth, so the reserve is never smaller than the thing it is
# reserved for.
PROBE_RESERVE_S = PROBE_CEILING_S
# How much more patient the second sweep pass has to be than the first
# to be worth running at all. Cut to 0.4 s against a 0.3 s fast pass it
# proves nothing, and the log would still claim a patient pass had run.
SLOW_PASS_MIN_MARGIN_S = 1.0


def _sweep_open_pairs(
    pairs: list[tuple[str, int]], timeout: float, workers: int,
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """TCP-connect every pair; return (answered, silent).

    Split out so the sweep can run the same fan-out twice with
    different patience.
    """
    answered: list[tuple[str, int]] = []
    silent: list[tuple[str, int]] = []
    if not pairs:
        return answered, silent
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max(1, min(workers, len(pairs))),
    ) as pool:
        future_map: dict = {
            pool.submit(_probe_tcp, host, port, timeout): (host, port)
            for host, port in pairs
        }
        for future in concurrent.futures.as_completed(future_map):
            pair = future_map[future]
            try:
                ok = future.result()
            except Exception:  # noqa: BLE001
                ok = False
            (answered if ok else silent).append(pair)
    return answered, silent


def discover_network_terminals(
    timeout: float = 0.3,
    probe_timeout: float = 2.0,
    slow_timeout: float = SLOW_SWEEP_TIMEOUT_S,
    budget_s: Optional[float] = None,
    coverage: Optional[dict] = None,
    port_adapters: Optional[dict[int, list]] = None,
) -> list:
    """LAN scan for every supported POS-terminal protocol.

    Fast TCP connect across the host's /24 on every known terminal/
    bridge port, a second slower connect over whatever stayed silent,
    then each open host:port is probed with the adapters mapped to that
    port. The bank-specific handshake is what tells a real terminal
    apart from "something listening on that port".

    The second pass is PET-1304: a terminal in a bad state has been
    measured taking many seconds to accept a connection, and a single
    0.3 s ceiling means a sweep during such an episode can never find
    it — the shop is then told its terminal can only be added by IP.
    Raising the one ceiling instead would multiply the whole sweep by
    the same factor, so the patience is spent only where it is needed:
    on the addresses that did not answer at once, and with a wider
    thread pool so the extra wait overlaps.

    `budget_s` caps the whole sweep for a caller that is itself being
    waited on — remote diagnostics, where the server gives up after
    `_SCAN_WAIT_S` and the operator is told «diagnostic timeout» while
    the scan goes on running on the till with nobody left to hand the
    result to. The patience of the second pass is cut to what fits
    rather than the pass being dropped, so every address still gets a
    second try; when even that does not fit, the second pass is skipped
    and the probes stop at the deadline. `coverage` is filled with what
    was actually done so the caller can say so out loud instead of
    reporting a clean empty result for a scan that was cut short.

    `port_adapters` names the ports to sweep and the adapters to probe
    each with, in place of every terminal port. Looking for one known
    terminal at a new address (PET-1759) needs only the port it is
    registered on and its own protocol — a fifth of the work of the full
    sweep, and it also reaches a terminal set up on a port of its own.

    Covered: SSI ECR JSON (Mono, 3000), PrivatBank JSON (2000),
    Printec PosAPI direct to the terminal (Raiffeisen/PUMB, 5001), BPOS1/Light (Pivdenny/Sense
    bridge, 8888), Oschad ECR (bridge, 7777).
    """
    started = time.monotonic()
    deadline = None if budget_s is None else started + budget_s

    def _left() -> float:
        return float("inf") if deadline is None else deadline - time.monotonic()

    if coverage is not None:
        # Filled before anything can go wrong, so a caller never reads the
        # coverage of some earlier, luckier scan (as `discover_usb` does).
        coverage.clear()
        coverage.update({
            "budget_s": budget_s,
            "hosts": 0,
            "pairs": 0,
            "slow_pass": "not needed",
            "probes_run": 0,
            "probes_skipped": 0,
            "probes_cut_off": 0,
            "cut_short": False,
        })

    if port_adapters is None:
        port_adapters = _terminal_port_adapters()
    scan_ports = list(port_adapters.keys())

    subnets = _sweepable(_local_subnets(), "terminal discovery")
    if not subnets:
        logger.warning(
            "terminal discovery: could not detect any local subnet — no "
            "Wi-Fi/network interface? (all enumeration methods failed); "
            "trying this machine itself",
        )
    hosts: list[str] = []
    for sn in subnets:
        hosts.extend(str(h) for h in sn.hosts())
    # PET-1159 — and this machine itself. The loopback is never among the
    # local subnets (it is filtered out there as an address nobody else can
    # reach), so a terminal listening on 127.0.0.1 could never be found — and
    # that is exactly what a software terminal on the same machine as the till
    # looks like. One host over five ports costs nothing next to a /24.
    if LOOPBACK_HOST not in hosts:
        hosts.insert(0, LOOPBACK_HOST)
    logger.info(
        "terminal discovery: scanning %d subnet(s) %s plus %s (%d hosts total) "
        "ports=%s tcp_timeout=%.1fs slow_timeout=%.1fs",
        len(subnets), [str(s) for s in subnets], LOOPBACK_HOST, len(hosts),
        scan_ports, timeout, slow_timeout,
    )
    # Collect open host:port pairs across every terminal port.
    all_pairs = [(host, port) for host in hosts for port in scan_ports]
    if coverage is not None:
        coverage["hosts"] = len(hosts)
        coverage["pairs"] = len(all_pairs)
    open_pairs, silent = _sweep_open_pairs(
        all_pairs, timeout, TERMINAL_SWEEP_WORKERS,
    )
    if silent and slow_timeout > timeout:
        # What the second pass costs is its timeout once per batch of
        # pairs, and over several subnets that is more than a diagnostic
        # is allowed to take: four /24s are twenty batches, so 5 s of
        # patience each is 100 s against a 25 s budget. Spend what is
        # left, minus a reserve for the probes, across the batches —
        # every silent address is still tried a second time, just less
        # patiently. If that leaves no more patience than the fast pass
        # already had, the pass would prove nothing and is skipped.
        batches = max(1, -(-len(silent) // TERMINAL_SWEEP_WORKERS))
        affordable = (_left() - PROBE_RESERVE_S) / batches
        effective_slow = min(slow_timeout, affordable)
        if effective_slow < timeout + SLOW_PASS_MIN_MARGIN_S:
            logger.warning(
                "terminal discovery: no room for a slow pass over %d silent "
                "address(es) within the %.0fs budget — %.1fs of patience "
                "was affordable and anything under %.1fs would prove "
                "nothing the %.1fs pass has not already; a terminal too busy "
                "to answer in %.1fs stays unfound, scan one subnet at a time "
                "to get the patient pass back",
                len(silent), budget_s or 0.0, max(effective_slow, 0.0),
                timeout + SLOW_PASS_MIN_MARGIN_S, timeout, timeout,
            )
            if coverage is not None:
                coverage["slow_pass"] = (
                    "skipped: the patience the budget allowed would have "
                    "proved nothing the fast pass had not"
                )
                coverage["cut_short"] = True
        else:
            if coverage is not None:
                coverage["slow_pass"] = f"ran with {effective_slow:.1f}s patience"
                coverage["cut_short"] = effective_slow < slow_timeout
            if effective_slow < slow_timeout:
                logger.info(
                    "terminal discovery: slow pass over %d silent address(es) "
                    "cut from %.1fs to %.1fs of patience to stay inside the "
                    "%.0fs budget",
                    len(silent), slow_timeout, effective_slow, budget_s or 0.0,
                )
            slow_open, _ = _sweep_open_pairs(
                silent, effective_slow, TERMINAL_SWEEP_WORKERS,
            )
            if slow_open:
                logger.info(
                    "terminal discovery: %d address(es) answered only on the "
                    "slow pass (%.1fs) — a busy or wedged terminal",
                    len(slow_open), effective_slow,
                )
            open_pairs.extend(slow_open)

    open_by_port = {
        port: [h for h, p in open_pairs if p == port] for port in scan_ports
    }
    logger.info(
        "terminal discovery: TCP-open hosts %s",
        {p: (v or "[]") for p, v in open_by_port.items()},
    )
    from src.services.log_uplink import emit_event
    emit_event(
        "discovery_run",
        subnets=[str(s) for s in subnets],
        hosts_scanned=len(hosts),
        ssi_port_found=len(open_by_port.get(SSI_TCP_PORT, [])),
        pb_port_found=len(open_by_port.get(PB_TCP_PORT, [])),
        printec_port_found=len(open_by_port.get(PRINTEC_TCP_PORT, [])),
        bpos_port_found=len(open_by_port.get(BPOS_TCP_PORT, [])),
        oschad_port_found=len(open_by_port.get(OSCHAD_TCP_PORT, [])),
    )
    if not open_pairs:
        logger.warning(
            "terminal discovery: nothing answered on ports %s across %s "
            "plus this machine itself (%s). "
            "Common causes: terminal on another subnet our interface scan "
            "didn't enumerate (CGNAT/guest isolation); the bank bridge "
            "(Printec/BPOS/Oschad) not running next to the manager; host "
            "firewall; terminal offline. If you know the IP, use "
            "'Додати термінал вручну' in the dashboard.",
            scan_ports, [str(s) for s in subnets], LOOPBACK_HOST,
        )
        return []

    # Probe every open host:port with the adapters mapped to that port.
    # Dedup by (host, port, adapter) so we don't double-report.
    async def _probe_all() -> list:
        out: list = []
        seen: set[str] = set()
        run = 0
        skipped = 0
        cut = 0
        for host, port in open_pairs:
            for adapter in port_adapters.get(port, []):
                key = f"{host}:{port}:{adapter.__name__}"
                if key in seen:
                    continue
                seen.add(key)
                # A probe is up to `probe_timeout` on anything that
                # listens on a terminal port without being a terminal —
                # a NAS, a dashboard, a dev server. Eight of those are
                # enough to walk out of the budget, and then the whole
                # answer is lost instead of part of it.
                left = _left()
                if left <= probe_timeout:
                    skipped += 1
                    continue
                run += 1
                # And the probe itself is held to what is left. The
                # check above only says a probe may START; a handshake
                # is up to 7.5 s of its own timeouts, so one begun with
                # 2 s to spare would walk the whole sweep out of the
                # window the server waits in, and the result would
                # reach nobody. Cut short is counted as not run: the
                # address was never answered for either way.
                try:
                    descriptor = await asyncio.wait_for(
                        adapter.probe(host, port),
                        timeout=min(left, PROBE_CEILING_S),
                    )
                except asyncio.TimeoutError:
                    descriptor = None
                    run -= 1
                    cut += 1
                    logger.warning(
                        "terminal discovery: %s probe of %s:%d given up on "
                        "after %.1fs — a terminal that cannot finish a "
                        "handshake in that long is not usable anyway, and "
                        "the rest of the sweep still has to answer",
                        adapter.__name__, host, port,
                        min(left, PROBE_CEILING_S),
                    )
                except Exception:  # noqa: BLE001
                    descriptor = None
                if descriptor is not None:
                    out.append(descriptor)
        skipped += cut
        if skipped:
            logger.warning(
                "terminal discovery: %d of %d probes left unrun — the %.0fs "
                "budget ran out; %d terminal(s) found by the probes that did "
                "run",
                skipped, run + skipped, budget_s or 0.0, len(out),
            )
        if coverage is not None:
            # A probe given up on counts with the ones never started:
            # neither answered for its address, and saying «run» of a
            # probe that was cut off would be the dishonest half of the
            # same report.
            coverage["probes_run"] = run
            coverage["probes_skipped"] = skipped
            coverage["probes_cut_off"] = cut
            if skipped:
                coverage["cut_short"] = True
        return out

    return _without_loopback_twins(asyncio.run(_probe_all()))


def discover_windows_printers() -> list[PrinterDescriptor]:
    """Enumerate printers installed in the Windows print spooler.

    This is the DEFAULT USB path on Windows: the operator installs the
    printer's normal Windows driver (or a Generic/Text-Only driver) and it
    shows up here — no WinUSB/Zadig, and it stays usable by every other app
    (non-exclusive), unlike a libusb-claimed device. We send raw ESC/POS to
    it through the spooler (`escpos.printer.Win32Raw`).

    No-op on non-Windows (win32print import fails) — Mac/Linux use libusb.
    """
    try:
        import win32print  # type: ignore
    except Exception:  # noqa: BLE001 — not Windows / pywin32 absent
        return []

    found: list[PrinterDescriptor] = []
    try:
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        for entry in win32print.EnumPrinters(flags, None, 1):
            # level-1 tuple: (flags, description, name, comment)
            name = entry[2]
            if not name:
                continue
            state = win_queue.read_queue(name)
            address = WindowsSpoolerAddress(printer_name=name)
            if state is not None:
                logger.info("Windows spooler queue found: %s", state.describe())
                address = WindowsSpoolerAddress(
                    printer_name=name,
                    port_name=state.port,
                    driver_name=state.driver,
                    status_flags=state.flags,
                    jobs=state.jobs,
                )
            found.append(PrinterDescriptor(
                id=make_id(PrinterTransport.windows_spooler, name),
                transport=PrinterTransport.windows_spooler,
                label=name,
                windows=address,
            ))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Windows printer enumeration failed: %s", exc)
    return found


def list_serial_ports() -> list:
    """List serial/COM ports as candidate USB terminals.

    On Windows a USB-connected PrivatBank/Ingenico/PAX terminal enumerates as
    a virtual COM port; the same ECR JSON is spoken over it. We only LIST the
    ports (never probe — writing to an arbitrary COM could disturb another
    serial device); the operator picks the port + bank in the dashboard's
    "Add terminal manually → USB" tab. Empty list off Windows / no pyserial.

    Kept OUT of the network terminal scan on purpose so the LAN discovery
    stays untouched.
    """
    try:
        from serial.tools import list_ports  # pyserial
    except Exception:  # noqa: BLE001 — pyserial absent
        return []
    from src.models.terminal import (
        TerminalDescriptor,
        TerminalSerialAddress,
        TerminalTransport,
        make_terminal_id,
    )
    out: list = []
    try:
        for p in list_ports.comports():
            name = p.device  # "COM4" (Windows) / "/dev/ttyACM0" (Linux)
            desc = (getattr(p, "description", "") or "").strip()
            label = name + (f" — {desc}" if desc and desc.lower() != "n/a" else "")
            out.append(TerminalDescriptor(
                id=make_terminal_id(TerminalTransport.serial, name),
                transport=TerminalTransport.serial,
                label=label,
                model=desc or None,
                com=TerminalSerialAddress(port=name),
            ))
    except Exception as exc:  # noqa: BLE001
        logger.warning("serial port listing failed: %s", exc)
    return out


def discover_bluetooth() -> list[PrinterDescriptor]:
    """Best-effort Classic Bluetooth scrape.

    Classic Bluetooth from Python is platform-specific and historically
    flaky on macOS (no BlueZ, no pybluez). Until we ship a native iOS /
    Android wrapper that owns the BT stack, the most reliable path is
    asking the OS for *already paired* devices and offering them to the
    operator — they pair once in System Settings, then they're here.
    """
    # Termux/Android: BluetoothAdapter is a Java framework API
    # accessible only from an Activity/Service with the BLUETOOTH
    # permission — Python in Termux can't reach it without a companion
    # APK. Skip until we ship one.
    if _is_termux():
        logger.debug("Bluetooth discovery skipped on Termux/Android (needs companion APK)")
        return []
    found: list[PrinterDescriptor] = []
    import platform
    import shutil
    import subprocess

    system = platform.system()
    if system == "Linux" and shutil.which("bluetoothctl"):
        try:
            result = subprocess.run(
                ["bluetoothctl", "devices"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            for line in result.stdout.splitlines():
                # `Device AA:BB:CC:DD:EE:FF Some Printer Name`
                parts = line.split(maxsplit=2)
                if len(parts) < 3 or parts[0] != "Device":
                    continue
                mac, name = parts[1], parts[2]
                # Filter on names that look printer-y so we don't list
                # the operator's headphones. False positives are
                # tolerable — registering a non-printer just fails to
                # connect.
                if not any(
                    keyword in name.lower()
                    for keyword in ("print", "pos", "rpp", "star", "epson", "escpos")
                ):
                    continue
                found.append(
                    PrinterDescriptor(
                        id=make_id(PrinterTransport.bluetooth, mac),
                        transport=PrinterTransport.bluetooth,
                        label=name,
                        manufacturer=None,
                        product=None,
                        bluetooth={"mac": mac, "channel": 1},  # type: ignore[arg-type]
                    )
                )
        except (subprocess.SubprocessError, OSError) as exc:
            logger.warning("bluetoothctl scrape failed: %s", exc)
    elif system == "Darwin":
        # macOS has no userland-visible classic-BT API that python-escpos
        # can drive — IOBluetooth is Objective-C only. Skip with a log.
        logger.debug("bluetooth discovery skipped on macOS (no BlueZ)")
    return found


def discover_all(usb_report: Optional[dict] = None) -> list[PrinterDescriptor]:
    """Aggregate every transport into one list.

    Each transport is wrapped — a failure in one shouldn't sink the
    whole scan. On Termux/Android pyusb can't reach the system USB
    stack (NoBackendError); on a machine without a network stack
    zeroconf throws; bluetoothctl may be missing. None of those are
    operator-actionable from the dashboard, and 500 on Discover is a
    worse UX than "nothing found yet — plug your printer in."
    """
    out: list[PrinterDescriptor] = []
    for transport_name, fn, is_usb in (
        ("Windows spooler", discover_windows_printers, False),  # no-op off Windows
        ("USB", lambda: discover_usb(report=usb_report), True),
        ("network", discover_network, False),
        ("Bluetooth", discover_bluetooth, False),
    ):
        try:
            out.extend(fn())
        except Exception as exc:  # noqa: BLE001 — keep going on any failure
            logger.warning(
                "%s discovery failed: %s (continuing with other transports)",
                transport_name,
                exc,
            )
            if is_usb and usb_report is not None:
                # `usb.core.find` can fail before a single device is walked
                # (no libusb backend, for one). Saying nothing here would let
                # the caller show the scan that came before as if it were this
                # one (found by review).
                usb_report.update({
                    "seen": 0, "matched": 0, "skipped": [], "skipped_total": 0,
                    "error": str(exc),
                })
    return out
