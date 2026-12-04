"""Printec PosAPI adapter — a Printec terminal (PUMB and other Printec banks)
reached directly over the LAN, no bridge in between.

One operation is one TCP session (wire format in `printec_wire`):

1. connect, send the link-open frame, wait up to 3 s for its ACK;
2. send the request as a data frame, wait for its ACK;
3. read the terminal's data frames, ACKing each one: progress messages
   (MESSAGE, KEEPALIVE), the transaction identifier (IDENTIFIER — the
   terminal's own id of the operation, kept for recovery), and finally
   CONFIRM, DECLINE or BREAK. The final answer can take about two minutes
   while the cardholder deals with the card.

Recovery after a dropped link: the terminal journals every successful
operation of the day by its transaction id, and STATUS with that id returns
the journalled result. The id only reaches us in the IDENTIFIER message of
the operation itself, so it is remembered per terminal and per our
transaction uid for `get_last_result` — in a file (`use_recovery_file`),
written BEFORE the IDENTIFIER is acknowledged: the terminal goes to the bank
only after that ACK, so a restart can never lose the id of an operation that
may have moved money.

"Merchant" on this adapter is the Printec authorization profile (the
processing centre's terminal id, e.g. "P0006366"): needed only when the
terminal is set up for several hosts, sent as `profile`.
"""

from __future__ import annotations

import asyncio
import logging
import json
import random
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from src.models.terminal import (
    AcquirerResult,
    ChargeRequest,
    RefundRequest,
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalTransport,
    make_network_terminal_id,
)
from src.devices.station_text import write_station_json
from src.services.terminals.base import (
    MerchantInfo,
    TerminalAdapter,
    TerminalUnavailable,
)
from src.services.terminals.printec_wire import (
    CONTINUED_KEY,
    FINAL_RESPONSES,
    FRAME_ACK,
    FRAME_DATA,
    FRAME_ENQ,
    FRAME_NAK,
    HEADER_LEN,
    LINK_PAYLOAD,
    Action,
    Frame,
    FrameError,
    Response,
    build_frame,
    decode_payload,
    describe_frame,
    encode_payload,
    frame_length,
    next_seq,
    parse_frame,
    response_name,
)

logger = logging.getLogger(__name__)

DEFAULT_TCP_PORT = 5001
CONNECT_TIMEOUT_S = 3.0
#: How long the terminal has to ACK our link-open and request frames.
ACK_TIMEOUT_S = 3.0
#: Card operations: the cardholder may take a minute or more on chip + PIN.
CARD_ANSWER_TIMEOUT_S = 120.0
#: A KEEPALIVE says the terminal is still working: the wait for the final
#: answer is pushed to at least this far ahead of it...
KEEPALIVE_EXTENSION_S = 30.0
#: ...but never more than this past the original deadline.
MAX_KEEPALIVE_EXTRA_S = 120.0
#: Time given to the best-effort BREAK sent when a session fails after the
#: request was written.
BREAK_ON_GIVE_UP_S = 1.0
#: Close day talks to every bank host the terminal is set up for.
CLOSE_DAY_TIMEOUT_S = 180.0
SERVICE_ANSWER_TIMEOUT_S = 30.0
#: Damaged frames we NAK before giving up on the session.
MAX_BAD_FRAMES = 3
#: Our transaction uids remembered for recovery; older ones are dropped.
MAX_REMEMBERED_UIDS = 200
#: The frame log switches itself off after this long, so a forgotten switch
#: does not keep logging every operation of the shop.
FRAME_LOG_TTL_S = 2 * 3600.0

REFUND_OPERATIONS = ("Refund", "Void", "PartialVoid")


