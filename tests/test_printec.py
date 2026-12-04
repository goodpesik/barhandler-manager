"""Printec PosAPI: wire codec, session flow against a scripted fake terminal,
registry mapping and the remote diagnostics.

The fake terminal speaks the real framing (`printec_wire`) on a loopback
port: it ACKs the link-open and the request, then plays a script of replies,
each sent only after the host ACKed the previous one.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from src.models.terminal import (
    ChargeRequest,
    RefundRequest,
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalRegistration,
    TerminalTransport,
)
from src.services import diagnostics
from src.services.terminals import printec
from src.services.terminals import printec_wire as wire
from src.services.terminals.base import TerminalUnavailable
from src.services.terminals.printec import PrintecPosApiAdapter

# ---------------------------------------------------------------------------
# Codec
# ---------------------------------------------------------------------------


def test_frames_match_the_reference_vectors():
    """Session 12345, seq 1 — frames produced by Printec's own library."""
    assert wire.build_frame(wire.FRAME_ENQ, 12345, 1, b"0000") == b"\x0500140310123450010000831D"
    payment = wire.encode_payload(0x103, {"amount": "1500", "currency": "980", "profile": "P0006366"})
    assert wire.build_frame(wire.FRAME_DATA, 12345, 1, payment) == (
        b"\x0100530310123450010103amount      00041500currency    0003980"
        b"profile     0008P000636644DD"
    )
    assert wire.build_frame(wire.FRAME_DATA, 12345, 1, wire.encode_payload(0x301, {})).endswith(b"FC79")


def test_frame_and_payload_round_trip_with_cyrillic_text():
    payload = wire.encode_payload(3, {"status": "Помилка Є", "rrn": "123456789012"})
    assert "Є".encode("cp866") in payload and b"\xf2" in payload  # CP866, as the specification names it
    raw = wire.build_frame(wire.FRAME_DATA, 777, 12, payload, direction=wire.DIRECTION_TERMINAL)
    frame = wire.parse_frame(raw)
    assert (frame.kind, frame.direction, frame.session, frame.seq) == (1, 2, 777, 12)
    assert wire.decode_payload(frame.payload) == (3, {"rrn": "123456789012", "status": "Помилка Є"})


def test_parse_rejects_a_damaged_frame():
    raw = bytearray(wire.build_frame(wire.FRAME_DATA, 1, 1, wire.encode_payload(3, {"rrn": "1"})))
    raw[20] ^= 0x01
    with pytest.raises(wire.FrameError, match="crc"):
        wire.parse_frame(bytes(raw))
    with pytest.raises(wire.FrameError):
        wire.decode_payload(b"0003rrn         0009123")  # value runs past the payload


def test_logged_frame_masks_card_data():
    payload = wire.encode_payload(3, {
        "card_pan": "4111111111111111", "track2": "4111111111111111=2512",
        "rrn": "123456789012",
    })
    text = bytes.fromhex(wire.describe_frame(wire.build_frame(wire.FRAME_DATA, 1, 1, payload)))
    assert b"411111111111" not in text
    assert b"************1111" in text
    assert b"123456789012" in text


# ---------------------------------------------------------------------------
# Fake terminal
# ---------------------------------------------------------------------------


def _reply(code: int, **params: str) -> bytes:
    return wire.encode_payload(code, params)


