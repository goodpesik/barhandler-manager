"""SSI adapter behaviour against a mock TCP terminal.

The mock server is a tiny asyncio.start_server that speaks the SSI
framing the real terminal does — receives one framed request, looks up
a scripted response by method name, returns it. Letting the adapter
talk to a loopback socket gives us coverage that's one wire-format
mistake away from real-terminal behaviour without a real device.
"""

from __future__ import annotations

import asyncio
import json
from typing import Optional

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
from src.services.terminals.base import MoneyFrameTrace, TerminalUnavailable
from src.services.terminals.ssi import (
    SSITerminalAdapter,
    STX_PREFIX,
    decode_frame,
    encode_frame,
    send_tcp,
)


# ---------------------------------------------------------------------
# Mock terminal server
# ---------------------------------------------------------------------


class MockTerminal:
    """A scripted SSI server. Pass `responses` mapping method-name →
    list of dict responses; each method-call pops the next one. Tests
    that drive a full Purchase flow stack GetStatus responses (S01,
    S01, S00) then a GetLastResult."""

    def __init__(self, responses: dict) -> None:
        # `responses[method]` is consumed in order; if exhausted we
        # reuse the last entry so a long status-poll doesn't run out.
        self._responses = {k: list(v) for k, v in responses.items()}
        self.requests: list[dict] = []
        self._server: Optional[asyncio.base_events.Server] = None
        self.port = 0

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                header = await reader.readexactly(5)
                data_len = int.from_bytes(header[3:5], "big")
                rest = await reader.readexactly(data_len + 1)
                request = decode_frame(header + rest)
                self.requests.append(request)
                response = self._next_response(request.get("method", ""))
                writer.write(encode_frame(response))
                await writer.drain()
        except asyncio.IncompleteReadError:
            return  # client closed
        finally:
            writer.close()

    def _next_response(self, method: str) -> dict:
        bucket = self._responses.get(method, [])
        if not bucket:
            return {
                "method": method,
                "error": True,
                "errorCode": "E05",
                "errorDescription": f"Unknown method (mock): {method}",
            }
        # Last response sticks — convenient for status polls.
        if len(bucket) > 1:
            return bucket.pop(0)
        return bucket[0]


def _registration(port: int, kind: TerminalKind = TerminalKind.mono_pos) -> TerminalRegistration:
    return TerminalRegistration(
        descriptor=TerminalDescriptor(
            id="test",
            transport=TerminalTransport.network,
            label="mock",
            kind=kind,
            network=TerminalNetworkAddress(host="127.0.0.1", port=port),
        ),
        kind=kind,
        default_merchant_id="000000060007176",
    )