class _LinkFailure(Exception):
    """A session went wrong; `code` becomes `TerminalUnavailable.code`."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Answer:
    """The final reply of one operation."""

    code: int
    params: dict[str, str]
    trans_id: Optional[str] = None


@dataclass
class LinkCheck:
    """What the link-open exchange showed — ping, probe and diagnostics."""

    acknowledged: bool
    reply_hex: Optional[str] = None
    error: Optional[str] = None
    code: Optional[str] = None
    reply: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "acknowledged": self.acknowledged,
            "reply_hex": self.reply_hex,
            "reply": self.reply,
            "error": self.error,
            "code": self.code,
        }


def _address_key(address: tuple[str, int]) -> str:
    return f"{address[0]}:{address[1]}"


def _parse_address_key(key: object) -> Optional[tuple[str, int]]:
    """`host:port` back to an address; None when it is not one."""
    host, _, port = str(key).rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def _is_id(value: object) -> bool:
    """A terminal transaction id as we store it: a non-empty string or number."""
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, str)) and str(value).strip() != ""


@dataclass
class _Recovery:
    """Terminal transaction ids seen in IDENTIFIER messages.

    Kept in `path` when one is set, so `get_last_result` still knows the id
    after a restart. A file that cannot be written does not stop the sale:
    the id is kept in memory and the failure is logged at ERROR."""

    path: Optional[Path] = None
    last_by_address: dict[tuple[str, int], str] = field(default_factory=dict)
    by_uid: "OrderedDict[str, str]" = field(default_factory=OrderedDict)

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            stored = json.loads(self.path.read_text(encoding="utf-8"))
            by_uid_raw = stored.get("by_uid") or {}
            last_raw = stored.get("last_by_address") or {}
            if not isinstance(by_uid_raw, dict) or not isinstance(last_raw, dict):
                raise ValueError("by_uid and last_by_address must be objects")
        except Exception as exc:  # noqa: BLE001 — a bad file must not stop the start
            logger.warning(
                "[printec] %s unreadable, recovery starts empty: %s", self.path, exc,
            )
            return
        # One bad entry costs only that entry: the others still let a payment
        # cut off by the restart be checked on the terminal.
        by_uid = {}
        for uid, trans_id in by_uid_raw.items():
            if _is_id(trans_id):
                by_uid[str(uid)] = str(trans_id)
            else:
                logger.warning(
                    "[printec] %s: recovery entry for uid %s skipped, bad id %r",
                    self.path, uid, trans_id,
                )
        last = {}
        for key, trans_id in last_raw.items():
            address = _parse_address_key(key)
            if address is not None and _is_id(trans_id):
                last[address] = str(trans_id)
            else:
                logger.warning(
                    "[printec] %s: recovery entry for terminal %r skipped, "
                    "bad address or id", self.path, key,
                )
        self.by_uid = OrderedDict(by_uid)
        self.last_by_address = last
        logger.info(
            "[printec] recovery ids loaded: %d operation(s) from %s",
            len(self.by_uid), self.path,
        )

    def _save(self) -> None:
        if self.path is None:
            return
        payload = {
            "by_uid": dict(self.by_uid),
            "last_by_address": {_address_key(a): t for a, t in self.last_by_address.items()},
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_station_json(self.path, payload)
        except Exception as exc:  # noqa: BLE001 — see the class docstring
            logger.error(
                "[printec] terminal transaction id not written to %s, held in "
                "memory only — after a restart the operation can only be "
                "checked at the terminal: %s", self.path, exc,
            )

    def remember(self, address: tuple[str, int], uid: Optional[str], trans_id: str) -> None:
        self.last_by_address[address] = trans_id
        if uid:
            self.by_uid[uid] = trans_id
            self.by_uid.move_to_end(uid)
            while len(self.by_uid) > MAX_REMEMBERED_UIDS:
                self.by_uid.popitem(last=False)
        self._save()

    def lookup(self, address: tuple[str, int], uid: Optional[str]) -> Optional[str]:
        """The id to ask STATUS about. A uid we never saw has no id: falling
        back to the terminal's last one would answer for another payment."""
        if uid:
            return self.by_uid.get(uid)
        return self.last_by_address.get(address)


_RECOVERY = _Recovery()


def use_recovery_file(path: Path) -> None:
    """Keep the recovery ids in `path` and read back what it holds."""
    global _RECOVERY
    recovery = _Recovery(path=path)
    recovery.load()
    _RECOVERY = recovery


