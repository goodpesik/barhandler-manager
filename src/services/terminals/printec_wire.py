"""Printec PosAPI LAN wire format — pure encode/decode, no sockets.

A terminal running Printec's USO payment application (PUMB and other banks
that ship Printec terminals) listens on a plain TCP port (5001 by default)
and speaks the framing below. The layout was reconstructed from Printec's
own PosAPI v1.39 specification (operations, parameter names, response
codes) together with the byte format its client library writes; it has not
yet been confirmed against a live terminal, so `terminal_probe_protocol`
with `protocol=printec` is the first check on a new install.

Frame (every field ASCII except TYPE)::

    TYPE  1 byte   0x05 link open, 0x01 data, 0x06 ACK, 0x15 NAK
    LEN   4 hex    len(PAYLOAD) + 16
    VER   "03"
    DIR   1 digit  "1" host -> terminal, "2" terminal -> host
    SESS  6 digits picked by the host per connection, echoed by the terminal
    SEQ   3 digits the sender's counter 1..999; an ACK carries the SEQ it acknowledges
    PAYLOAD
    CRC   4 hex    CRC-16 (poly 0x8005, MSB first, init 0) over TYPE..PAYLOAD,
                   the two bytes swapped

Payload of a data frame: a 4-hex code (the action in a request, the
response code in a reply), then the parameters sorted by key, each as a
12-byte space-padded key, a 4-hex value length and the value in the OEM
code page (CP866 with the Ukrainian letters, CP1125).
The link-open and ACK frames carry the payload "0000".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import IntEnum
from typing import Optional

FRAME_DATA = 0x01
FRAME_ENQ = 0x05
FRAME_ACK = 0x06
FRAME_NAK = 0x15
FRAME_TYPES = frozenset({FRAME_DATA, FRAME_ENQ, FRAME_ACK, FRAME_NAK})

PROTOCOL_VERSION = b"03"
DIRECTION_HOST = 1
DIRECTION_TERMINAL = 2

#: Payload of the link-open and ACK/NAK frames.
LINK_PAYLOAD = b"0000"
#: TYPE + LEN: what has to be read before the rest of a frame can be sized.
HEADER_LEN = 5
#: VER + DIR + SESS + SEQ + CRC on top of the payload — the "+16" of LEN.
LEN_OVERHEAD = 16
MIN_FRAME_LEN = HEADER_LEN + LEN_OVERHEAD + len(LINK_PAYLOAD)
#: Longest LEN the 4 hex digits can carry.
MAX_LEN = 0xFFFF

KEY_WIDTH = 12
#: The OEM code page of a Ukrainian Windows (CharToOemBuff on the vendor side):
#: CP866 plus the Ukrainian letters Ґ Є І Ї, which plain CP866 cannot carry.
TEXT_ENCODING = "cp1125"
MAX_SEQ = 999
MAX_SESSION = 999_999
#: A long reply is split over several data frames; every part but the last
#: carries this key.
CONTINUED_KEY = "not_last_msg"

_HEX_RE = re.compile(rb"[0-9A-Fa-f]+")
_DEC_RE = re.compile(rb"-?[0-9]+")


class Action(IntEnum):
    """Request codes this adapter sends (PosAPI ACTION_*)."""

    BREAK = 0x001
    STATUS = 0x003
    HOST_ECHO_TEST = 0x005
    PAYMENT = 0x103
    REVERSAL = 0x104
    RETURN = 0x105
    PARTIAL_REVERSAL = 0x108
    CLOSE_DAY = 0x301
    POS_INFO = 0x503


class Response(IntEnum):
    """Reply codes a terminal sends (PosAPI RESP_*)."""

    ERROR = 0
    BREAK = 1
    TIMEOUT = 2
    CONFIRM = 3
    DECLINE = 4
    MESSAGE = 5
    INPUT = 6
    IDENTIFIER = 7
    KEEPALIVE = 8
    WRONG_MAC = 9


#: Replies that end an operation.
FINAL_RESPONSES = frozenset({
    Response.CONFIRM, Response.DECLINE, Response.BREAK,
    Response.ERROR, Response.WRONG_MAC,
})
#: Replies that only report progress; the operation goes on after them.
PROGRESS_RESPONSES = frozenset({
    Response.MESSAGE, Response.IDENTIFIER, Response.KEEPALIVE,
})


class FrameError(ValueError):
    """Bytes that are not a valid PosAPI frame or payload."""


@dataclass(frozen=True)
class Frame:
    kind: int
    direction: int
    session: int
    seq: int
    payload: bytes


def _crc_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x8005) if crc & 0x8000 else (crc << 1)
        table.append(crc & 0xFFFF)
    return tuple(table)


_CRC_TABLE = _crc_table()


def crc16(data: bytes) -> int:
    """CRC-16/UMTS of `data` with its two bytes swapped, as the wire wants it."""
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFF) ^ _CRC_TABLE[((crc >> 8) ^ byte) & 0xFF]
    return ((crc & 0xFF) << 8) | (crc >> 8)


def build_frame(
    kind: int, session: int, seq: int, payload: bytes,
    *, direction: int = DIRECTION_HOST,
) -> bytes:
    if kind not in FRAME_TYPES:
        raise ValueError(f"unknown frame type {kind:#04x}")
    if not 0 < session <= MAX_SESSION:
        raise ValueError(f"session {session} out of range")
    if not 0 <= seq <= MAX_SEQ:
        raise ValueError(f"sequence {seq} out of range")
    length = len(payload) + LEN_OVERHEAD
    if length > MAX_LEN:
        raise ValueError(f"payload of {len(payload)} bytes does not fit a frame")
    body = (
        bytes([kind]) + b"%04X" % length + PROTOCOL_VERSION
        + b"%d" % direction + b"%06d" % session + b"%03d" % seq + payload
    )
    return body + b"%04X" % crc16(body)


def _hex(field: bytes, what: str) -> int:
    if not _HEX_RE.fullmatch(field):
        raise FrameError(f"{what} is not hex: {field!r}")
    return int(field, 16)


def _dec(field: bytes, what: str) -> int:
    if not _DEC_RE.fullmatch(field):
        raise FrameError(f"{what} is not a number: {field!r}")
    return int(field)


def frame_length(header: bytes) -> int:
    """Bytes still to read after the 5-byte header of a frame."""
    if len(header) != HEADER_LEN:
        raise FrameError("short frame header")
    if header[0] not in FRAME_TYPES:
        raise FrameError(f"unknown frame type {header[0]:#04x}")
    length = _hex(header[1:5], "frame length")
    if length < LEN_OVERHEAD + len(LINK_PAYLOAD):
        raise FrameError(f"frame length {length} too small")
    return length


def parse_frame(raw: bytes) -> Frame:
    if len(raw) < MIN_FRAME_LEN:
        raise FrameError(f"frame of {len(raw)} bytes is too short")
    length = frame_length(raw[:HEADER_LEN])
    if len(raw) != length + HEADER_LEN:
        raise FrameError(f"frame length {length} does not match {len(raw)} bytes")
    body = raw[:length + 1]
    if _hex(raw[length + 1:], "crc") != crc16(body):
        raise FrameError("crc mismatch")
    if raw[5:7] != PROTOCOL_VERSION:
        raise FrameError(f"protocol version {raw[5:7]!r}")
    return Frame(
        kind=raw[0],
        direction=_dec(raw[7:8], "direction"),
        session=_dec(raw[8:14], "session"),
        seq=_dec(raw[14:17], "sequence"),
        payload=raw[17:length + 1],
    )


def encode_payload(code: int, params: dict[str, str]) -> bytes:
    out = b"%04X" % code
    for key in sorted(params):
        name = key.encode("ascii")
        if len(name) > KEY_WIDTH:
            raise ValueError(f"key {key!r} is longer than {KEY_WIDTH} bytes")
        value = str(params[key]).encode(TEXT_ENCODING)
        if len(value) > MAX_LEN:
            raise ValueError(f"value of {key!r} is too long")
        out += name.ljust(KEY_WIDTH) + b"%04X" % len(value) + value
    return out


def decode_payload(payload: bytes) -> tuple[int, dict[str, str]]:
    if len(payload) < 4:
        raise FrameError("payload has no code")
    code = _hex(payload[:4], "payload code")
    params: dict[str, str] = {}
    pos = 4
    while pos < len(payload):
        head_end = pos + KEY_WIDTH + 4
        if head_end > len(payload):
            raise FrameError("truncated parameter header")
        key = payload[pos:pos + KEY_WIDTH].decode("ascii", "replace").rstrip()
        size = _hex(payload[pos + KEY_WIDTH:head_end], "parameter length")
        if head_end + size > len(payload):
            raise FrameError(f"parameter {key!r} runs past the payload")
        params[key] = payload[head_end:head_end + size].decode(TEXT_ENCODING, "replace")
        pos = head_end + size
    return code, params


#: Values never written to a log: card data, cardholder data, keys. The PAN
#: keeps its last four digits.
SENSITIVE_KEYS = frozenset({
    "card_pan", "card_exp", "card_holder", "track1", "track2", "track3",
    "card_cvv2", "pan_sha256", "card_id_nmb", "verif_code", "verif_ncode",
    "mac_key",
})
_PAN_KEPT_DIGITS = 4


def _mask(key: str, value: bytes) -> bytes:
    kept = _PAN_KEPT_DIGITS if key == "card_pan" and len(value) > _PAN_KEPT_DIGITS * 2 else 0
    return b"*" * (len(value) - kept) + (value[-kept:] if kept else b"")


def masked_payload(payload: bytes) -> Optional[bytes]:
    """The payload with every sensitive value starred out, same length.
    None when the payload cannot be walked (then none of it may be logged)."""
    try:
        decode_payload(payload)
    except FrameError:
        return None
    out = bytearray(payload[:4])
    pos = 4
    while pos < len(payload):
        head_end = pos + KEY_WIDTH + 4
        key = payload[pos:pos + KEY_WIDTH].decode("ascii", "replace").rstrip()
        size = int(payload[pos + KEY_WIDTH:head_end], 16)
        value = payload[head_end:head_end + size]
        out += payload[pos:head_end] + (_mask(key, value) if key in SENSITIVE_KEYS else value)
        pos = head_end + size
    return bytes(out)


def describe_frame(raw: bytes) -> str:
    """A frame as hex for a diagnostic log, card data masked. A frame whose
    payload cannot be walked is shown up to the payload only."""
    head = raw[:17]
    payload = raw[17:-4] if len(raw) >= MIN_FRAME_LEN else b""
    masked = masked_payload(payload) if payload else b""
    if masked is None:
        return f"{head.hex()} <payload of {len(payload)} bytes not shown>"
    return (head + masked + raw[len(head) + len(payload):]).hex()


def next_seq(seq: int) -> int:
    """The sender's next sequence number: 1..999, then back to 1."""
    return seq % MAX_SEQ + 1


def response_name(code: int) -> str:
    try:
        return Response(code).name
    except ValueError:
        return f"UNKNOWN_{code}"


__all__ = [
    "Action",
    "Response",
    "Frame",
    "FrameError",
    "FRAME_DATA",
    "FRAME_ENQ",
    "FRAME_ACK",
    "FRAME_NAK",
    "FINAL_RESPONSES",
    "PROGRESS_RESPONSES",
    "CONTINUED_KEY",
    "HEADER_LEN",
    "LINK_PAYLOAD",
    "build_frame",
    "crc16",
    "decode_payload",
    "describe_frame",
    "encode_payload",
    "frame_length",
    "next_seq",
    "parse_frame",
    "response_name",
]
