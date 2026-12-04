"""Printec PosAPI terminal emulator — device side.

Byte-compatible with ``src/services/terminals/printec.py`` (wire format in
``printec_wire``). Unlike the other banks, one PosAPI operation is a whole
session on one connection, not one frame each way:

1. the host opens the link (ENQ), the terminal ACKs it;
2. the host sends the request (DATA), the terminal ACKs it — numbered as
   a live PUMB Saturn1000 does it: the ACK of the request carries seq 1,
   not the host's seq 2 (the link-open ACK echoes the host's seq);
3. for a card operation the terminal sends IDENTIFIER (its own id of the
   operation, kept by the host for recovery), then waits for the console
   operator, then sends CONFIRM / DECLINE / BREAK; the host ACKs every frame.

A BREAK from the host while the operator is deciding cancels the operation,
like `cancel()` on a real terminal. Approved operations are journalled by
their id, so STATUS (`get_last_result`) answers like a real terminal: CONFIRM
with the result when the id is in the journal, DECLINE when it is not.

The PosAPI protocol has no merchant list. A request may name a `profile`
(the processing centre's terminal id of one bank host); the console shows it
and the approved reply carries it as `terminal_id`.

Reply texts are ASCII: the wire encodes values in CP866, which has no
Ukrainian «і».
"""

from __future__ import annotations

import asyncio
import importlib.util
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from .base_terminal import BankEmulator


