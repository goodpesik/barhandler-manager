"""Talking back to Zebra printers: language probe and pre-job status.

Only where a back channel exists (USB, network raw 9100). The Windows
spooler is write-only; there the language comes from the driver name
(`printer_models.zebra_language_for`).

- `~HI` (ZPL host identification) answers `<STX>MODEL,Vxx,dpm,mem<ETX>`.
- `UQ` (EPL2) answers ASCII configuration lines.
- `~HS` (ZPL host status) answers three `<STX>...<ETX><CR><LF>` strings;
  string 1 field 2 = paper out, field 3 = pause; string 2 field 3 = head up.

An ESC/POS or TSPL printer answers none of these, so no answer means
"not a Zebra" for the probe, and "status unknown" for `~HS`.
"""

from __future__ import annotations

import logging
import socket
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

STX, ETX = b"\x02", b"\x03"
HOST_IDENTIFICATION = b"~HI"
HOST_STATUS = b"~HS"
# Leading CRLF ends the partial line an EPL2 printer holds after `~HI`.
EPL_CONFIGURATION = b"\r\nUQ\r\n"

PROBE_WAIT_S = 1.5
STATUS_WAIT_S = 2.0

# `exchange(data, wait_s)` writes `data` and returns what came back.
Exchange = Callable[[bytes, float], bytes]


@dataclass(frozen=True)
class ZebraStatus:
    paper_out: bool
    paused: bool
    head_open: bool


def _framed_strings(reply: bytes) -> list[list[str]]:
    """The comma-separated fields of every `<STX>...<ETX>` string."""
    out: list[list[str]] = []
    pos = 0
    while True:
        start = reply.find(STX, pos)
        if start == -1:
            return out
        end = reply.find(ETX, start + 1)
        if end == -1:
            return out
        text = reply[start + 1:end].decode("ascii", "replace")
        out.append([f.strip() for f in text.split(",")])
        pos = end + 1


def is_zpl_identification(reply: bytes) -> bool:
    """A `~HI` answer: one framed string with model and firmware fields."""
    strings = _framed_strings(reply)
    return bool(strings) and len(strings[0]) >= 2 and bool(strings[0][0])


def is_epl_configuration(reply: bytes) -> bool:
    """A `UQ` answer: printable configuration text."""
    text = reply.strip()
    return len(text) >= 4 and all(b in b"\r\n\t" or 0x20 <= b < 0x7F for b in text)


def parse_host_status(reply: bytes) -> Optional[ZebraStatus]:
    """`~HS` answer → flags; None when the answer is missing or malformed."""
    strings = _framed_strings(reply)
    if len(strings) < 2 or len(strings[0]) < 3 or len(strings[1]) < 3:
        return None
    first, second = strings[0], strings[1]
    return ZebraStatus(
        paper_out=first[1] == "1",
        paused=first[2] == "1",
        head_open=second[2] == "1",
    )


def status_problem(status: ZebraStatus) -> Optional[tuple[str, str]]:
    """(code, reason) when the printer cannot print, None when it can.

    The codes are the ones the till already shows for other printers
    (`out_of_paper`, `cover_open`); a paused Zebra gets `printer_paused`.
    """
    if status.paper_out:
        return "out_of_paper", "the label printer is out of labels"
    if status.head_open:
        return "cover_open", "the label printer head is open"
    if status.paused:
        return "printer_paused", (
            "the label printer is paused: press its Feed button once to resume"
        )
    return None


def probe_label_language(exchange: Exchange) -> Optional[str]:
    """`"zpl"`, `"epl"` or None (no Zebra answered)."""
    try:
        reply = exchange(HOST_IDENTIFICATION, PROBE_WAIT_S)
        if is_zpl_identification(reply):
            logger.info("label language probe: ~HI answered (%s)", _first_field(reply))
            return "zpl"
        reply = exchange(EPL_CONFIGURATION, PROBE_WAIT_S)
        if is_epl_configuration(reply):
            logger.info("label language probe: UQ answered")
            return "epl"
    except Exception as exc:  # noqa: BLE001 — socket / pyusb errors vary
        logger.warning("label language probe failed: %s", exc)
        return None
    logger.info("label language probe: no Zebra answer")
    return None


def _first_field(reply: bytes) -> str:
    strings = _framed_strings(reply)
    return strings[0][0] if strings and strings[0] else "?"


def read_reply(recv: Callable[[], bytes], wait_s: float) -> bytes:
    """Collect what arrives within `wait_s`; stop after the first quiet read
    once something has come. `recv` returns b"" on its own timeout."""
    deadline = time.monotonic() + wait_s
    data = b""
    while time.monotonic() < deadline:
        chunk = recv()
        if not chunk:
            if data:
                break
            continue
        data += chunk
    return data


def socket_exchange(sock: socket.socket) -> Exchange:
    """Exchange over an open socket; restores the socket's own timeout."""

    def _exchange(data: bytes, wait_s: float) -> bytes:
        previous = sock.gettimeout()
        sock.settimeout(0.3)

        def _recv() -> bytes:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                return b""
            if not chunk:
                # The peer closed; wait out the rest without spinning.
                time.sleep(0.05)
            return chunk

        try:
            sock.sendall(data)
            return read_reply(_recv, wait_s)
        finally:
            sock.settimeout(previous)

    return _exchange


def usb_exchange(device, in_ep: int, out_ep: int) -> Exchange:
    """Exchange over an open pyusb device."""

    def _exchange(data: bytes, wait_s: float) -> bytes:
        device.write(out_ep, data, int(wait_s * 1000))

        def _recv() -> bytes:
            try:
                return bytes(device.read(in_ep, 512, 300))
            except Exception:  # noqa: BLE001 — pyusb raises USBTimeoutError on silence
                return b""

        return read_reply(_recv, wait_s)

    return _exchange


def probe_descriptor(descriptor) -> Optional[str]:
    """Probe a discovered network or USB printer before it is registered."""
    transport = getattr(descriptor.transport, "value", descriptor.transport)
    if transport == "network" and descriptor.network is not None:
        try:
            with socket.create_connection(
                (descriptor.network.host, descriptor.network.port), timeout=2.0,
            ) as sock:
                return probe_label_language(socket_exchange(sock))
        except OSError as exc:
            logger.warning("label language probe: cannot reach %s:%s (%s)",
                           descriptor.network.host, descriptor.network.port, exc)
            return None
    if transport == "usb" and descriptor.usb is not None:
        usb = descriptor.usb
        try:
            from escpos.printer import Usb

            handle = Usb(
                idVendor=usb.vendor_id, idProduct=usb.product_id,
                in_ep=usb.in_ep, out_ep=usb.out_ep, timeout=2000,
            )
            device = handle.device  # opens and claims the device
        except Exception as exc:  # noqa: BLE001 — busy / no backend / gone
            logger.warning("label language probe: cannot open USB %04x:%04x (%s)",
                           usb.vendor_id, usb.product_id, exc)
            return None
        try:
            return probe_label_language(usb_exchange(device, usb.in_ep, usb.out_ep))
        finally:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass
    return None