#: The session currently running on each terminal, so `cancel()` (a separate
#: request) can send BREAK inside it.
_ACTIVE_LINKS: dict[tuple[str, int], "_Link"] = {}
#: Terminals whose every frame is logged (card data masked), with the moment
#: the logging ends — switched by the `terminal_debug_log` diagnostic. In
#: memory: a restart switches it off, and so does `FRAME_LOG_TTL_S`.
_FRAME_LOG: dict[tuple[str, int], float] = {}


def set_frame_logging(host: str, port: int, enabled: bool) -> None:
    if enabled:
        _FRAME_LOG[(host, port)] = time.monotonic() + FRAME_LOG_TTL_S
    else:
        _FRAME_LOG.pop((host, port), None)
    logger.info(
        "[printec] %s:%s frame logging %s", host, port,
        f"on for {FRAME_LOG_TTL_S:.0f} s" if enabled else "off",
    )


def frame_logging_enabled(host: str, port: int) -> bool:
    until = _FRAME_LOG.get((host, port))
    if until is None:
        return False
    if time.monotonic() < until:
        return True
    _FRAME_LOG.pop((host, port), None)
    logger.info("[printec] %s:%s frame logging off: its time ran out", host, port)
    return False


def _log_frame(address: tuple[str, int], direction: str, raw: bytes) -> None:
    if frame_logging_enabled(*address):
        logger.info("[printec] %s:%s %s %s", address[0], address[1], direction, describe_frame(raw))


def _new_session() -> int:
    return random.randint(1, 32767)


async def _read_raw_frame(reader: asyncio.StreamReader, timeout: float) -> bytes:
    async def _read() -> bytes:
        header = await reader.readexactly(HEADER_LEN)
        rest = await reader.readexactly(frame_length(header))
        return header + rest

    return await asyncio.wait_for(_read(), timeout=timeout)


def _seq_of(raw: bytes) -> int:
    """Best-effort sequence of a damaged frame, for the NAK."""
    seq = raw[14:17]
    return int(seq) if seq.isdigit() else 0


def _merge_parts(into: dict[str, str], part: dict[str, str]) -> None:
    for key, value in part.items():
        if key != CONTINUED_KEY:
            into[key] = into.get(key, "") + value