class FakeTerminal:
    """Scripted terminal. `script` = payloads sent after the request's ACK."""

    def __init__(self, script=(), *, enq_reply="ack", session_offset=0,
                 drop_after_request=False, damage_first=False, resend_first=False,
                 linger=False, request_ack_seq=None, reply_session_offset=0,
                 request_ack_session_offset=0):
        self.script = list(script)
        self.enq_reply = enq_reply
        self.session_offset = session_offset
        self.drop_after_request = drop_after_request
        self.damage_first = damage_first
        self.resend_first = resend_first
        #: After the script, stay connected and record what the host sends.
        self.linger = linger
        #: SEQ of the request's ACK; None echoes the request's own SEQ,
        #: "nak" refuses the request instead.
        self.request_ack_seq = request_ack_seq
        #: Session offset of the scripted replies only (after the request's ACK).
        self.reply_session_offset = reply_session_offset
        #: Session offset of the request's ACK only (an ACK of another session).
        self.request_ack_session_offset = request_ack_session_offset
        self.requests: list[tuple[int, dict]] = []
        self.host_frames: list[wire.Frame] = []
        self.connections = 0

    async def _read(self, reader):
        header = await reader.readexactly(wire.HEADER_LEN)
        frame = wire.parse_frame(header + await reader.readexactly(wire.frame_length(header)))
        self.host_frames.append(frame)
        return frame

    def _send(self, writer, kind, session, seq, payload=b"0000"):
        writer.write(wire.build_frame(kind, session + self.session_offset, seq, payload,
                                      direction=wire.DIRECTION_TERMINAL))

    async def _await_host_ack(self, reader, seq):
        while True:
            frame = await self._read(reader)
            if frame.kind == wire.FRAME_ACK and frame.seq == seq:
                return
            if frame.kind == wire.FRAME_NAK:
                return "nak"
            if frame.kind == wire.FRAME_DATA:  # e.g. BREAK from cancel()
                self.requests.append(wire.decode_payload(frame.payload))

    async def handle(self, reader, writer):
        self.connections += 1
        try:
            enq = await self._read(reader)
            if self.enq_reply == "silent":
                await asyncio.sleep(5)
                return
            kind = wire.FRAME_NAK if self.enq_reply == "nak" else wire.FRAME_ACK
            seq = enq.seq + 4 if self.enq_reply == "stale_ack" else enq.seq
            self._send(writer, kind, enq.session, seq)
            if self.enq_reply == "ack_twice":  # the link-open ACK repeated
                self._send(writer, kind, enq.session, seq)
            await writer.drain()
            request = await self._read(reader)
            self.requests.append(wire.decode_payload(request.payload))
            if self.drop_after_request:
                return
            if self.request_ack_seq == "nak":
                self._send(writer, wire.FRAME_NAK, request.session, request.seq)
                await writer.drain()
                return
            ack_seq = request.seq if self.request_ack_seq is None else self.request_ack_seq
            self._send(writer, wire.FRAME_ACK,
                       request.session + self.request_ack_session_offset, ack_seq)
            seq = 0
            for payload in self.script:
                if isinstance(payload, float):  # a pause before the next reply
                    await asyncio.sleep(payload)
                    continue
                seq += 1
                raw = wire.build_frame(
                    wire.FRAME_DATA,
                    request.session + self.session_offset + self.reply_session_offset,
                    seq, payload, direction=wire.DIRECTION_TERMINAL)
                if self.damage_first and seq == 1:
                    damaged = bytearray(raw)
                    damaged[-5] ^= 0x01
                    writer.write(bytes(damaged))
                    await writer.drain()
                    assert await self._await_host_ack(reader, seq) == "nak"
                writer.write(raw)
                await writer.drain()
                if callable(getattr(self, "before_ack", None)):
                    await self.before_ack(seq)
                await self._await_host_ack(reader, seq)
                if self.resend_first and seq == 1:  # as if our ACK was lost
                    writer.write(raw)
                    await writer.drain()
                    await self._await_host_ack(reader, seq)
            if self.linger:
                await self._await_host_ack(reader, -1)  # until the host hangs up
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def _reg(port: int, kind=TerminalKind.printec_pos, profile=None) -> TerminalRegistration:
    return TerminalRegistration(
        descriptor=TerminalDescriptor(
            id="t-printec", transport=TerminalTransport.network, label="test",
            kind=kind, network=TerminalNetworkAddress(host="127.0.0.1", port=port),
        ),
        kind=kind,
        default_merchant_id=profile,
    )