# ---------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ping_succeeds_against_mock() -> None:
    async with MockTerminal({
        "PingDevice": [{"method": "PingDevice", "error": False, "errorCode": "", "errorDescription": "", "params": {}}],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        assert await adapter.ping() is True


@pytest.mark.asyncio
async def test_ping_returns_false_when_terminal_offline() -> None:
    # Bind a server then close it — the next connect fails.
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()

    adapter = SSITerminalAdapter(_registration(port))
    assert await adapter.ping() is False  # never raises — quiet failure


@pytest.mark.asyncio
async def test_list_merchants_parses_detailed_response() -> None:
    async with MockTerminal({
        "GetMerchantListDetailed": [{
            "method": "GetMerchantListDetailed",
            "error": False, "errorCode": "", "errorDescription": "",
            "params": {
                "merchantCount": 2,
                "merchantList": [
                    {"merchantId": "M1", "terminalId": "T1", "merchantName": "ФОП Левинець"},
                    {"merchantId": "M2", "terminalId": "T1", "merchantName": "ТОВ Smile Bar"},
                ],
            },
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        merchants = await adapter.list_merchants()
        assert [m.merchant_id for m in merchants] == ["M1", "M2"]
        assert merchants[0].merchant_name == "ФОП Левинець"


@pytest.mark.asyncio
async def test_charge_full_flow_returns_approved() -> None:
    """End-to-end happy path:
        Purchase ack → GetStatus S01 → GetStatus S00 → GetLastResult APPROVED
    """
    async with MockTerminal({
        "Purchase": [{"method": "Purchase", "error": False, "errorCode": "", "errorDescription": "", "params": {}}],
        "GetStatus": [
            {"method": "GetStatus", "error": False, "errorCode": "", "errorDescription": "", "status": "S01", "params": {}},
            {"method": "GetStatus", "error": False, "errorCode": "", "errorDescription": "", "status": "S00", "params": {}},
        ],
        "GetResultByUid": [{
            "method": "GetResultByUid",
            "error": False, "errorCode": "", "errorDescription": "",
            "params": {
                "originalTrnName": "Purchase",
                "transAmount": "24500",
                "transactionResult": "APPROVED-ONLINE",
                "rrn": "9999999999999",
                "authCode": "123456",
                "pan": "4725XXXXXXXX1627",
                "binName": "VISA",
                "bankName": "Bank Acquirer",
                "terminalId": "T0000001",
                "posEntryMode": "CONTACTLESS",
                "invoiceNum": "999999",
                "transactionUid": "external-uid-1",
            },
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.charge(ChargeRequest(
            amount_kopecks=24500,
            transaction_uid="external-uid-1",
        ))
        assert result.status == "ok"
        assert result.rrn == "9999999999999"
        assert result.cardmask == "4725XXXXXXXX1627"
        assert result.transaction_uid == "external-uid-1"
        assert result.raw_transaction_result == "APPROVED_ONLINE"


@pytest.mark.asyncio
async def test_charge_maps_declined_result() -> None:
    async with MockTerminal({
        "Purchase": [{"method": "Purchase", "error": False, "errorCode": "", "errorDescription": "", "params": {}}],
        "GetStatus": [{"method": "GetStatus", "error": False, "errorCode": "", "errorDescription": "", "status": "S00", "params": {}}],
        "GetLastResult": [{
            "method": "GetLastResult",
            "error": False, "errorCode": "", "errorDescription": "",
            "params": {
                "transactionResult": "DECLINED-ONLINE",
                "responseCode": "05",
                "errorDescription": "Do not honor",
            },
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.charge(ChargeRequest(amount_kopecks=100))
        assert result.status == "declined"
        assert result.raw_transaction_result == "DECLINED_ONLINE"
        assert result.response_code == "05"


@pytest.mark.asyncio
async def test_charge_maps_cancelled_result() -> None:
    async with MockTerminal({
        "Purchase": [{"method": "Purchase", "error": False, "errorCode": "", "errorDescription": "", "params": {}}],
        "GetStatus": [{"method": "GetStatus", "error": False, "errorCode": "", "errorDescription": "", "status": "S00", "params": {}}],
        "GetLastResult": [{
            "method": "GetLastResult",
            "error": False, "errorCode": "", "errorDescription": "",
            "params": {"transactionResult": "CANCELLED_BEFORE_START"},
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.charge(ChargeRequest(amount_kopecks=100))
        assert result.status == "cancelled"


@pytest.mark.asyncio
async def test_charge_request_carries_required_fields() -> None:
    """Verify the SSI Purchase request payload matches doc §5.2.1.1
    when our ChargeRequest is filled."""
    async with MockTerminal({
        "Purchase": [{"method": "Purchase", "error": False, "errorCode": "", "errorDescription": "", "params": {}}],
        "GetStatus": [{"method": "GetStatus", "error": False, "errorCode": "", "errorDescription": "", "status": "S00", "params": {}}],
        "GetResultByUid": [{
            "method": "GetResultByUid", "error": False, "errorCode": "", "errorDescription": "",
            "params": {"transactionResult": "APPROVED"},
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        await adapter.charge(ChargeRequest(
            amount_kopecks=24500,
            currency="980",
            transaction_uid="abc-123",
            discounted_amount_kopecks=22300,
        ))
        purchase = next(r for r in mock.requests if r.get("method") == "Purchase")
        assert purchase["step"] == "1"
        params = purchase["params"]
        assert params["transAmount"] == "24500"
        assert params["transCurrency"] == "980"
        assert params["merchantId"] == "000000060007176"
        assert params["transactionUid"] == "abc-123"
        assert params["discountedAmount"] == "22300"


@pytest.mark.asyncio
async def test_charge_without_a_merchant_asks_an_unreachable_terminal_and_says_so() -> None:
    """No merchant in the request and none recorded at registration: since
    BH-180 we ask the terminal rather than refusing outright. When it cannot
    be reached, the caller hears THAT — not "no merchant configured", which
    would send support looking in the wrong place."""
    reg = TerminalRegistration(
        descriptor=TerminalDescriptor(
            id="test",
            transport=TerminalTransport.network,
            label="mock",
            kind=TerminalKind.mono_pos,
            network=TerminalNetworkAddress(host="127.0.0.1", port=1),
        ),
        kind=TerminalKind.mono_pos,
    )
    adapter = SSITerminalAdapter(reg)
    with pytest.raises(TerminalUnavailable) as exc:
        await adapter.charge(ChargeRequest(amount_kopecks=100))
    assert exc.value.code == "unreachable"


@pytest.mark.asyncio
async def test_charge_surfaces_terminal_busy_error() -> None:
    """SSI E06 'Terminal Busy' on Purchase ack → adapter raises
    TerminalUnavailable(code='e06') so the route returns 503 with
    the SSI code the frontend can branch on."""
    async with MockTerminal({
        "Purchase": [{
            "method": "Purchase",
            "error": True, "errorCode": "E06",
            "errorDescription": "Terminal Busy",
            "params": {},
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable) as exc:
            await adapter.charge(ChargeRequest(amount_kopecks=100))
        assert exc.value.code == "e06"


@pytest.mark.asyncio
async def test_cancel_does_not_raise_when_terminal_already_idle() -> None:
    """Interrupt outside S02/S03/S08 returns E08 — adapter must not
    propagate; cancel is best-effort."""
    async with MockTerminal({
        "Interrupt": [{
            "method": "Interrupt",
            "error": True, "errorCode": "E08",
            "errorDescription": "Interrupt prohibited",
            "params": {},
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        await adapter.cancel()  # must NOT raise


@pytest.mark.asyncio
async def test_get_last_result_by_uid_uses_correct_method() -> None:
    """When transaction_uid is provided we must call GetResultByUid,
    not GetLastResult — different buffers on the terminal side."""
    async with MockTerminal({
        "GetResultByUid": [{
            "method": "GetResultByUid",
            "error": False, "errorCode": "", "errorDescription": "",
            "params": {"transactionResult": "APPROVED", "transactionUid": "u-42"},
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.get_last_result(transaction_uid="u-42")
        assert result.status == "ok"
        assert result.transaction_uid == "u-42"
        assert mock.requests[0]["method"] == "GetResultByUid"
        assert mock.requests[0]["params"]["transactionUid"] == "u-42"


@pytest.mark.asyncio
async def test_probe_returns_descriptor_for_responsive_terminal() -> None:
    """The probe (used by LAN discovery) sends PingDevice then
    GetTerminalInfo and synthesises a TerminalDescriptor."""
    async with MockTerminal({
        "PingDevice": [{"method": "PingDevice", "error": False, "errorCode": "", "errorDescription": "", "params": {}}],
        "GetTerminalInfo": [{
            "method": "GetTerminalInfo",
            "error": False, "errorCode": "", "errorDescription": "",
            "params": {
                "terminalModel": "Verifone X990",
                "terminalSerialNumber": "V1E0207420",
                "currentApp": {"packageName": "com.paydustry.banking.monobank"},
            },
        }],
    }) as mock:
        descriptor = await SSITerminalAdapter.probe("127.0.0.1", mock.port)
        assert descriptor is not None
        assert descriptor.model == "Verifone X990"
        assert descriptor.serial == "V1E0207420"
        assert descriptor.kind == TerminalKind.mono_pos.value


@pytest.mark.asyncio
async def test_probe_returns_none_for_closed_port() -> None:
    """Probe must never raise on a quiet host — LAN discovery scans
    a whole /24 and a per-host failure should just skip it."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    assert await SSITerminalAdapter.probe("127.0.0.1", port) is None


# ---------------------------------------------------------------------
# PET-882 — refunds
# ---------------------------------------------------------------------

_OK_ACK = {"error": False, "errorCode": "", "errorDescription": "", "params": {}}
_IDLE = {
    "method": "GetStatus", "error": False, "errorCode": "",
    "errorDescription": "", "status": "S00", "params": {},
}


def _approved(method: str = "GetLastResult") -> dict:
    return {
        "method": method, "error": False, "errorCode": "", "errorDescription": "",
        "params": {
            "transactionResult": "APPROVED",
            "rrn": "1111111111111",
            "authCode": "AUTH99",
            "invoiceNum": "000777",
        },
    }


@pytest.mark.asyncio
async def test_refund_sends_the_payment_numbers_it_lives_by() -> None:
    """Повернення банк шукає за номерами САМОЇ оплати. Без них йому нічого
    знайти, і відмова прийде вже перед людиною."""
    async with MockTerminal({
        "Refund": [{"method": "Refund", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetLastResult": [_approved()],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.refund(RefundRequest(
            amount_kopecks=24500,
            rrn="9999999999999",
            auth_code="AUTH01",
        ))
        assert result.status == "ok"
        sent = next(r for r in mock.requests if r.get("method") == "Refund")
        assert sent["params"]["rrn"] == "9999999999999"
        assert sent["params"]["authCode"] == "AUTH01"
        assert sent["params"]["transAmount"] == "24500"
        assert sent["params"]["merchantId"] == "000000060007176"


@pytest.mark.asyncio
async def test_refund_refuses_to_go_without_a_reference() -> None:
    """Термінал прийняв би такий запит і відмовив; краще не починати."""
    async with MockTerminal({}) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable):
            await adapter.refund(RefundRequest(amount_kopecks=100))
        assert mock.requests == []


@pytest.mark.asyncio
async def test_void_cancels_by_the_terminal_receipt_number() -> None:
    async with MockTerminal({
        "Void": [{"method": "Void", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetLastResult": [_approved()],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.refund(RefundRequest(
            amount_kopecks=24500,
            invoice_num="000777",
            extras={"operation": "Void"},
        ))
        assert result.status == "ok"
        sent = next(r for r in mock.requests if r.get("method") == "Void")
        assert sent["params"]["invoiceNum"] == "000777"
        # Номери оплати скасуванню не потрібні — і не мусять летіти туди.
        assert "rrn" not in sent["params"]


@pytest.mark.asyncio
async def test_void_refuses_to_go_without_a_receipt_number() -> None:
    async with MockTerminal({}) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable):
            await adapter.refund(RefundRequest(
                amount_kopecks=100, extras={"operation": "Void"},
            ))
        assert mock.requests == []


@pytest.mark.asyncio
async def test_partial_void_is_its_own_method() -> None:
    async with MockTerminal({
        "PartialVoid": [{"method": "PartialVoid", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetLastResult": [_approved()],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        await adapter.refund(RefundRequest(
            amount_kopecks=5000,
            invoice_num="000777",
            extras={"operation": "PartialVoid"},
        ))
        assert any(r.get("method") == "PartialVoid" for r in mock.requests)


@pytest.mark.asyncio
async def test_refund_carries_our_idempotency_key() -> None:
    """Ключ народжується разом із наміром повернути; без нього другий клік
    касира зробив би друге повернення."""
    async with MockTerminal({
        "Refund": [{"method": "Refund", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetResultByUid": [_approved("GetResultByUid")],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        await adapter.refund(RefundRequest(
            amount_kopecks=100, rrn="1", transaction_uid="refund-intent-1",
        ))
        sent = next(r for r in mock.requests if r.get("method") == "Refund")
        assert sent["params"]["transactionUid"] == "refund-intent-1"


@pytest.mark.asyncio
async def test_a_refused_refund_is_an_answer_not_a_service_error() -> None:
    """Касир мусить побачити «відхилено» й піти проводити руками, а не
    помилку з'єднання."""
    async with MockTerminal({
        "Refund": [{"method": "Refund", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetLastResult": [{
            "method": "GetLastResult", "error": False, "errorCode": "",
            "errorDescription": "",
            "params": {"transactionResult": "DECLINED-ONLINE", "responseCode": "05"},
        }],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        result = await adapter.refund(RefundRequest(amount_kopecks=100, rrn="1"))
        assert result.status == "declined"


@pytest.mark.asyncio
async def test_an_unknown_operation_never_reaches_the_terminal() -> None:
    async with MockTerminal({}) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable):
            await adapter.refund(RefundRequest(
                amount_kopecks=100, rrn="1", extras={"operation": "Purchase"},
            ))
        assert mock.requests == []


# ---------------------------------------------------------------------
# Which merchant the operation belongs to (BH-180)
# ---------------------------------------------------------------------
#
# The step that asks the TERMINAL was missing, so a terminal carrying exactly
# one merchant refused everything that did not name it — including the till's
# refund window, which sends none (PET-918).


def _no_default(port: int) -> TerminalRegistration:
    reg = _registration(port)
    reg.default_merchant_id = None
    return reg


def _merchant_list(*ids: str) -> dict:
    return {"GetMerchantListDetailed": [{
        "method": "GetMerchantListDetailed",
        "error": False,
        "params": {"merchantList": [
            {"merchantId": mid, "terminalId": "T1", "merchantName": f"Shop {mid}"}
            for mid in ids
        ]},
    }]}


def _approved_refund() -> dict:
    return {
        "Refund": [{"method": "Refund", "error": False}],
        "GetStatus": [{"error": False, "status": "S00"}],
        "GetLastResult": [{"error": False, "params": {
            "transactionResult": "APPROVED", "rrn": "123456789012",
            "authCode": "654321", "responseCode": "00",
        }}],
    }


@pytest.mark.asyncio
async def test_a_terminal_with_one_merchant_needs_no_merchant_id():
    responses = {**_approved_refund(), **_merchant_list("000000060007176")}
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        result = await adapter.refund(RefundRequest(
            amount_kopecks=21900, rrn="123456789012", auth_code="654321",
        ))

    assert result.status == "ok"
    refund = next(r for r in term.requests if r.get("method") == "Refund")
    assert refund["params"]["merchantId"] == "000000060007176"


@pytest.mark.asyncio
async def test_several_merchants_still_refuse_and_name_them():
    """Picking one would move money to the wrong merchant, and only the caller
    knows which one the original payment used."""
    responses = {**_approved_refund(), **_merchant_list("111", "222")}
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        with pytest.raises(TerminalUnavailable) as err:
            await adapter.refund(RefundRequest(
                amount_kopecks=21900, rrn="123456789012",
            ))

    assert err.value.code == "missing_merchant"
    assert "111" in str(err.value) and "222" in str(err.value)
    assert not any(r.get("method") == "Refund" for r in term.requests), \
        "the refund was sent despite the refusal"


@pytest.mark.asyncio
async def test_a_terminal_that_cannot_answer_is_refused_not_guessed():
    responses = {**_approved_refund()}  # no merchant list → mock answers E05
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        with pytest.raises(TerminalUnavailable) as err:
            await adapter.refund(RefundRequest(
                amount_kopecks=21900, rrn="123456789012",
            ))

    # The mock has no merchant list, so it answers the protocol's own "unknown
    # method" error — and that code is what reaches the caller.
    assert err.value.code == "e05"
    assert any(
        r.get("method") == "GetMerchantListDetailed" for r in term.requests
    ), "the terminal was never asked — this is the old refuse-outright path"
    assert not any(r.get("method") == "Refund" for r in term.requests)


@pytest.mark.asyncio
async def test_a_named_merchant_is_used_without_asking_the_terminal():
    responses = {**_approved_refund(), **_merchant_list("111", "222")}
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        result = await adapter.refund(RefundRequest(
            amount_kopecks=21900, rrn="123456789012", merchant_id="222",
        ))

    assert result.status == "ok"
    assert not any(
        r.get("method") == "GetMerchantListDetailed" for r in term.requests
    ), "asked the terminal although the caller had already said which merchant"
    refund = next(r for r in term.requests if r.get("method") == "Refund")
    assert refund["params"]["merchantId"] == "222"


@pytest.mark.asyncio
async def test_the_registered_default_is_used_without_asking_the_terminal():
    responses = {**_approved_refund(), **_merchant_list("111", "222")}
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_registration(term.port))  # has a default

        result = await adapter.refund(RefundRequest(
            amount_kopecks=21900, rrn="123456789012",
        ))

    assert result.status == "ok"
    assert not any(
        r.get("method") == "GetMerchantListDetailed" for r in term.requests
    )


@pytest.mark.asyncio
async def test_a_charge_without_a_merchant_works_the_same_way():
    """The same gap sat in the payment path; the till only hid it by sending
    the merchant itself."""
    responses = {
        "Purchase": [{"method": "Purchase", "error": False}],
        "GetStatus": [{"error": False, "status": "S00"}],
        "GetLastResult": [{"error": False, "params": {
            "transactionResult": "APPROVED", "rrn": "1", "authCode": "2",
            "responseCode": "00",
        }}],
        **_merchant_list("000000060007176"),
    }
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        result = await adapter.charge(ChargeRequest(amount_kopecks=100))

    assert result.status == "ok"
    purchase = next(r for r in term.requests if r.get("method") == "Purchase")
    assert purchase["params"]["merchantId"] == "000000060007176"


@pytest.mark.asyncio
async def test_the_same_merchant_listed_twice_is_still_one_merchant():
    """Some firmware lists a merchant once per terminalId. That is one
    merchant and no choice to make, not a reason to refuse."""
    responses = {**_approved_refund(), **_merchant_list("111", "111")}
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        result = await adapter.refund(RefundRequest(
            amount_kopecks=21900, rrn="123456789012",
        ))

    assert result.status == "ok"
    refund = next(r for r in term.requests if r.get("method") == "Refund")
    assert refund["params"]["merchantId"] == "111"


@pytest.mark.asyncio
async def test_two_merchants_listed_twice_each_are_still_two():
    """De-duplication must not turn a real choice into a guess."""
    responses = {**_approved_refund(), **_merchant_list("111", "111", "222", "222")}
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        with pytest.raises(TerminalUnavailable) as err:
            await adapter.refund(RefundRequest(
                amount_kopecks=21900, rrn="123456789012",
            ))

    assert "111" in str(err.value) and "222" in str(err.value)
    assert not any(r.get("method") == "Refund" for r in term.requests)


@pytest.mark.asyncio
async def test_a_busy_terminal_keeps_its_own_reason():
    """The terminal answering "busy" to the merchant question must not reach
    the cashier as "no merchant configured" — support would chase the wrong
    thing (found by review)."""
    responses = {
        **_approved_refund(),
        "GetMerchantListDetailed": [{
            "method": "GetMerchantListDetailed", "error": True,
            "errorCode": "E06", "errorDescription": "Термінал зайнятий",
        }],
    }
    async with MockTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        with pytest.raises(TerminalUnavailable) as err:
            await adapter.refund(RefundRequest(
                amount_kopecks=21900, rrn="123456789012",
            ))

    assert err.value.code == "e06", f"lost the terminal's own code: {err.value.code}"
    assert not any(r.get("method") == "Refund" for r in term.requests)


@pytest.mark.asyncio
async def test_the_money_command_does_not_tread_on_the_merchant_question(monkeypatch):
    """The protocol wants at least 0.25s between requests, and asking the
    terminal for its merchants puts a new request immediately before the one
    that moves money (found by review)."""
    import time

    from src.services.terminals import ssi as ssi_module

    monkeypatch.setattr(ssi_module, "INTER_REQUEST_PAUSE_S", 0.4)

    class _TimedTerminal(MockTerminal):
        def __init__(self, responses: dict) -> None:
            super().__init__(responses)
            self.stamps: list[tuple[str, float]] = []

        def _next_response(self, method: str) -> dict:
            self.stamps.append((method, time.monotonic()))
            return super()._next_response(method)

    responses = {**_approved_refund(), **_merchant_list("111")}
    async with _TimedTerminal(responses) as term:
        adapter = SSITerminalAdapter(_no_default(term.port))

        await adapter.refund(RefundRequest(
            amount_kopecks=21900, rrn="123456789012",
        ))

    asked = next(t for m, t in term.stamps if m == "GetMerchantListDetailed")
    sent = next(t for m, t in term.stamps if m == "Refund")
    assert sent - asked >= 0.3, f"only {sent - asked:.3f}s between the two"


@pytest.mark.asyncio
async def test_a_failing_close_does_not_lose_the_ssi_result(monkeypatch) -> None:
    """The socket release can itself throw on a half-dead socket, and it
    runs in a `finally` — so an unguarded `close()` replaces whatever the
    caller was about to return. On a terminal that had just approved a
    payment that turns an approval into an error for money which has
    already moved. The real socket of the mock terminal cannot be made to
    fail on close, so the connection is scripted here."""
    from src.services.terminals import ssi as ssi_module

    reply = {"method": "GetStatus", "responseCode": "0000", "status": "S00"}
    wire = encode_frame(reply)

    class _SlicingReader:
        """Serves the framed reply in the exact slices SSI asks for."""

        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        async def readexactly(self, n: int) -> bytes:
            chunk = self._data[self._pos : self._pos + n]
            self._pos += n
            if len(chunk) < n:
                raise asyncio.IncompleteReadError(chunk, n)
            return chunk

    class _ThrowingWriter:
        def __init__(self) -> None:
            self.closed = 0

        def write(self, data: bytes) -> None:
            return None

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            self.closed += 1
            raise OSError("close failed")

        async def wait_closed(self) -> None:
            raise OSError("wait_closed failed")

    writer = _ThrowingWriter()

    async def fake_open_connection(host, port):
        return _SlicingReader(wire), writer

    monkeypatch.setattr(ssi_module.asyncio, "open_connection", fake_open_connection)

    response = await ssi_module.send_tcp(
        "192.168.1.50", 9100, {"method": "GetStatus"},
    )

    assert response == reply
    assert writer.closed == 1


# ---------------------------------------------------------------------
# PET-1304 — did a byte of the request ever leave this machine?
# ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_connection_says_the_request_never_left() -> None:
    """Nothing was written because there was no socket to write to: the port
    is shut. This is the fact the route frees the operation's key on, and the
    code alone cannot carry it — `unreachable` is raised by a dying socket
    too."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()

    with pytest.raises(TerminalUnavailable) as raised:
        await send_tcp("127.0.0.1", port, {"method": "PingDevice"}, timeout=2.0)
    assert raised.value.code == "unreachable"
    assert raised.value.nothing_sent is True


@pytest.mark.asyncio
async def test_a_connection_that_dies_after_the_write_says_nothing_of_the_kind() -> None:
    """The socket was there, the frame went to it, and the other end hung up.
    A partial write is a send: the money may have moved, and this failure must
    not read as "nothing was sent"."""
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(TerminalUnavailable) as raised:
            await send_tcp("127.0.0.1", port, {"method": "PingDevice"}, timeout=2.0)
    finally:
        server.close()
        await server.wait_closed()
    assert raised.value.nothing_sent is False


@pytest.mark.asyncio
async def test_a_refused_connection_after_the_purchase_went_out_keeps_the_key(
    monkeypatch,
) -> None:
    """The cable is pulled BETWEEN the two steps of a Purchase. The connect
    for step 2 wrote no byte, and the transport says so — but step 1 is
    already with the terminal and the card has been read. The operation's
    answer must be that the money may have moved."""
    async def scripted(self, message, **_kwargs):
        method = message.get("method")
        if method == "Purchase" and message.get("step") == "1":
            return {"method": "Purchase", **_OK_ACK}
        if method == "GetStatus":
            return {"method": "GetStatus", "status": "S08", **_OK_ACK}
        if method in ("GetResultByUid", "GetLastResult"):
            return {
                "method": method,
                "error": False, "errorCode": "", "errorDescription": "",
                "params": {"transactionResult": "FIRST_STEP_COMPLETED"},
            }
        if method == "Purchase" and message.get("step") == "2":
            raise TerminalUnavailable(
                "cannot connect to 127.0.0.1:3000: refused",
                code="unreachable",
                nothing_sent=True,
            )
        raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(SSITerminalAdapter, "_send", scripted)
    adapter = SSITerminalAdapter(_registration(3000))

    with pytest.raises(TerminalUnavailable) as raised:
        await adapter.charge(ChargeRequest(
            amount_kopecks=24500, transaction_uid="pet-card:between-steps",
        ))
    assert raised.value.code == "unreachable"
    assert raised.value.nothing_sent is False


@pytest.mark.asyncio
async def test_a_money_frame_that_failed_without_saying_counts_as_sent() -> None:
    """The send of a money-moving frame failed and said nothing about the
    bytes: a socket that died is not a socket that was never opened. From
    then on the operation keeps its key, whatever a later connect says about
    its own bytes."""
    trace = MoneyFrameTrace()

    async def died_after_the_write(message: dict) -> dict:
        raise TerminalUnavailable("socket died mid-frame", code="unreachable")

    with pytest.raises(TerminalUnavailable):
        await trace.send(died_after_the_write, {"method": "Purchase", "step": "1"})

    refused_later = TerminalUnavailable(
        "cannot connect", code="unreachable", nothing_sent=True,
    )
    trace.seal(refused_later)
    assert refused_later.nothing_sent is False


_E21_NOT_FOUND = {
    "error": True,
    "errorCode": "E21",
    "errorDescription": "",
    "params": {"errorDetails": "Operation with this UID not found"},
}


def _two_step_terminal(sent: list, *, first_status: str, uid_answers: list):
    """Scripted terminal: GetStatus answers `first_status` until step:2 is
    sent, then S00. GetResultByUid pops `uid_answers` in order;
    GetLastResult returns an approved final result."""
    async def scripted(self, message, **_kwargs):
        sent.append(message)
        method = message.get("method")
        if method == "Purchase":
            return {"method": "Purchase", **_OK_ACK, "params": {}}
        if method == "GetStatus":
            step_two_sent = any(
                m.get("method") == "Purchase" and m.get("step") == "2"
                for m in sent
            )
            status = "S00" if step_two_sent else first_status
            return {"method": "GetStatus", "status": status, **_OK_ACK}
        if method == "GetResultByUid":
            return {"method": method, **uid_answers.pop(0)}
        if method == "GetLastResult":
            return _approved("GetLastResult")
        if method == "GetLastReceipt":
            return {"method": method, **_OK_ACK, "params": {}}
        raise AssertionError(f"unexpected method {method}")
    return scripted


@pytest.mark.asyncio
async def test_s08_with_unknown_uid_still_sends_step_two(monkeypatch) -> None:
    """Field case on a Mono SSI terminal: after step:1 the terminal parks in
    S08 and GetResultByUid answers E21 for the uid. Step:2 must still go out,
    and the final result (also E21 by uid) comes from GetLastResult."""
    sent: list = []
    monkeypatch.setattr(SSITerminalAdapter, "_send", _two_step_terminal(
        sent, first_status="S08",
        uid_answers=[dict(_E21_NOT_FOUND), dict(_E21_NOT_FOUND)],
    ))
    adapter = SSITerminalAdapter(_registration(3000))

    result = await adapter.charge(ChargeRequest(
        amount_kopecks=24500, transaction_uid="pet-card:s08-e21",
    ))

    steps = [m.get("step") for m in sent if m.get("method") == "Purchase"]
    assert steps == ["1", "2"]
    assert result.status == "ok"


@pytest.mark.asyncio
async def test_outside_s08_a_failed_result_lookup_still_raises(monkeypatch) -> None:
    """When the terminal returns to S00 the uid lookup is the outcome: an
    E21 there is not swallowed and no step:2 is sent."""
    sent: list = []
    monkeypatch.setattr(SSITerminalAdapter, "_send", _two_step_terminal(
        sent, first_status="S00", uid_answers=[dict(_E21_NOT_FOUND)],
    ))
    adapter = SSITerminalAdapter(_registration(3000))

    with pytest.raises(TerminalUnavailable) as raised:
        await adapter.charge(ChargeRequest(
            amount_kopecks=24500, transaction_uid="pet-card:s00-e21",
        ))

    assert raised.value.code == "e21"
    assert [m.get("step") for m in sent if m.get("method") == "Purchase"] == ["1"]


# ---------------------------------------------------------------------------
# A result that is not an outcome is never a refusal (PET-1718)
#
# A till reads «declined» as safe to charge again. A placeholder, an empty
# value or one we do not know does not say the money stayed put, so each
# path that hands a result to the till raises `result_unknown` instead.
# ---------------------------------------------------------------------------


def _last_result(raw: str, method: str = "GetLastResult") -> dict:
    return {"method": method, **_OK_ACK, "params": {"transactionResult": raw}}


@pytest.mark.asyncio
async def test_recovery_of_an_unfinished_operation_is_unknown_not_declined() -> None:
    async with MockTerminal({"GetLastResult": [_last_result("FIRST_STEP_COMPLETED")]}) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable) as caught:
            await adapter.get_last_result()
    assert caught.value.code == "result_unknown"


@pytest.mark.asyncio
async def test_a_single_step_charge_with_an_unknown_result_is_unknown() -> None:
    async with MockTerminal({
        "Purchase": [{"method": "Purchase", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetLastResult": [_last_result("PROCESSING")],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable) as caught:
            await adapter.charge(ChargeRequest(amount_kopecks=100))
    assert caught.value.code == "result_unknown"


@pytest.mark.asyncio
async def test_a_charge_still_on_its_first_step_after_step_two_is_unknown() -> None:
    async with MockTerminal({
        "Purchase": [{"method": "Purchase", **_OK_ACK}],
        "GetStatus": [{**_IDLE, "status": "S08"}, _IDLE],
        "GetLastResult": [_last_result("FIRST_STEP_COMPLETED")],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable) as caught:
            await adapter.charge(ChargeRequest(amount_kopecks=100))
    assert caught.value.code == "result_unknown"
    assert [r["step"] for r in mock.requests if r.get("method") == "Purchase"] == ["1", "2"]


@pytest.mark.asyncio
async def test_a_refund_with_an_empty_result_is_unknown() -> None:
    async with MockTerminal({
        "Refund": [{"method": "Refund", **_OK_ACK}],
        "GetStatus": [_IDLE],
        "GetLastResult": [_last_result("")],
    }) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        with pytest.raises(TerminalUnavailable) as caught:
            await adapter.refund(RefundRequest(amount_kopecks=100, rrn="1"))
    assert caught.value.code == "result_unknown"


async def _outcome_on_path(path: str, raw: str):
    """Drive one result-reading path with the terminal answering `raw`."""
    responses: dict = {
        "GetStatus": [_IDLE],
        "GetLastResult": [_last_result(raw)],
    }
    if path == "final":
        responses["GetStatus"] = [{**_IDLE, "status": "S08"}, _IDLE]
        responses["GetLastResult"] = [
            _last_result("FIRST_STEP_COMPLETED"), _last_result(raw),
        ]
    if path in ("single", "final"):
        responses["Purchase"] = [{"method": "Purchase", **_OK_ACK}]
    if path == "refund":
        responses["Refund"] = [{"method": "Refund", **_OK_ACK}]
    async with MockTerminal(responses) as mock:
        adapter = SSITerminalAdapter(_registration(mock.port))
        if path == "recovery":
            return await adapter.get_last_result()
        if path == "refund":
            return await adapter.refund(RefundRequest(amount_kopecks=100, rrn="1"))
        return await adapter.charge(ChargeRequest(amount_kopecks=100))


_RESULT_PATHS = ["recovery", "single", "final", "refund"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _RESULT_PATHS)
async def test_a_card_refusal_from_the_spec_is_declined(path: str) -> None:
    result = await _outcome_on_path(path, "INSUFFICIENT_BALANCE")
    assert result.status == "declined"
    assert result.raw_transaction_result == "INSUFFICIENT_BALANCE"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _RESULT_PATHS)
async def test_an_operation_in_progress_is_unknown(path: str) -> None:
    with pytest.raises(TerminalUnavailable) as caught:
        await _outcome_on_path(path, "IN_PROGRESS")
    assert caught.value.code == "result_unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["CONNECTION_TIMEOUT", "PRINTER_ERROR"])
async def test_a_host_timeout_or_printer_error_is_unknown_not_declined(raw: str) -> None:
    """A host timeout may follow an approval the terminal never heard back,
    and a printer error may follow an approved charge: neither says the money
    stayed put, so neither may be read as a refusal."""
    with pytest.raises(TerminalUnavailable) as caught:
        await _outcome_on_path("single", raw)
    assert caught.value.code == "result_unknown"