class _Link:
    """One PosAPI session over an open TCP connection."""

    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        session: int, label: str, address: tuple[str, int],
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.session = session
        self.label = label
        self.address = address
        self._seq = 0

    async def _write(self, kind: int, seq: int, payload: bytes) -> None:
        raw = build_frame(kind, self.session, seq, payload)
        _log_frame(self.address, "sent", raw)
        self.writer.write(raw)
        await self.writer.drain()

    async def _read_raw(self, timeout: float) -> bytes:
        raw = await _read_raw_frame(self.reader, timeout)
        _log_frame(self.address, "received", raw)
        return raw

    def _take_seq(self) -> int:
        self._seq = next_seq(self._seq)
        return self._seq

    def _check_session(self, frame: Frame) -> None:
        if frame.session != self.session:
            raise _LinkFailure(
                f"session out of sync: sent {self.session}, got {frame.session}",
                "protocol_error",
            )

    async def _read_frame(self, timeout: float) -> Frame:
        raw = await self._read_raw(timeout)
        frame = parse_frame(raw)
        self._check_session(frame)
        return frame

    async def _await_ack(self, seq: int, what: str, *, seq_must_match: bool = True) -> None:
        frame = await self._read_frame(ACK_TIMEOUT_S)
        if frame.kind == FRAME_ACK and frame.seq == seq:
            return
        if frame.kind == FRAME_ACK and not seq_must_match:
            # A PUMB Saturn1000 ACKs the request (our seq 2) with seq 1, and
            # Printec's own client library takes any ACK of this session as
            # the request's: its sender checks only the frame type. CRC and
            # session are already checked by `_read_frame`.
            logger.info(
                "[printec] %s ACK of the %s frame carries seq %s (sent %s), taken",
                self.label, what, frame.seq, seq,
            )
            return
        if frame.kind == FRAME_NAK:
            raise _LinkFailure(f"terminal refused the {what} frame (NAK)", "link_refused")
        raise _LinkFailure(
            f"expected ACK of the {what} frame, got type {frame.kind:#04x} seq {frame.seq}",
            "protocol_error",
        )

    async def open(self) -> None:
        seq = self._take_seq()
        await self._write(FRAME_ENQ, seq, LINK_PAYLOAD)
        await self._await_ack(seq, "link-open")

    async def send_request(
        self, action: int, params: dict[str, str], on_written: Callable[[], None],
    ) -> None:
        seq = self._take_seq()
        await self._write(FRAME_DATA, seq, encode_payload(action, params))
        # From here a cancel can interrupt the operation, even before its ACK.
        on_written()
        await self._await_ack(seq, "request", seq_must_match=False)

    async def send_break(self) -> None:
        """ACTION_BREAK inside this session; its ACK is skipped by `collect`."""
        await self._write(FRAME_DATA, self._take_seq(), encode_payload(Action.BREAK, {}))

    async def break_on_give_up(self) -> bool:
        """Best-effort BREAK when the session fails after the request was
        written, so the terminal does not take a card for an operation the
        register already treats as failed. Whether it took effect is
        unknown. Never raises an ordinary error, so the original failure
        reaches the caller; a cancellation still propagates."""
        try:
            await asyncio.wait_for(self.send_break(), timeout=BREAK_ON_GIVE_UP_S)
        except Exception as exc:  # noqa: BLE001 - must not replace the original failure
            logger.warning("[printec] %s BREAK after the failure not sent (%r)", self.label, exc)
            return False
        logger.info("[printec] %s BREAK sent after the failure", self.label)
        return True

    async def _ack(self, frame: Frame) -> None:
        await self._write(FRAME_ACK, frame.seq, LINK_PAYLOAD)

    async def _reject_damaged(self, raw_seq: int, bad_frames: int, exc: FrameError) -> None:
        if bad_frames > MAX_BAD_FRAMES:
            raise exc
        logger.warning("[printec] %s damaged frame (%s), asking to resend", self.label, exc)
        await self._write(FRAME_NAK, raw_seq, LINK_PAYLOAD)

    async def _next_data_frame(self, deadline: float) -> Frame:
        """The next data frame of the terminal, NOT yet ACKed — the caller
        ACKs it once it has dealt with it. Our own BREAK's ACK and damaged
        frames (NAKed) are consumed here."""
        loop = asyncio.get_running_loop()
        bad_frames = 0
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            raw = await self._read_raw(remaining)
            try:
                frame = parse_frame(raw)
            except FrameError as exc:
                bad_frames += 1
                await self._reject_damaged(_seq_of(raw), bad_frames, exc)
                continue
            self._check_session(frame)
            if frame.kind == FRAME_DATA:
                return frame
            if frame.kind == FRAME_NAK:
                logger.warning("[printec] %s terminal refused our frame seq %s", self.label, frame.seq)

    async def collect(
        self, timeout: float, on_identifier: Callable[[str], None],
    ) -> Answer:
        """Read until the final answer, reacting to progress on the way."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        latest_deadline = deadline + MAX_KEEPALIVE_EXTRA_S
        parts: dict[str, str] = {}
        last_seq: Optional[int] = None
        trans_id: Optional[str] = None
        while True:
            frame = await self._next_data_frame(deadline)
            if frame.seq == last_seq:
                # Resent because our ACK was lost; already handled.
                await self._ack(frame)
                continue
            last_seq = frame.seq
            code, params = decode_payload(frame.payload)
            _merge_parts(parts, params)
            if CONTINUED_KEY in params:
                await self._ack(frame)
                continue
            params, parts = parts, {}
            if code == Response.IDENTIFIER:
                trans_id = params.get("receipt") or trans_id
                if trans_id:
                    # Recorded before the ACK: the terminal goes to the bank
                    # only once the IDENTIFIER is delivered.
                    on_identifier(trans_id)
            await self._ack(frame)
            if code in FINAL_RESPONSES:
                return Answer(code=code, params=params, trans_id=trans_id)
            if code == Response.IDENTIFIER:
                continue
            if code == Response.MESSAGE:
                logger.info(
                    "[printec] %s terminal says: %s %s", self.label,
                    params.get("msg_title", ""), params.get("msg_body", ""),
                )
            elif code == Response.KEEPALIVE:
                deadline = min(max(deadline, loop.time() + KEEPALIVE_EXTENSION_S), latest_deadline)
                logger.info("[printec] %s terminal is still working (KEEPALIVE)", self.label)
            elif code == Response.TIMEOUT:
                # The specification: a timeout reply means «ask again», the
                # operation goes on.
                logger.info("[printec] %s terminal reported a timeout, waiting on", self.label)
            else:
                # INPUT and anything unknown: we cannot answer it, and the
                # protocol says to interrupt the operation instead.
                logger.warning(
                    "[printec] %s cannot answer %s, sending BREAK",
                    self.label, response_name(code),
                )
                await self.send_break()


async def _close(writer: asyncio.StreamWriter) -> None:
    # Both halves inside the guard: raising from here would replace an
    # answer the terminal already gave about money that has moved.
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:  # noqa: BLE001 — close may double-fault
        pass


async def _connect(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    try:
        return await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=CONNECT_TIMEOUT_S,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise TerminalUnavailable(
            f"cannot connect to terminal {host}:{port}: {exc!r}",
            code="unreachable", nothing_sent=True,
        ) from exc


def _failure(exc: BaseException) -> tuple[str, str]:
    """(code, message) for a failure inside a session."""
    if isinstance(exc, _LinkFailure):
        return exc.code, str(exc)
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout", "terminal did not answer in time"
    if isinstance(exc, FrameError):
        return "protocol_error", f"malformed frame: {exc}"
    return "unreachable", f"connection lost: {exc!r}"


_SESSION_ERRORS = (
    _LinkFailure, asyncio.TimeoutError, FrameError,
    asyncio.IncompleteReadError, OSError,
)


async def run_session(
    address: tuple[str, int], label: str, action: Action, params: dict[str, str],
    *, timeout: float, transaction_uid: Optional[str] = None,
) -> Answer:
    """Run one operation in its own session.

    Every failure before the request frame is written carries
    `nothing_sent`; from the request on, the money may have moved."""
    reader, writer = await _connect(*address)
    link = _Link(reader, writer, _new_session(), label, address)
    request_written = False
    try:
        await link.open()
        request_written = True
        await link.send_request(
            action, params, lambda: _ACTIVE_LINKS.__setitem__(address, link),
        )
        return await link.collect(
            timeout,
            lambda trans_id: _RECOVERY.remember(address, transaction_uid, trans_id),
        )
    except _SESSION_ERRORS as exc:
        code, message = _failure(exc)
        if request_written:
            # Whatever went wrong, the terminal may still be waiting for the
            # card: interrupt the operation before reporting the failure.
            sent = await link.break_on_give_up()
            message = (
                f"{message}; BREAK {'sent' if sent else 'not sent'} — the "
                "operation may still have completed, check the terminal "
                "before charging again"
            )
        logger.warning(
            "[printec] %s %s failed code=%s request_sent=%s: %s",
            label, action.name, code, request_written, message,
        )
        raise TerminalUnavailable(
            message, code=code, nothing_sent=not request_written,
        ) from exc
    except (asyncio.CancelledError, Exception) as exc:
        # The caller went away (the till's request was cancelled) or the
        # driver itself failed: the terminal may still be waiting for the
        # card, so interrupt it too, then let the original error go on.
        if request_written:
            sent = await link.break_on_give_up()
            logger.warning(
                "[printec] %s %s stopped after the request (%r); BREAK %s",
                label, action.name, exc, "sent" if sent else "not sent",
            )
        raise
    finally:
        if _ACTIVE_LINKS.get(address) is link:
            del _ACTIVE_LINKS[address]
        await _close(writer)


def last_trans_id(host: str, port: int) -> Optional[str]:
    """The terminal's id of the last operation seen on it."""
    return _RECOVERY.lookup((host, port), None)