def _run(terminal: FakeTerminal, body):
    async def main():
        server = await asyncio.start_server(terminal.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await body(port)
        finally:
            server.close()
            await server.wait_closed()
    return asyncio.run(main())


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(printec, "_RECOVERY", printec._Recovery())
    monkeypatch.setattr(printec, "_FRAME_LOG", {})
    monkeypatch.setattr(printec, "_ACTIVE_LINKS", {})
    monkeypatch.setattr(printec, "ACK_TIMEOUT_S", 0.5)


APPROVED = [
    _reply(wire.Response.IDENTIFIER, receipt="555", msg_break="1"),
    _reply(wire.Response.MESSAGE, msg_title="PIN", msg_body="Enter PIN", msg_break="1"),
    _reply(wire.Response.CONFIRM, amount="1500", currency="980", receipt="555",
           rrn="123456789012", approval="A1B2C3", card_pan="411111******1111",
           trans_rcpt="000042", terminal_id="P0006366", payment_sys="VISA",
           bank_acquir="PUMB", date_time="20261202153000", print="SLIP TEXT",
           card_holder="IVAN PETRENKO"),
]


# ---------------------------------------------------------------------------
# Flow
# ---------------------------------------------------------------------------


def test_purchase_approved_maps_the_result_and_acks_every_terminal_frame():
    terminal = FakeTerminal(APPROVED)

    async def body(port):
        adapter = PrintecPosApiAdapter(_reg(port, profile="P0006366"))
        return await adapter.charge(ChargeRequest(amount_kopecks=1500, transaction_uid="uid-1"))

    result = _run(terminal, body)
    assert terminal.requests == [(0x103, {"amount": "1500", "currency": "980", "profile": "P0006366"})]
    assert result.status == "ok"
    assert (result.rrn, result.auth_code, result.cardmask) == ("123456789012", "A1B2C3", "411111******1111")
    assert (result.invoice_num, result.terminal_id, result.terminal_receipt) == ("000042", "P0006366", "SLIP TEXT")
    assert result.payment_date.isoformat() == "2026-12-02T15:30:00"
    assert result.vendor_data["trans_id"] == "555"
    assert "card_holder" not in result.vendor_data
    # Host side: ENQ seq 1, request seq 2, then one ACK per terminal frame with its seq.
    sent = [(f.kind, f.seq) for f in terminal.host_frames]
    assert sent == [(wire.FRAME_ENQ, 1), (wire.FRAME_DATA, 2),
                    (wire.FRAME_ACK, 1), (wire.FRAME_ACK, 2), (wire.FRAME_ACK, 3)]


def test_request_ack_numbered_like_the_live_pumb_terminal_is_taken():
    """A PUMB Saturn1000 ACKs our request (seq 2) with seq 1; the payment
    must go on to the card, not fail as a protocol error."""
    terminal = FakeTerminal(APPROVED, request_ack_seq=1)
    result = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=40, transaction_uid="uid-live")))
    assert result.status == "ok"
    assert result.rrn == "123456789012"


def test_a_nak_of_the_request_is_a_refusal_whatever_its_seq():
    terminal = FakeTerminal(APPROVED, request_ack_seq="nak")
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.code == "link_refused"


def test_a_failure_after_the_request_breaks_the_operation_on_the_terminal():
    """The terminal may be waiting for the card: any failure once the request
    is out sends BREAK, so no card is taken for a sale the till calls failed."""
    terminal = FakeTerminal(APPROVED, reply_session_offset=1, linger=True)

    async def body(port):
        try:
            await PrintecPosApiAdapter(_reg(port)).charge(ChargeRequest(amount_kopecks=100))
        except TerminalUnavailable as exc:
            await asyncio.sleep(0.2)  # let the fake terminal read what we sent
            return exc
        raise AssertionError("the charge must fail")

    caught = _run(terminal, body)
    assert caught.code == "protocol_error"
    assert caught.nothing_sent is False
    assert (wire.Action.BREAK, {}) in terminal.requests