def _load_wire():
    """The manager's own `printec_wire`, loaded by path: it needs only the
    standard library, while importing it through `src.services.terminals`
    would pull in every manager dependency the emulator does not install."""
    path = Path(__file__).resolve().parent.parent / "src" / "services" / "terminals" / "printec_wire.py"
    spec = importlib.util.spec_from_file_location("_emulator_printec_wire", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


_wire = _load_wire()
DIRECTION_TERMINAL = _wire.DIRECTION_TERMINAL
FRAME_ACK = _wire.FRAME_ACK
FRAME_DATA = _wire.FRAME_DATA
FRAME_ENQ = _wire.FRAME_ENQ
HEADER_LEN = _wire.HEADER_LEN
LINK_PAYLOAD = _wire.LINK_PAYLOAD
Action = _wire.Action
Frame = _wire.Frame
Response = _wire.Response
build_frame = _wire.build_frame
decode_payload = _wire.decode_payload
encode_payload = _wire.encode_payload
frame_length = _wire.frame_length
next_seq = _wire.next_seq
parse_frame = _wire.parse_frame

#: Card operations: the console operator decides them. Value: Pending.kind.
CARD_ACTIONS = {
    Action.PAYMENT: "purchase",
    Action.RETURN: "refund",
    Action.REVERSAL: "void",
    Action.PARTIAL_REVERSAL: "partial_void",
}
#: Console decision -> final reply code.
DECISION_REPLY = {"a": Response.CONFIRM, "d": Response.DECLINE, "c": Response.BREAK}
#: How long the emulator waits for the host's next frame of a session.
HOST_FRAME_TIMEOUT_S = 10.0


class PrintecTerminalEmulator(BankEmulator):
    protocol = "printec"
    default_port = 5001

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        #: Approved operations by the terminal's id: what STATUS answers.
        self.journal: dict[str, dict[str, str]] = {}

    # -- frames ------------------------------------------------------------

    async def read_request(self, reader: asyncio.StreamReader) -> Optional[dict]:
        """One host frame as {"frame": Frame}; None when the host hung up."""
        try:
            header = await reader.readexactly(HEADER_LEN)
            rest = await reader.readexactly(frame_length(header))
        except asyncio.IncompleteReadError:
            return None
        return {"frame": parse_frame(header + rest)}

    def encode_response(self, response: dict) -> bytes:
        return build_frame(
            response["kind"], response["session"], response["seq"],
            response["payload"], direction=DIRECTION_TERMINAL,
        )

    # -- device logic (runs in an executor; may block on the console) -------

    def handle(self, request: dict) -> dict:
        """{"action", "params"} -> {"code", "params"} of the final reply."""
        action = request["action"]
        params = request["params"]
        if action in CARD_ACTIONS:
            return self._card_operation(action, params, request.get("trans_id", ""))
        if action == Action.STATUS:
            found = self.journal.get(params.get("receipt", ""))
            if found is None:
                return {"code": Response.DECLINE,
                        "params": {"status": "NOT IN JOURNAL"}}
            return {"code": Response.CONFIRM, "params": found}
        if action == Action.POS_INFO:
            return {"code": Response.CONFIRM, "params": {
                "model": self.model, "serial_nmb": self.serial,
                "terminal_id": self.merchants[0].terminal_id,
            }}
        if action == Action.CLOSE_DAY:
            return {"code": Response.CONFIRM, "params": {"print": "EMULATOR DAY REPORT"}}
        # An unknown command is refused, never answered with a quiet success.
        return {"code": Response.ERROR, "params": {"status": f"ACTION {action:#05x} NOT SUPPORTED"}}

    def _card_operation(self, action: int, params: dict[str, str], trans_id: str) -> dict:
        profile = params.get("profile", "")
        reference = f"профіль {profile}" if profile else "без мерчанта (профіль не передано)"
        if params.get("trans_rcpt"):
            reference += f", чек {params['trans_rcpt']}"
        decision = self._await_decision(
            int(params.get("amount") or 0), params.get("currency") or "980",
            kind=CARD_ACTIONS[action], reference=reference,
        )
        reply = DECISION_REPLY.get(decision, Response.BREAK)
        if reply == Response.BREAK:
            return {"code": reply, "params": {"receipt": trans_id}}
        if reply == Response.DECLINE:
            return {"code": reply, "params": {
                "receipt": trans_id, "status_code": "05",
                "status": "DECLINED (EMULATOR)",
            }}
        approved = {
            "receipt": trans_id,
            "rrn": f"{random.randint(0, 999999999999):012d}",
            "approval": f"{random.randint(0, 999999):06d}",
            "card_pan": "************1234",
            "payment_sys": "VISA",
            "bank_acquir": "EMULATOR BANK",
            "terminal_id": profile or self.merchants[0].terminal_id,
            "trans_rcpt": f"{random.randint(1, 9999):04d}",
            "date_time": datetime.now().strftime("%Y%m%d%H%M%S"),
            "host_code": "00",
            "print": "EMULATOR RECEIPT",
        }
        self.journal[trans_id] = approved
        return {"code": reply, "params": approved}

    # -- one PosAPI session per connection ---------------------------------

    async def serve_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        session = _Session(self, reader, writer)
        await session.run()


class _Session:
    """The terminal side of one connection: link open, request, answer."""

    def __init__(
        self, emulator: PrintecTerminalEmulator,
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        self.emulator = emulator
        self.reader = reader
        self.writer = writer
        self.session = 0
        self.seq = 0
        #: Host data frames ACKed so far; their ACKs carry this count, not
        #: the host's seq — what the live terminal was seen to send.
        self.host_data_frames = 0
        self.frames: "asyncio.Queue[Optional[Frame]]" = asyncio.Queue()

    async def _pump(self) -> None:
        """Every host frame into `frames`; None once the host hangs up."""
        try:
            while True:
                request = await self.emulator.read_request(self.reader)
                if request is None:
                    break
                frame = request["frame"]
                self.emulator.on_traffic("recv", _describe(frame))
                await self.frames.put(frame)
        except (ConnectionError, ValueError):
            pass
        await self.frames.put(None)

    async def _write(self, kind: int, seq: int, payload: bytes) -> None:
        raw = self.emulator.encode_response(
            {"kind": kind, "session": self.session, "seq": seq, "payload": payload},
        )
        self.emulator.on_traffic("send", _describe(parse_frame(raw)))
        self.writer.write(raw)
        await self.writer.drain()

    async def _ack(self, frame: Frame) -> None:
        seq = frame.seq
        if frame.kind == FRAME_DATA:
            self.host_data_frames = next_seq(self.host_data_frames)
            seq = self.host_data_frames
        await self._write(FRAME_ACK, seq, LINK_PAYLOAD)

    async def _send(self, code: int, params: dict[str, str]) -> None:
        """A data frame, then the host's ACK of it (best effort)."""
        self.seq = next_seq(self.seq)
        await self._write(FRAME_DATA, self.seq, encode_payload(code, params))
        while True:
            frame = await self._next(HOST_FRAME_TIMEOUT_S)
            if frame is None or (frame.kind == FRAME_ACK and frame.seq == self.seq):
                return
            await self._on_host_frame(frame)

    async def _next(self, timeout: float) -> Optional[Frame]:
        try:
            return await asyncio.wait_for(self.frames.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def _on_host_frame(self, frame: Frame) -> None:
        """A host frame in the middle of an operation: only BREAK matters."""
        if frame.kind != FRAME_DATA:
            return
        await self._ack(frame)
        code, _ = decode_payload(frame.payload)
        if code == Action.BREAK:
            self.emulator.interrupt_current()

    async def run(self) -> None:
        pump = asyncio.create_task(self._pump())
        try:
            link = await self._next(HOST_FRAME_TIMEOUT_S)
            if link is None or link.kind != FRAME_ENQ:
                return
            self.session = link.session
            await self._ack(link)
            request = await self._next(HOST_FRAME_TIMEOUT_S)
            if request is None or request.kind != FRAME_DATA:
                return  # a link check: ENQ, ACK and hang up
            await self._ack(request)
            action, params = decode_payload(request.payload)
            trans_id = ""
            if action in CARD_ACTIONS:
                trans_id = f"{random.randint(1, 99999999):08d}"
                await self._send(Response.IDENTIFIER, {"receipt": trans_id})
            reply = await self._decide(action, params, trans_id)
            await self._send(reply["code"], reply["params"])
        finally:
            pump.cancel()

    async def _decide(self, action: int, params: dict[str, str], trans_id: str) -> dict:
        """`handle` in an executor, answering host frames (BREAK) meanwhile."""
        loop = asyncio.get_running_loop()
        decided = loop.run_in_executor(
            None, self.emulator.handle,
            {"action": action, "params": params, "trans_id": trans_id},
        )
        while True:
            next_frame = asyncio.ensure_future(self.frames.get())
            done, _ = await asyncio.wait(
                {decided, next_frame}, return_when=asyncio.FIRST_COMPLETED,
            )
            if decided in done:
                if next_frame in done:
                    frame = next_frame.result()
                    if frame is not None:
                        await self._on_host_frame(frame)
                else:
                    next_frame.cancel()
                return decided.result()
            frame = next_frame.result()
            if frame is None:
                # The host hung up mid-operation: drop it like a real terminal.
                self.emulator.interrupt_current()
                return await decided
            await self._on_host_frame(frame)


def _describe(frame: Frame) -> dict:
    """A frame for `emulator.log`."""
    out: dict = {"type": f"{frame.kind:#04x}", "session": frame.session, "seq": frame.seq}
    if frame.kind == FRAME_DATA:
        code, params = decode_payload(frame.payload)
        out.update(code=f"{code:#05x}", params=params)
    return out