async def check_link(host: str, port: int, timeout: float = ACK_TIMEOUT_S) -> LinkCheck:
    """Send the link-open frame and report what came back. Never raises."""
    try:
        reader, writer = await _connect(host, port)
    except TerminalUnavailable as exc:
        return LinkCheck(acknowledged=False, error=str(exc), code=exc.code)
    session = _new_session()
    try:
        enq = build_frame(FRAME_ENQ, session, 1, LINK_PAYLOAD)
        _log_frame((host, port), "sent", enq)
        writer.write(enq)
        await writer.drain()
        raw = await _read_raw_frame(reader, timeout)
        _log_frame((host, port), "received", raw)
    except _SESSION_ERRORS as exc:
        code, message = _failure(exc)
        return LinkCheck(acknowledged=False, error=message, code=code)
    finally:
        await _close(writer)
    try:
        frame = parse_frame(raw)
    except FrameError as exc:
        return LinkCheck(False, raw.hex(), f"malformed reply: {exc}", "protocol_error")
    acknowledged = frame.kind == FRAME_ACK and frame.session == session
    return LinkCheck(
        acknowledged=acknowledged, reply_hex=raw.hex(),
        reply={
            "type": f"{frame.kind:#04x}", "direction": frame.direction,
            "session": frame.session, "sent_session": session,
            "seq": frame.seq, "payload": frame.payload.decode("ascii", "replace"),
        },
    )