def _charge_expecting_failure(terminal, error=TerminalUnavailable, before=None):
    """Run a charge that must fail; give the fake terminal time to read
    what the host sent after the failure (the BREAK)."""
    async def body(port):
        task = asyncio.create_task(
            PrintecPosApiAdapter(_reg(port)).charge(ChargeRequest(amount_kopecks=100)))
        if before is not None:
            await before(task)
        try:
            await task
        except error as exc:
            await asyncio.sleep(0.2)
            return exc
        raise AssertionError("the charge must fail")

    return _run(terminal, body)


def test_a_cancelled_charge_breaks_the_operation_and_stays_cancelled():
    """The till's request went away while the terminal waits for the card:
    BREAK goes out and the cancellation still reaches the caller."""
    terminal = FakeTerminal(linger=True)

    async def cancel_once_the_request_is_out(task):
        while not terminal.requests:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        task.cancel()

    _charge_expecting_failure(terminal, asyncio.CancelledError, cancel_once_the_request_is_out)
    assert (wire.Action.BREAK, {}) in terminal.requests


def test_an_unexpected_driver_error_after_the_request_breaks_the_operation(monkeypatch):
    def broken_decode(payload):
        raise ValueError("decoder bug")

    monkeypatch.setattr(printec, "decode_payload", broken_decode)
    terminal = FakeTerminal(APPROVED, linger=True)
    caught = _charge_expecting_failure(terminal, ValueError)
    assert str(caught) == "decoder bug"
    assert (wire.Action.BREAK, {}) in terminal.requests


def test_a_failing_break_does_not_replace_the_original_failure(monkeypatch):
    real_encode = printec.encode_payload

    def encode_with_broken_break(action, params):
        if action == wire.Action.BREAK:
            raise LookupError("break encoder bug")
        return real_encode(action, params)

    monkeypatch.setattr(printec, "encode_payload", encode_with_broken_break)
    terminal = FakeTerminal(APPROVED, request_ack_session_offset=1, linger=True)
    caught = _charge_expecting_failure(terminal)
    assert caught.code == "protocol_error"
    assert "BREAK not sent" in str(caught)


def test_a_break_cancelled_on_its_own_still_propagates_the_cancellation(monkeypatch):
    async def cancelled_break(self):
        raise asyncio.CancelledError

    monkeypatch.setattr(printec._Link, "send_break", cancelled_break)
    link = printec._Link(None, None, 1, "test", ("127.0.0.1", 1))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(link.break_on_give_up())


def test_an_ack_of_another_session_is_not_taken_as_the_request_ack():
    terminal = FakeTerminal(APPROVED, request_ack_session_offset=1, linger=True)
    caught = _charge_expecting_failure(terminal)
    assert caught.code == "protocol_error"
    assert caught.nothing_sent is False


def test_a_repeated_link_open_ack_is_not_a_payment(monkeypatch):
    """The repeated link-open ACK is taken for the request's ACK; the real
    one must then be skipped, never read as an answer: with no answer from
    the terminal the charge times out and the operation is interrupted."""
    monkeypatch.setattr(printec, "CARD_ANSWER_TIMEOUT_S", 0.3)
    terminal = FakeTerminal(enq_reply="ack_twice", linger=True)
    caught = _charge_expecting_failure(terminal)
    assert caught.code == "timeout"
    assert caught.nothing_sent is False
    assert (wire.Action.BREAK, {}) in terminal.requests