def _parse_date_time(value: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.strptime(value or "", "%Y%m%d%H%M%S")
    except ValueError:
        return None


_STATUS_FOR_RESPONSE = {
    Response.CONFIRM: "ok",
    Response.DECLINE: "declined",
    Response.BREAK: "cancelled",
}
_RAW_RESULT = {Response.DECLINE: "DECLINED"}


def _value(params: dict[str, str], key: str) -> Optional[str]:
    """A reply field, None when absent or empty."""
    return params.get(key) or None


#: Personal data the terminal sends that the till has no use for.
_KEPT_BACK = frozenset({"card_holder", "pan_sha256"})


def result_from_answer(
    answer: Answer, *, transaction_uid: Optional[str] = None,
) -> AcquirerResult:
    """Map the final reply of a card operation onto `AcquirerResult`.

    ERROR and WRONG_MAC say nothing about the money and are raised, so the
    route keeps the operation's key."""
    status = _STATUS_FOR_RESPONSE.get(answer.code)
    if status is None:
        code = "wrong_mac" if answer.code == Response.WRONG_MAC else "terminal_error"
        raise TerminalUnavailable(
            f"terminal answered {response_name(answer.code)}", code=code,
        )
    p = answer.params
    vendor_data = {k: v for k, v in p.items() if k not in _KEPT_BACK}
    vendor_data["trans_id"] = p.get("receipt") or answer.trans_id
    refusal = {}
    if status == "declined":
        # A terminal DECLINE is a refusal by the terminal or the bank.
        refusal = {
            "error_code": _value(p, "status_code"),
            "error_message": _value(p, "status"),
        }
    return AcquirerResult(
        status=status,
        transaction_uid=transaction_uid,
        rrn=_value(p, "rrn"),
        auth_code=_value(p, "approval"),
        cardmask=_value(p, "card_pan"),
        paysys=_value(p, "payment_sys"),
        bank_name=_value(p, "bank_acquir"),
        terminal_id=_value(p, "terminal_id"),
        invoice_num=_value(p, "trans_rcpt"),
        payment_date=_parse_date_time(p.get("date_time")),
        raw_transaction_result=_RAW_RESULT.get(answer.code) or response_name(answer.code),
        response_code=_value(p, "host_code"),
        terminal_receipt=_value(p, "print"),
        vendor_data=vendor_data,
        **refusal,
    )


def _refund_request(request: RefundRequest) -> tuple[Action, dict[str, str]]:
    """Action and parameters for a refund; raises before anything is sent."""
    operation = request.extras.get("operation") or "Refund"
    if operation not in REFUND_OPERATIONS:
        raise TerminalUnavailable(
            f"unknown refund operation {operation!r}", code="bad_refund_operation",
        )
    amount = {"amount": str(request.amount_kopecks), "currency": request.currency}
    if operation == "Refund":
        params = dict(amount)
        if request.rrn:
            params["rrn"] = request.rrn
        return Action.RETURN, params
    if not request.invoice_num:
        raise TerminalUnavailable(
            "void needs the terminal receipt number", code="missing_invoice_num",
        )
    if operation == "Void":
        return Action.REVERSAL, {"trans_rcpt": request.invoice_num}
    return Action.PARTIAL_REVERSAL, {**amount, "trans_rcpt": request.invoice_num}


class PrintecPosApiAdapter(TerminalAdapter):
    """Printec PosAPI over a direct TCP connection to the terminal."""

    @classmethod
    async def probe(
        cls, host: str, port: int = DEFAULT_TCP_PORT,
    ) -> Optional[TerminalDescriptor]:
        check = await check_link(host, port, timeout=2.5)
        if not check.acknowledged:
            return None
        return TerminalDescriptor(
            id=make_network_terminal_id(host, port, None),
            transport=TerminalTransport.network,
            label=f"Printec PosAPI @ {host}",
            kind=TerminalKind.printec_pos,
            network=TerminalNetworkAddress(host=host, port=port),
        )

    # ----- plumbing ---------------------------------------------------

    def _addr(self) -> tuple[str, int]:
        net = self.descriptor.network
        if net is None:
            raise TerminalUnavailable(
                f"terminal {self.descriptor.id} has no network address",
                code="not_configured",
            )
        return net.host, net.port

    def _profile(self, requested: Optional[str]) -> dict[str, str]:
        profile = requested or self.registration.default_merchant_id
        return {"profile": profile} if profile else {}

    async def _exchange(
        self, action: Action, params: dict[str, str], *,
        timeout: float, transaction_uid: Optional[str] = None,
    ) -> Answer:
        return await run_session(
            self._addr(), self.descriptor.id, action, params,
            timeout=timeout, transaction_uid=transaction_uid,
        )

    async def _card_operation(
        self, action: Action, params: dict[str, str], amount: int,
        transaction_uid: Optional[str],
    ) -> AcquirerResult:
        logger.info(
            "[printec] %s %s starting: amount=%s uid=%s profile=%s",
            self.descriptor.id, action.name, amount, transaction_uid,
            params.get("profile"),
        )
        answer = await self._exchange(
            action, params, timeout=CARD_ANSWER_TIMEOUT_S,
            transaction_uid=transaction_uid,
        )
        result = result_from_answer(answer, transaction_uid=transaction_uid)
        logger.info(
            "[printec] %s %s finished: status=%s amount=%s rrn=%s auth=%s code=%s",
            self.descriptor.id, action.name, result.status, amount,
            result.rrn, result.auth_code, result.response_code or result.error_code,
        )
        return result

    # ----- adapter API ------------------------------------------------

    async def _ping_once(self) -> bool:
        check = await check_link(*self._addr())
        if check.code:
            raise TerminalUnavailable(check.error or "link check failed", code=check.code)
        return check.acknowledged

    async def get_info(self) -> dict:
        answer = await self._exchange(
            Action.POS_INFO, {}, timeout=SERVICE_ANSWER_TIMEOUT_S,
        )
        if answer.code != Response.CONFIRM:
            raise TerminalUnavailable(
                f"terminal answered {response_name(answer.code)} to POS_INFO",
                code="info_unavailable",
            )
        return answer.params

    async def list_merchants(self) -> list[MerchantInfo]:
        """No merchant list in the protocol: the configured profile, if any."""
        profile = self.registration.default_merchant_id
        return [MerchantInfo(merchant_id=profile, terminal_id=profile)] if profile else []

    async def charge(self, request: ChargeRequest) -> AcquirerResult:
        params = {
            "amount": str(request.amount_kopecks),
            "currency": request.currency,
            **self._profile(request.merchant_id),
        }
        return await self._card_operation(
            Action.PAYMENT, params, request.amount_kopecks, request.transaction_uid,
        )

    async def refund(self, request: RefundRequest) -> AcquirerResult:
        action, params = _refund_request(request)
        params.update(self._profile(request.merchant_id))
        return await self._card_operation(
            action, params, request.amount_kopecks, request.transaction_uid,
        )

    async def cancel(self) -> None:
        """BREAK inside the running session; the terminal may refuse it at a
        stage that can no longer be interrupted."""
        link = _ACTIVE_LINKS.get(self._addr())
        if link is None:
            logger.info("[printec] %s cancel: no operation in progress", self.descriptor.id)
            return
        try:
            await link.send_break()
            logger.info("[printec] %s cancel: BREAK sent", self.descriptor.id)
        except (OSError, ConnectionError) as exc:
            logger.warning("[printec] %s cancel: BREAK not sent (%r)", self.descriptor.id, exc)

    async def get_last_result(
        self, transaction_uid: Optional[str] = None,
    ) -> AcquirerResult:
        """STATUS by the terminal's id of the operation.

        Only CONFIRM says what happened: the operation is in the terminal's
        journal of successful operations. Anything else — BREAK, or DECLINE
        on newer firmware — means only «not in the journal», which is also
        the answer after the day was closed, or while the terminal is still
        finishing the operation. None of that says the money did not move,
        so it is raised as `result_unknown` and never reported as a
        refusal the till could read as safe to charge again."""
        address = self._addr()
        trans_id = _RECOVERY.lookup(address, transaction_uid)
        if not trans_id:
            raise TerminalUnavailable(
                "no terminal transaction id is known for this operation",
                code="result_unknown",
            )
        answer = await self._exchange(
            Action.STATUS, {"receipt": trans_id}, timeout=SERVICE_ANSWER_TIMEOUT_S,
        )
        logger.info(
            "[printec] %s status of %s: %s", self.descriptor.id, trans_id,
            response_name(answer.code),
        )
        if answer.code == Response.CONFIRM:
            return result_from_answer(answer, transaction_uid=transaction_uid)
        logger.warning(
            "[printec] %s status of %s unknown: the terminal answered %s, "
            "which only says the operation is not in its journal (day closed, "
            "still running or never approved) — check the terminal",
            self.descriptor.id, trans_id, response_name(answer.code),
        )
        raise TerminalUnavailable(
            f"terminal answered {response_name(answer.code)} to STATUS of "
            f"{trans_id}: not in its journal, the outcome is unknown — check "
            "the terminal",
            code="result_unknown",
        )

    async def close_day(self) -> dict:
        """Close the financial day; with a profile, only that bank host."""
        params = self._profile(None)
        logger.info("[printec] %s close day starting profile=%s", self.descriptor.id, params.get("profile"))
        answer = await self._exchange(Action.CLOSE_DAY, params, timeout=CLOSE_DAY_TIMEOUT_S)
        status = _STATUS_FOR_RESPONSE.get(answer.code, "error")
        logger.info("[printec] %s close day finished: %s", self.descriptor.id, response_name(answer.code))
        return {
            "status": status,
            "answer": response_name(answer.code),
            "receipt": answer.params.get("print") or None,
        }


__all__ = [
    "PrintecPosApiAdapter",
    "DEFAULT_TCP_PORT",
    "check_link",
    "frame_logging_enabled",
    "last_trans_id",
    "result_from_answer",
    "response_name",
    "run_session",
    "set_frame_logging",
    "use_recovery_file",
]