def test_decline_and_break_are_final_answers():
    decline = FakeTerminal([_reply(wire.Response.DECLINE, host_code="05", status_code="1",
                                   status="Помилка")])
    result = _run(decline, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.status == "declined"
    assert (result.raw_transaction_result, result.response_code, result.error_code) == ("DECLINED", "05", "1")
    assert result.error_message == "Помилка"

    broken = FakeTerminal([_reply(wire.Response.BREAK)])
    result = _run(broken, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.status == "cancelled"


def test_error_answer_is_raised_and_keeps_the_key():
    terminal = FakeTerminal([_reply(wire.Response.ERROR)])
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.code == "terminal_error"
    assert caught.value.nothing_sent is False


@pytest.mark.parametrize("enq_reply, code", [("nak", "link_refused"), ("silent", "timeout")])
def test_link_open_failure_says_nothing_was_sent(enq_reply, code):
    terminal = FakeTerminal(enq_reply=enq_reply)
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.code == code
    assert caught.value.nothing_sent is True
    assert terminal.requests == []


def test_an_ack_of_another_frame_does_not_open_the_link():
    terminal = FakeTerminal(enq_reply="stale_ack")
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.code == "protocol_error"
    assert caught.value.nothing_sent is True


def test_recovery_never_answers_an_unknown_uid_with_another_payment():
    recovery = printec._Recovery()
    address = ("10.0.0.5", 5001)
    recovery.remember(address, "uid-1", "555")
    assert recovery.lookup(address, "uid-1") == "555"
    assert recovery.lookup(address, "uid-2") is None
    assert recovery.lookup(address, None) == "555"


def test_link_lost_after_the_request_may_have_moved_money():
    terminal = FakeTerminal(drop_after_request=True)
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.nothing_sent is False


def test_frames_of_another_session_are_refused():
    terminal = FakeTerminal(session_offset=1)
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.code == "protocol_error"


def test_damaged_frame_is_naked_and_the_resent_one_is_taken():
    terminal = FakeTerminal([_reply(wire.Response.CONFIRM, rrn="1")], damage_first=True)
    result = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.status == "ok" and result.rrn == "1"


def test_a_reply_split_over_frames_is_put_together():
    terminal = FakeTerminal([
        _reply(wire.Response.CONFIRM, print="first half ", not_last_msg="1"),
        _reply(wire.Response.CONFIRM, print="second half", rrn="9"),
    ])
    result = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.terminal_receipt == "first half second half"
    assert result.rrn == "9"


def test_a_frame_resent_after_a_lost_ack_is_taken_once():
    terminal = FakeTerminal([
        _reply(wire.Response.CONFIRM, print="first half ", not_last_msg="1"),
        _reply(wire.Response.CONFIRM, print="second half"),
    ], resend_first=True)
    result = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.terminal_receipt == "first half second half"


def test_cancel_sends_break_inside_the_running_session():
    terminal = FakeTerminal([_reply(wire.Response.MESSAGE, msg_title="Card"),
                             _reply(wire.Response.BREAK)])

    async def body(port):
        adapter = PrintecPosApiAdapter(_reg(port))

        async def cancel_on_first_message(seq):
            if seq == 1:
                await adapter.cancel()
        terminal.before_ack = cancel_on_first_message
        return await adapter.charge(ChargeRequest(amount_kopecks=100))

    result = _run(terminal, body)
    assert result.status == "cancelled"
    assert (wire.Action.BREAK, {}) in terminal.requests


def test_recovery_asks_status_with_the_terminal_id_seen_for_that_uid():
    # Identifier arrives, then the link dies before the final answer.
    dropped = FakeTerminal([_reply(wire.Response.IDENTIFIER, receipt="777")])

    async def charge(port):
        with pytest.raises(TerminalUnavailable):
            await PrintecPosApiAdapter(_reg(port)).charge(
                ChargeRequest(amount_kopecks=100, transaction_uid="uid-7"))
        return port
    _run(dropped, charge)

    status = FakeTerminal([_reply(wire.Response.CONFIRM, rrn="42", receipt="777")])

    async def recover(port):
        # Same terminal; the loopback fake only listens on another port.
        adapter = PrintecPosApiAdapter(_reg(port))
        ok = await adapter.get_last_result(transaction_uid="uid-7")
        with pytest.raises(TerminalUnavailable) as caught:
            await adapter.get_last_result(transaction_uid="never-seen")
        return ok, caught.value.code
    ok, unknown_code = _run(status, recover)
    assert status.requests == [(wire.Action.STATUS, {"receipt": "777"})]
    assert ok.status == "ok" and ok.rrn == "42"
    assert unknown_code == "result_unknown"


@pytest.mark.parametrize("answer", [wire.Response.BREAK, wire.Response.DECLINE])
def test_status_not_found_is_unknown_never_a_refusal(answer):
    # Not in the journal: day closed, still running, or never approved.
    printec._RECOVERY.by_uid["uid-9"] = "999"
    terminal = FakeTerminal([_reply(answer)])
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).get_last_result(
            transaction_uid="uid-9"))
    assert caught.value.code == "result_unknown"


def test_recovery_id_is_on_disk_before_the_identifier_is_acked(tmp_path, monkeypatch):
    path = tmp_path / "printec-recovery.json"
    printec.use_recovery_file(path)
    terminal = FakeTerminal([_reply(wire.Response.IDENTIFIER, receipt="777")])
    seen_before_ack = []
    real_ack = printec._Link._ack

    async def ack_after_reading_the_disk(link, frame):
        reloaded = printec._Recovery(path=path)
        reloaded.load()
        seen_before_ack.append(reloaded.lookup(("127.0.0.1", 0), "uid-7"))
        await real_ack(link, frame)
    monkeypatch.setattr(printec._Link, "_ack", ack_after_reading_the_disk)

    with pytest.raises(TerminalUnavailable):
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100, transaction_uid="uid-7")))
    assert seen_before_ack == ["777"]


def test_a_timeout_reply_is_waited_through_not_broken():
    terminal = FakeTerminal([_reply(wire.Response.TIMEOUT), _reply(wire.Response.CONFIRM, rrn="5")])
    result = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.status == "ok"
    assert (wire.Action.BREAK, {}) not in terminal.requests


def test_keepalive_extends_the_wait_for_the_answer(monkeypatch):
    monkeypatch.setattr(printec, "CARD_ANSWER_TIMEOUT_S", 0.3)
    monkeypatch.setattr(printec, "KEEPALIVE_EXTENSION_S", 1.5)
    terminal = FakeTerminal([_reply(wire.Response.KEEPALIVE), 0.6,
                             _reply(wire.Response.CONFIRM, rrn="5")])
    result = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
        ChargeRequest(amount_kopecks=100)))
    assert result.status == "ok"


def test_giving_up_on_the_answer_sends_break_and_keeps_the_key(monkeypatch):
    monkeypatch.setattr(printec, "CARD_ANSWER_TIMEOUT_S", 0.3)
    terminal = FakeTerminal([_reply(wire.Response.IDENTIFIER, receipt="1")], linger=True)
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).charge(
            ChargeRequest(amount_kopecks=100)))
    assert caught.value.code == "timeout"
    assert caught.value.nothing_sent is False
    assert (wire.Action.BREAK, {}) in terminal.requests


def test_recovery_file_survives_a_restart(tmp_path):
    path = tmp_path / "printec-recovery.json"
    first = printec._Recovery(path=path)
    first.remember(("10.0.0.5", 5001), "uid-1", "555")
    restarted = printec._Recovery(path=path)
    restarted.load()
    assert restarted.lookup(("10.0.0.5", 5001), "uid-1") == "555"
    assert restarted.lookup(("10.0.0.5", 5001), None) == "555"


def test_recovery_file_folder_is_created_when_missing(tmp_path):
    path = tmp_path / "not-yet" / "printec-recovery.json"
    printec._Recovery(path=path).remember(("10.0.0.5", 5001), "uid-1", "555")
    restarted = printec._Recovery(path=path)
    restarted.load()
    assert restarted.lookup(("10.0.0.5", 5001), "uid-1") == "555"


def test_one_bad_recovery_entry_costs_only_that_entry(tmp_path, caplog):
    path = tmp_path / "printec-recovery.json"
    path.write_text(json.dumps({
        "by_uid": {"uid-1": "555", "uid-2": None},
        "last_by_address": {"10.0.0.5:5001": "555", "no-port": "1", "10.0.0.6:x": "2"},
    }), encoding="utf-8")
    recovery = printec._Recovery(path=path)
    with caplog.at_level(logging.WARNING):
        recovery.load()
    assert recovery.by_uid == {"uid-1": "555"}
    assert recovery.last_by_address == {("10.0.0.5", 5001): "555"}
    assert sum("skipped" in r.getMessage() for r in caplog.records) == 3


def test_the_server_start_reads_the_recovery_file(config, tmp_path):
    """Without this call restart recovery is silently off."""
    from unittest.mock import patch

    from fastapi.testclient import TestClient

    from src.server import create_app

    printec._Recovery(path=tmp_path / "printec-recovery.json").remember(
        ("10.0.0.5", 5001), "uid-1", "555",
    )
    with patch("src.devices.scan.discover_usb", return_value=[]), \
         patch("src.devices.scan.discover_network", return_value=[]), \
         patch("src.devices.scan.discover_bluetooth", return_value=[]), \
         patch("src.devices.scan.discover_network_terminals", return_value=[]):
        with TestClient(create_app(config)):
            assert printec._RECOVERY.lookup(("10.0.0.5", 5001), "uid-1") == "555"


def test_refund_operations_build_their_own_requests():
    def refund(**kw):
        terminal = FakeTerminal([_reply(wire.Response.CONFIRM)])
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port, profile="P1")).refund(
            RefundRequest(amount_kopecks=300, **kw)))
        return terminal.requests[0]

    assert refund(rrn="R1") == (0x105, {"amount": "300", "currency": "980", "rrn": "R1", "profile": "P1"})
    assert refund(invoice_num="000042", extras={"operation": "Void"}) == (
        0x104, {"trans_rcpt": "000042", "profile": "P1"})
    assert refund(invoice_num="000042", extras={"operation": "PartialVoid"}) == (
        0x108, {"amount": "300", "currency": "980", "trans_rcpt": "000042", "profile": "P1"})


def test_void_without_receipt_number_is_refused_before_connecting():
    terminal = FakeTerminal()
    with pytest.raises(TerminalUnavailable) as caught:
        _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port)).refund(
            RefundRequest(amount_kopecks=300, extras={"operation": "Void"})))
    assert caught.value.code == "missing_invoice_num"
    assert terminal.connections == 0


def test_close_day_closes_the_configured_profile_and_returns_the_report():
    terminal = FakeTerminal([_reply(wire.Response.CONFIRM, print="Z REPORT")])
    out = _run(terminal, lambda port: PrintecPosApiAdapter(_reg(port, profile="P1")).close_day())
    assert terminal.requests == [(0x301, {"profile": "P1"})]
    assert out == {"status": "ok", "answer": "CONFIRM", "receipt": "Z REPORT"}


# ---------------------------------------------------------------------------
# Link check, probe, registry
# ---------------------------------------------------------------------------


def test_probe_finds_a_terminal_that_acks_the_link_open():
    found = _run(FakeTerminal(), lambda port: PrintecPosApiAdapter.probe("127.0.0.1", port))
    assert found is not None and found.kind == TerminalKind.printec_pos.value
    assert _run(FakeTerminal(enq_reply="nak"),
                lambda port: PrintecPosApiAdapter.probe("127.0.0.1", port)) is None


def test_every_posapi_kind_uses_the_printec_adapter():
    from src.devices.terminal_registry import _ADAPTER_FOR_KIND

    posapi_kinds = [TerminalKind.printec_pos, TerminalKind.pumb_pos,
                    TerminalKind.raif_pos, TerminalKind.generic_posapi]
    assert [_ADAPTER_FOR_KIND[k] for k in posapi_kinds] == [PrintecPosApiAdapter] * 4


# ---------------------------------------------------------------------------
# Remote diagnostics
# ---------------------------------------------------------------------------


def _diag(terminal: FakeTerminal, cmd: str, **args):
    return _run(terminal, lambda port: diagnostics.run_diagnostic(
        cmd, {"ip": "127.0.0.1", "port": port, **args}))


def test_printec_probe_reports_the_raw_reply():
    out = _diag(FakeTerminal(), "printec_probe")
    shown = json.loads(out["output"])["printec"]
    assert out["found"] is True and shown["acknowledged"] is True
    assert shown["reply_hex"].startswith("06")
    assert shown["reply"]["session"] == shown["reply"]["sent_session"]
    via_protocol = _diag(FakeTerminal(enq_reply="nak"), "terminal_probe_protocol", protocol="printec")
    assert via_protocol["found"] is False


def test_printec_echo_and_status_send_only_their_own_actions():
    echo = FakeTerminal([_reply(wire.Response.CONFIRM)])
    out = _diag(echo, "printec_echo", profile="P0006366")
    assert out["ok"] is True and json.loads(out["output"])["answer"] == "CONFIRM"
    assert echo.requests == [(0x005, {"profile": "P0006366"})]

    status = FakeTerminal([_reply(wire.Response.CONFIRM, rrn="1", card_pan="411111******1111",
                                  card_cvv2="123", mac_key="K")])
    out = _diag(status, "printec_status", trans_id="555")
    assert status.requests == [(0x003, {"receipt": "555"})]
    shown = json.loads(out["output"])
    assert shown["params"] == {"rrn": "1"}  # only fields named as safe to show
    assert shown["withheld"] == ["card_cvv2", "card_pan", "mac_key"]


@pytest.mark.parametrize("cmd, args", [
    ("printec_probe", {"amount": "100"}),
    ("printec_echo", {"profile": "P1; rm"}),
    ("printec_status", {"trans_id": "12a"}),
    ("printec_status", {}),
    ("terminal_debug_log", {"enabled": "maybe"}),
    ("printec_probe", {"port": "70000"}),
])
def test_printec_diagnostics_refuse_bad_arguments_without_connecting(cmd, args):
    terminal = FakeTerminal()
    out = _diag(terminal, cmd, **args)
    assert out["ok"] is False
    assert terminal.connections == 0


def test_debug_log_switch_logs_masked_frames_only_while_on(caplog):
    approved = [_reply(wire.Response.CONFIRM, rrn="1", card_pan="4111111111111111")]

    def frame_lines():
        return [r.getMessage() for r in caplog.records
                if " sent " in r.getMessage() or " received " in r.getMessage()]

    async def body(port):
        target = {"ip": "127.0.0.1", "port": port}
        adapter = PrintecPosApiAdapter(_reg(port))
        on = await diagnostics.run_diagnostic("terminal_debug_log", {**target, "enabled": "on"})
        await adapter.charge(ChargeRequest(amount_kopecks=100))
        logged_while_on = frame_lines()
        await diagnostics.run_diagnostic("terminal_debug_log", {**target, "enabled": "off"})
        await adapter.charge(ChargeRequest(amount_kopecks=100))
        return on, logged_while_on, frame_lines()

    with caplog.at_level(logging.INFO, logger="src.services.terminals.printec"):
        on, while_on, after_off = _run(FakeTerminal(approved), body)
    assert on["ok"] is True
    # Sent: ENQ, request, ACK of the answer. Received: two ACKs and the answer.
    assert len(while_on) == 6
    assert all("4111111111111111".encode().hex() not in m for m in while_on)
    assert after_off == while_on


def test_debug_log_switches_itself_off_when_its_time_runs_out(monkeypatch):
    monkeypatch.setattr(printec, "FRAME_LOG_TTL_S", 60.0)
    printec.set_frame_logging("10.0.0.5", 5001, True)
    assert printec.frame_logging_enabled("10.0.0.5", 5001) is True
    monkeypatch.setattr(printec, "FRAME_LOG_TTL_S", -1.0)
    printec.set_frame_logging("10.0.0.5", 5001, True)
    assert printec.frame_logging_enabled("10.0.0.5", 5001) is False
