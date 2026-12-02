"""SSI ECR JSON adapter — Monobank / PrivatBank / Raiffeisen / Pivdenny.

Wire protocol details (from SSI doc 1.4.1, indexed in MemPalace under
wing=barhandler, room=architecture):

- TCP socket on port 3000, frame layout:
      <STX 02 66 01> <LEN 2B big-endian> <DATA UTF-8 JSON ≤64K> <LRC 1B>
  LRC = XOR of every DATA byte.
- HTTP variant on port 3001 with plain JSON body (no framing) — we
  default to TCP because it's the broadly-supported transport; HTTP
  is opt-in via TerminalNetworkAddress.use_http.
- 15-second per-request timeout, ≥0.25s pause between requests.
- No auth — terminal trusted on LAN.

The protocol's async pattern is "ack-then-poll": every financial
operation returns `{error: false}` immediately and moves to a non-S00
status; the host polls `GetStatus` until S00, then reads the final
outcome via `GetLastResult`. We bake that loop into `charge()` so the
route layer just awaits a single coroutine.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Optional

from src.models.terminal import (
    AcquirerResult,
    ChargeRequest,
    RefundRequest,
    TerminalDescriptor,
    TerminalKind,
    TerminalNetworkAddress,
    TerminalRegistration,
    TerminalTransport,
    make_network_terminal_id,
)
from src.services.terminals.base import (
    MerchantInfo,
    MoneyFrameTrace,
    TerminalAdapter,
    TerminalUnavailable,
)

logger = logging.getLogger(__name__)


STX_PREFIX = bytes([0x02, 0x66, 0x01])  # STX + protocol_id + version
DEFAULT_TCP_PORT = 3000
DEFAULT_HTTP_PORT = 3001
REQUEST_TIMEOUT_S = 15.0  # protocol max (sec 1.1)
INTER_REQUEST_PAUSE_S = 0.30  # > 0.25 protocol minimum
STATUS_POLL_INTERVAL_S = 0.5
STATUS_POLL_MAX_S = 180.0  # outer cap: cardholder can take a couple of minutes

# Outcome mapping (transactionResult table of the SSI ECR JSON protocol
# v1.3.2). Approvals → ok; explicit cancel → cancelled; a definite refusal
# listed in `DECLINED_RESULTS` → declined, with the SSI verbatim value passed
# up so the operator sees specifics. Any other value (IN_PROGRESS, an empty
# one, the first-step placeholder, a host timeout, a printer error that may
# follow an approval, a value we do not know) does not say whether the money
# moved, so it is never reported as a refusal: it is raised as
# `result_unknown` (see `_require_outcome`), or a till would read it as safe
# to charge again.
_OK_RESULTS = {"OK", "APPROVED", "APPROVED_ONLINE", "APPROVED_OFFLINE", "COMPLETED"}
_CANCELLED_RESULTS = {"CANCELLED", "CANCELLED_BEFORE_START"}
#: Public: the charge claim reads these as a named refusal too.
DECLINED_RESULTS: frozenset[str] = frozenset({
    "DECLINED_ONLINE",
    "DECLINED_OFFLINE",
    "CARD_DECLINED_ONLINE",
    "FORCED_DECLINED_OFFLINE",
    "INSUFFICIENT_BALANCE",
    "CARD_BLOCKED",
    "UNSUPPORTED_CARD",
    "PIN_ERROR",
    "CARD_ERROR",
    "EMV_ERROR",
    "TRY_AGAIN",
    "TRY_AGAIN_PHONE",
    "FAILED",
    "MESSAGE_ERROR",
    "NO_CONNECTION",
    "CONNECTION_ERROR",
    "INTERNAL_ERROR",
    "KEY_ERROR",
    "SIGNATURE_VERIFICATION_ERROR",
    "BATCH_UPLOAD_NEEDED",
    "BATCH_CLOSE_NEEDED",
})
#: Status of a result that is not an outcome yet; never leaves this module.
_UNRESOLVED = "unresolved"
_INTERRUPTABLE_STATUSES = {"S02", "S03", "S08"}  # cancel() works in these only
_IDLE_STATUSES = {"S00", "S08"}  # charge complete + ready for next op


# ---------------------------------------------------------------------------
# Frame helpers (TCP transport)
# ---------------------------------------------------------------------------


def calc_lrc(payload: bytes) -> int:
    """XOR every byte of the DATA segment. Doc 6.1 algorithm verbatim."""
    lrc = 0
    for b in payload:
        lrc ^= b
    return lrc


def encode_frame(message: dict) -> bytes:
    """Build a complete TCP frame from a JSON-able dict.

    Doc §1.3 grammar: STX(3) + LEN(2 BE) + DATA + LRC(1). LEN counts
    only the DATA bytes — STX and LEN themselves are excluded.
    """
    data = json.dumps(message, ensure_ascii=False).encode("utf-8")
    if len(data) > 0xFFFF:
        raise ValueError(f"DATA exceeds 64K limit ({len(data)} bytes)")
    return STX_PREFIX + len(data).to_bytes(2, "big") + data + bytes([calc_lrc(data)])


class FrameError(ValueError):
    """Raised on STX mismatch or LRC failure — typically means the
    other end isn't speaking SSI, or the wire got corrupted."""


def decode_frame(buffer: bytes) -> dict:
    """Decode a complete frame. Raises FrameError on bad STX / LRC."""
    if len(buffer) < 6:
        raise FrameError(f"frame too short: {len(buffer)} bytes")
    if buffer[:3] != STX_PREFIX:
        raise FrameError(f"bad STX prefix: {buffer[:3].hex()}")
    data_len = int.from_bytes(buffer[3:5], "big")
    if len(buffer) < 5 + data_len + 1:
        raise FrameError(
            f"truncated frame: header says {data_len} data bytes, "
            f"got {len(buffer) - 6} after STX+LEN+LRC",
        )
    data = buffer[5 : 5 + data_len]
    received_lrc = buffer[5 + data_len]
    expected_lrc = calc_lrc(data)
    if received_lrc != expected_lrc:
        raise FrameError(
            f"LRC mismatch: got {received_lrc:#04x}, expected {expected_lrc:#04x}",
        )
    return json.loads(data.decode("utf-8"))


async def send_tcp(host: str, port: int, message: dict, timeout: float = REQUEST_TIMEOUT_S) -> dict:
    """Open a TCP connection, send one framed message, read the framed
    response, close. Caller is responsible for the ≥0.25s pause between
    consecutive calls."""
    method = message.get("method", "?")
    logger.info("[ssi %s:%s] → %s: %s", host, port, method, json.dumps(message, ensure_ascii=False))
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        logger.warning(
            "[ssi %s:%s] connect failed for %s: the connection was never "
            "opened, so no byte of THIS request was written. Whether a frame "
            "that can move money went out earlier in the same operation is "
            "decided by the operation's own record, not here: %s",
            host, port, method, exc,
        )
        # PET-1304 — the one failure of this function that can say no byte of
        # the request left this machine: there was no socket to write it to.
        # The connection is opened before the frame is written, so the port
        # being shut, the host being unreachable and the connect timing out
        # all land here and nowhere else. Every other failure below happens
        # with the frame already handed to the socket.
        raise TerminalUnavailable(
            f"cannot connect to {host}:{port}: {exc}",
            code="unreachable",
            nothing_sent=True,
        ) from exc

    try:
        writer.write(encode_frame(message))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        # Header first so we know how many DATA bytes to read.
        header = await asyncio.wait_for(reader.readexactly(5), timeout=timeout)
        if header[:3] != STX_PREFIX:
            raise FrameError(f"bad STX in response: {header[:3].hex()}")
        data_len = int.from_bytes(header[3:5], "big")
        rest = await asyncio.wait_for(
            reader.readexactly(data_len + 1),  # +1 for LRC
            timeout=timeout,
        )
        response = decode_frame(header + rest)
        logger.info(
            "[ssi %s:%s] ← %s: %s",
            host, port, method,
            json.dumps(response, ensure_ascii=False),
        )
        return response
    except asyncio.TimeoutError as exc:
        logger.warning("[ssi %s:%s] timeout on %s after %.1fs", host, port, method, timeout)
        raise TerminalUnavailable(
            f"timeout talking to {host}:{port}",
            code="timeout",
        ) from exc
    except (OSError, asyncio.IncompleteReadError) as exc:
        logger.warning("[ssi %s:%s] transport error on %s: %s", host, port, method, exc)
        raise TerminalUnavailable(
            f"transport error talking to {host}:{port}: {exc}",
            code="unreachable",
        ) from exc
    except FrameError as exc:
        logger.warning("[ssi %s:%s] malformed frame on %s: %s", host, port, method, exc)
        raise TerminalUnavailable(
            f"malformed SSI response from {host}:{port}: {exc}",
            code="protocol_error",
        ) from exc
    finally:
        # BOTH halves of the release go inside the guard. `close()` on a
        # half-dead socket can raise, and raising from `finally` replaces
        # whatever the caller was about to return — on a terminal that had
        # just approved a payment that turned an approval into an error for
        # money which had already moved.
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # noqa: BLE001 — close may double-fault
            pass


# ---------------------------------------------------------------------------
# Adapter (probe-only in this commit; methods land in commit 2)
# ---------------------------------------------------------------------------


class SSITerminalAdapter(TerminalAdapter):
    """Implementation of TerminalAdapter for the SSI ECR JSON protocol.

    The class deliberately stays stateless beyond the registration so
    rerouting after a terminal reboot or DHCP change is a no-op — the
    registry rewrites the descriptor and the next charge() picks up
    the new address from `self.descriptor.network`.
    """

    @classmethod
    async def probe(cls, host: str, port: int = DEFAULT_TCP_PORT) -> Optional[TerminalDescriptor]:
        """Send PingDevice; if we get a valid SSI frame back, ask for
        GetTerminalInfo to flesh out the descriptor. On any transport
        or protocol error we return None so the LAN scan can move on
        quietly."""
        try:
            pong = await send_tcp(host, port, {"method": "PingDevice"}, timeout=2.0)
        except (TerminalUnavailable, FrameError):
            return None
        if not isinstance(pong, dict) or pong.get("method") != "PingDevice":
            return None

        # Best-effort: enrich with model + serial. If it fails we still
        # return a usable descriptor — operator can register and refine.
        model: Optional[str] = None
        serial: Optional[str] = None
        kind_hint: Optional[TerminalKind] = None
        try:
            info = await send_tcp(host, port, {"method": "GetTerminalInfo"}, timeout=5.0)
            params = info.get("params", {}) if isinstance(info, dict) else {}
            # Android shape: terminalModel + terminalSerialNumber + currentApp
            model = params.get("terminalModel") or params.get("model")
            serial = params.get("terminalSerialNumber") or params.get("pos_sn")
            current = params.get("currentApp") or {}
            package = (current.get("packageName") or "").lower() if isinstance(current, dict) else ""
            kind_hint = _kind_from_package(package)
        except (TerminalUnavailable, FrameError):
            pass

        terminal_id = make_network_terminal_id(host, port, serial)
        label = f"{model or 'SSI POS'} @ {host}"
        if serial:
            label = f"{label} (s/n {serial})"

        return TerminalDescriptor(
            id=terminal_id,
            transport=TerminalTransport.network,
            label=label,
            kind=kind_hint,
            model=model,
            serial=serial,
            network=TerminalNetworkAddress(host=host, port=port),
        )

    # ----- adapter methods --------------------------------------------

    def _addr(self) -> tuple[str, int]:
        net = self.descriptor.network
        if net is None:
            raise TerminalUnavailable(
                f"terminal {self.descriptor.id} has no network address",
                code="not_configured",
            )
        return net.host, net.port

    async def _send(self, message: dict, timeout: float = REQUEST_TIMEOUT_S) -> dict:
        host, port = self._addr()
        return await send_tcp(host, port, message, timeout=timeout)

    async def _ping_once(self) -> bool:
        """Quick liveness; failures raise, the base `ping` logs them."""
        response = await self._send({"method": "PingDevice"}, timeout=3.0)
        return isinstance(response, dict) and response.get("error") is False

    async def get_info(self) -> dict:
        """Full GetTerminalInfo. Caller deals with the Android/Linux
        shape divergence by checking for `terminalModel` vs `model`."""
        response = await self._send({"method": "GetTerminalInfo"}, timeout=5.0)
        _raise_if_error(response)
        return response.get("params") or {}

    async def list_merchants(self) -> list[MerchantInfo]:
        """GetMerchantListDetailed — single-merchant terminals return
        a one-element list which the frontend renders as a disabled
        select."""
        response = await self._send({"method": "GetMerchantListDetailed"}, timeout=5.0)
        _raise_if_error(response)
        merchants_raw = (response.get("params") or {}).get("merchantList") or []
        out: list[MerchantInfo] = []
        for entry in merchants_raw:
            if not isinstance(entry, dict):
                continue
            out.append(
                MerchantInfo(
                    merchant_id=str(entry.get("merchantId") or ""),
                    terminal_id=entry.get("terminalId"),
                    merchant_name=entry.get("merchantName"),
                ),
            )
        return out

    async def _resolve_merchant_id(
        self, requested: Optional[str], *, operation: str = "operation",
    ) -> str:
        """Which merchant this operation belongs to.

        Order: what the caller named, then the default recorded when the
        terminal was registered, then the terminal itself.

        BH-180 — that last step was missing, so a terminal carrying exactly
        one merchant refused every request that did not name it. Nothing was
        being chosen there: with one merchant there is no choice to make. It
        showed up as a refund the till could not run (PET-918), because the
        refund window sends no merchant and nobody had recorded a default.

        With several merchants we still refuse, and now say which ones exist.
        Taking the first would move money to the wrong merchant quietly, and
        only the caller knows which one the original payment used.
        """
        if requested:
            return requested
        if self.registration.default_merchant_id:
            return self.registration.default_merchant_id
        try:
            merchants = await self.list_merchants()
        except TerminalUnavailable:
            # Keep the terminal's own reason. Calling a busy or unreachable
            # terminal "no merchant configured" sends support hunting the
            # wrong thing (found by review).
            raise
        except Exception as exc:  # noqa: BLE001 — odd firmware, broken frame
            raise TerminalUnavailable(
                "could not ask the terminal which merchants it has: "
                f"{exc}",
                code="merchant_lookup_failed",
            ) from exc
        # Same id twice (one per terminalId) is one merchant, not a choice.
        usable = list(dict.fromkeys(m.merchant_id for m in merchants if m.merchant_id))
        if len(usable) == 1:
            # Loud on purpose for a refund: the money goes to the merchant the
            # terminal has TODAY, and only the caller knows which one the
            # original payment used. Safe when there is one and always has
            # been; a reconfigured terminal is the case this cannot see.
            logger.warning(
                "[%s] %s without a merchant_id — using the terminal's only "
                "one (%s); the caller should name it",
                self.descriptor.id, operation, usable[0],
            )
            # The protocol wants breathing room between requests, and the next
            # one moves money (found by review).
            await asyncio.sleep(INTER_REQUEST_PAUSE_S)
            return usable[0]
        if not usable:
            raise TerminalUnavailable(
                "no merchant_id provided and the terminal reports no merchants",
                code="missing_merchant",
            )
        raise TerminalUnavailable(
            "no merchant_id provided and the terminal has several: "
            + ", ".join(usable),
            code="missing_merchant",
        )

    async def charge(self, request: ChargeRequest) -> AcquirerResult:
        """End-to-end Purchase, and the one place the operation's own fact
        about the money is settled.

        PET-1304 — a failure that leaves here must say whether a byte of a
        `Purchase` can have gone out, because the route frees this operation's
        idempotency key on that fact and on nothing else. The transport knows
        it for the connection it opened; only here is it known for the whole
        operation, which opens one connection per request.
        """
        wire = MoneyFrameTrace()
        try:
            return await self._charge(request, wire)
        except TerminalUnavailable as exc:
            wire.seal(exc)
            raise

    async def _charge(
        self, request: ChargeRequest, wire: MoneyFrameTrace,
    ) -> AcquirerResult:
        """End-to-end Purchase flow per doc §3.1:

            1. send Purchase, terminal acks {error: false}
            2. poll GetStatus until terminal returns to S00 or S08
            3. fetch final outcome via GetLastResult (or GetResultByUid
               when we have an external uid)

        Times out after STATUS_POLL_MAX_S (3 minutes) and Interrupts —
        a runaway transaction never blocks the manager event loop.
        """
        merchant_id = await self._resolve_merchant_id(
            request.merchant_id, operation="charge",
        )

        params: dict = {
            "transAmount": str(request.amount_kopecks),
            "transCurrency": request.currency,
            "merchantId": merchant_id,
        }
        if request.transaction_uid:
            params["transactionUid"] = request.transaction_uid
        if request.discounted_amount_kopecks is not None:
            params["discountedAmount"] = str(request.discounted_amount_kopecks)
        if self.registration.default_terminal_id:
            params["terminalId"] = self.registration.default_terminal_id
        for k, v in request.extras.items():
            params.setdefault(k, v)

        logger.info(
            "[%s] charge starting: amount=%s currency=%s merchant=%s uid=%s",
            self.descriptor.id,
            request.amount_kopecks,
            request.currency,
            merchant_id,
            request.transaction_uid,
        )
        from src.services.log_uplink import emit_event
        emit_event(
            "charge_started",
            terminal_id=self.descriptor.id,
            amount_kopecks=request.amount_kopecks,
            currency=request.currency,
            merchant_id=merchant_id,
            transaction_uid=request.transaction_uid,
        )
        # The frame that moves the money, sent through the operation's record
        # of whether any of it reached the socket (PET-1304).
        ack = await wire.send(
            self._send, {"method": "Purchase", "step": "1", "params": params},
        )
        # Business-class error on the ack (operator cancelled, card
        # declined at swipe, EMV failure) is a legitimate transaction
        # outcome — surface as AcquirerResult, not as a 503. The route
        # layer wraps this in HTTP 200 and the frontend renders
        # "Скасовано" / "Відхилено" instead of a service-error toast.
        business = _business_error_to_result(ack)
        if business is not None:
            logger.info(
                "[%s] charge business-rejected at ack: status=%s code=%s",
                self.descriptor.id, business.status, business.error_code,
            )
            return business
        _raise_if_error(ack, default_code="charge_rejected")
        logger.info("[%s] charge ack OK, polling for completion", self.descriptor.id)

        # The terminal is now busy. Poll status, interrupting after the
        # overall window so a stalled cashier interaction can't block
        # the event loop indefinitely.
        idle_status = await self._wait_idle()
        logger.info(
            "[%s] charge idle reached (status=%s), fetching first-step result",
            self.descriptor.id, idle_status,
        )

        # Mono/Privat SSI is a TWO-STEP purchase per doc §3.1 — step:1
        # reads the card and shows the amount, terminal parks in S08
        # ("Очікується другий крок"), GetLastResult returns
        # transactionResult="FIRST_STEP_COMPLETED" with the PAN/track but
        # no authCode/rrn. The ECR MUST then send Purchase step:2 to
        # actually authorise the transaction. Without step:2 the operator
        # sees the card read, then "decline" — the bank never sees the
        # auth request because we never sent it.
        # S08 by itself means "send step:2". On some Mono firmware the
        # first-step lookup by uid answers E21 ("operation with this UID
        # not found") while the terminal sits in S08 — the uid is only
        # recorded once the operation completes. That lookup must not
        # abort the charge: the card is already read and the terminal
        # would stay parked in S08. Outside S08 the lookup decides.
        if idle_status == "S08":
            try:
                first: Optional[AcquirerResult] = await self._fetch_result(
                    request.transaction_uid, stage="first-step",
                )
            except TerminalUnavailable as exc:
                logger.warning(
                    "[%s] first-step result lookup failed in S08 "
                    "(code=%s), sending step:2 anyway",
                    self.descriptor.id, exc.code,
                )
                first = None
        else:
            first = await self._read_result(request.transaction_uid)
        needs_step_two = (
            idle_status == "S08"
            or (first.raw_transaction_result == "FIRST_STEP_COMPLETED")
        )
        if not needs_step_two:
            logger.info(
                "[%s] single-step charge complete: status=%s raw=%s",
                self.descriptor.id, first.status, first.raw_transaction_result,
            )
            return _require_outcome(first, self.descriptor.id)

        logger.info(
            "[%s] first step done (raw=%s), sending step:2 for authorisation",
            self.descriptor.id,
            first.raw_transaction_result if first is not None else None,
        )
        ack2 = await wire.send(
            self._send, {"method": "Purchase", "step": "2", "params": params},
        )
        business2 = _business_error_to_result(ack2)
        if business2 is not None:
            logger.info(
                "[%s] step:2 ack business-rejected: status=%s code=%s",
                self.descriptor.id, business2.status, business2.error_code,
            )
            return business2
        _raise_if_error(ack2, default_code="charge_step2_rejected")

        # Wait for the second step to complete (authorisation + receipt).
        idle2 = await self._wait_idle()
        logger.info(
            "[%s] step:2 idle reached (status=%s), fetching final result",
            self.descriptor.id, idle2,
        )
        result = _require_outcome(
            await self._fetch_result(request.transaction_uid, stage="final"),
            self.descriptor.id,
        )
        logger.info(
            "[%s] charge final: status=%s raw=%s rrn=%s auth=%s",
            self.descriptor.id,
            result.status,
            result.raw_transaction_result,
            result.rrn,
            result.auth_code,
        )
        _status_to_event = {
            "ok": "charge_approved",
            "declined": "charge_declined",
            "cancelled": "charge_cancelled",
        }
        emit_event(
            _status_to_event.get(result.status, "charge_other"),
            terminal_id=self.descriptor.id,
            rrn=result.rrn,
            auth_code=result.auth_code,
            raw=result.raw_transaction_result,
            transaction_uid=request.transaction_uid,
        )
        # Mono SSI doesn't auto-print the cardholder slip when an ECR
        # is driving the transaction — that responsibility shifts to
        # the cash register. Pull GetLastReceipt and stash the text in
        # result.terminal_receipt so the frontend can route it onto
        # the receipt printer. Best-effort: an error here doesn't
        # invalidate a successful charge, just leaves the slip empty.
        if result.status == "ok":
            try:
                receipt_response = await self._send(
                    {"method": "GetLastReceipt"}, timeout=5.0,
                )
                receipt_text = (
                    (receipt_response.get("params") or {}).get("receipt")
                )
                if receipt_text:
                    result.terminal_receipt = receipt_text
                    logger.info(
                        "[%s] terminal slip fetched (%d chars)",
                        self.descriptor.id, len(receipt_text),
                    )
                else:
                    logger.warning(
                        "[%s] GetLastReceipt returned no receipt field",
                        self.descriptor.id,
                    )
            except Exception as exc:  # noqa: BLE001 — slip is best-effort
                logger.warning(
                    "[%s] GetLastReceipt failed: %s (charge still ok)",
                    self.descriptor.id, exc,
                )
        return result

    async def refund(self, request: RefundRequest) -> AcquirerResult:
        """Money back to the card, and the same settling of the operation's
        own fact as the charge above.

        PET-1304 — money leaves the shop here as surely as it arrives there,
        the route claims a key for it the same way, and a failure must say
        whether a byte of the refund frame can have gone out.
        """
        wire = MoneyFrameTrace()
        try:
            return await self._refund(request, wire)
        except TerminalUnavailable as exc:
            wire.seal(exc)
            raise

    async def _refund(
        self, request: RefundRequest, wire: MoneyFrameTrace,
    ) -> AcquirerResult:
        """PET-882 — гроші назад на ту саму картку.

        Той самий танець, що й у ``charge``: надсилаємо, чекаємо, поки
        термінал повернеться в спокій, і забираємо остаточний результат
        через ``GetLastResult``. Одноетапно — другого кроку повернення не
        має, картку тут не читають.

        Операцію (``Void`` / ``PartialVoid`` / ``Refund``) вибирає той, хто
        знає обставини: ``choose_refund_operation`` у сусідньому модулі. Тут
        ми лише складаємо параметри, яких вимагає саме ця операція, і
        вимагаємо їх ЯВНО — ``Void`` без номера чека або ``Refund`` без rrn і
        коду авторизації термінал прийняв би й відмовив уже перед людиною.
        """
        merchant_id = await self._resolve_merchant_id(
            request.merchant_id, operation="refund",
        )

        operation = request.extras.get("operation") or "Refund"
        if operation not in ("Refund", "Void", "PartialVoid"):
            raise TerminalUnavailable(
                f"unknown refund operation {operation!r}",
                code="bad_refund_operation",
            )

        params: dict = {
            "transAmount": str(request.amount_kopecks),
            "transCurrency": request.currency,
            "merchantId": merchant_id,
        }
        if operation == "Refund":
            # Повернення живе за номерами САМОЇ оплати; без них банку нічого
            # шукати. Який саме з двох потрібен, залежить від профілю
            # термінала, тож віддаємо обидва, коли вони є.
            if not request.rrn and not request.auth_code:
                raise TerminalUnavailable(
                    "refund needs the rrn or the auth code of the payment",
                    code="missing_refund_reference",
                )
            if request.rrn:
                params["rrn"] = request.rrn
            if request.auth_code:
                params["authCode"] = request.auth_code
        else:
            # Скасування — за номером чека на самому терміналі.
            if not request.invoice_num:
                raise TerminalUnavailable(
                    "void needs the terminal receipt number",
                    code="missing_invoice_num",
                )
            params["invoiceNum"] = request.invoice_num

        if request.transaction_uid:
            params["transactionUid"] = request.transaction_uid
        if self.registration.default_terminal_id:
            params["terminalId"] = self.registration.default_terminal_id
        for k, v in request.extras.items():
            if k == "operation":
                continue
            params.setdefault(k, v)

        logger.info(
            "[%s] %s starting: amount=%s merchant=%s uid=%s",
            self.descriptor.id,
            operation,
            request.amount_kopecks,
            merchant_id,
            request.transaction_uid,
        )
        from src.services.log_uplink import emit_event
        emit_event(
            "refund_started",
            terminal_id=self.descriptor.id,
            operation=operation,
            amount_kopecks=request.amount_kopecks,
            merchant_id=merchant_id,
            transaction_uid=request.transaction_uid,
        )

        # The frame that moves the money, through the operation's record of
        # whether any of it reached the socket (PET-1304).
        ack = await wire.send(self._send, {"method": operation, "params": params})
        # Відмова оператора чи банку — це ЗАКОННИЙ результат операції, а не
        # збій сервісу: касир мусить побачити «відхилено» й піти проводити
        # руками, а не помилку з'єднання.
        business = _business_error_to_result(ack)
        if business is not None:
            logger.info(
                "[%s] %s business-rejected at ack: status=%s code=%s",
                self.descriptor.id, operation, business.status,
                business.error_code,
            )
            emit_event(
                "refund_declined",
                terminal_id=self.descriptor.id,
                operation=operation,
                code=business.error_code,
                transaction_uid=request.transaction_uid,
            )
            return business
        _raise_if_error(ack, default_code="refund_rejected")

        idle_status = await self._wait_idle()
        # S08 — термінал чекає на ДРУГИЙ крок. У поверненні другого кроку
        # немає, тож такий стан означає, що термінал завис посеред операції.
        # Забрати `GetLastResult` звідси означало б видати проміжний результат
        # (без rrn і коду авторизації) за остаточний, а термінал лишити
        # незакритим — наступна операція на ньому відмовила б (знайшло ревʼю).
        # Тому: відпускаємо термінал і кажемо касиру, що результат невідомий.
        if idle_status == "S08":
            logger.warning(
                "[%s] %s parked in S08 with no second step — interrupting",
                self.descriptor.id, operation,
            )
            with _suppress(Exception):
                await self.cancel()
            emit_event(
                "refund_stuck",
                terminal_id=self.descriptor.id,
                operation=operation,
                transaction_uid=request.transaction_uid,
            )
            raise TerminalUnavailable(
                f"{operation} left the terminal waiting for a second step",
                code="refund_incomplete",
            )
        result = _require_outcome(
            await self._fetch_result(
                request.transaction_uid, stage=f"{operation} final",
            ),
            self.descriptor.id,
        )
        logger.info(
            "[%s] %s final: status=%s raw=%s rrn=%s auth=%s",
            self.descriptor.id,
            operation,
            result.status,
            result.raw_transaction_result,
            result.rrn,
            result.auth_code,
        )
        emit_event(
            {
                "ok": "refund_approved",
                "declined": "refund_declined",
                "cancelled": "refund_cancelled",
            }.get(result.status, "refund_other"),
            terminal_id=self.descriptor.id,
            operation=operation,
            rrn=result.rrn,
            auth_code=result.auth_code,
            raw=result.raw_transaction_result,
            transaction_uid=request.transaction_uid,
        )
        return result

    async def _wait_idle(self) -> Optional[str]:
        """Poll GetStatus until S00 / S08 (idle for next op or waiting
        for the second step of a multi-pass operation). Returns the
        terminal status that broke the loop so callers can branch on
        S08 ("send step:2") vs S00 ("operation complete").

        Honours the protocol's ≥0.25s inter-request pause and the
        doc's 15s per-request timeout; gives up after STATUS_POLL_MAX_S
        and tries an Interrupt so we don't leave the terminal locked."""
        deadline = asyncio.get_running_loop().time() + STATUS_POLL_MAX_S
        while True:
            await asyncio.sleep(INTER_REQUEST_PAUSE_S)
            status_response = await self._send({"method": "GetStatus"}, timeout=5.0)
            status = (
                status_response.get("status")
                or (status_response.get("params") or {}).get("status")
            )
            if status in _IDLE_STATUSES:
                return status
            if asyncio.get_running_loop().time() > deadline:
                # Best-effort cancel and surface as timeout — the
                # caller maps this onto a "cancelled" AcquirerResult.
                with _suppress(TerminalUnavailable):
                    await self._send({"method": "Interrupt"}, timeout=3.0)
                raise TerminalUnavailable(
                    f"terminal stayed busy >{STATUS_POLL_MAX_S}s "
                    f"(last status: {status})",
                    code="timeout",
                )
            await asyncio.sleep(STATUS_POLL_INTERVAL_S - INTER_REQUEST_PAUSE_S)

    async def cancel(self) -> None:
        """Interrupt — only effective in S02/S03/S08 per doc §5.4.2."""
        try:
            await self._send({"method": "Interrupt"}, timeout=3.0)
        except TerminalUnavailable:
            # If the terminal is unreachable or the operation already
            # finished there's nothing actionable here; we log and let
            # the caller decide whether to retry the surrounding flow.
            logger.debug(
                "[%s] cancel/Interrupt failed (likely already idle)",
                self.descriptor.id,
            )

    async def _fetch_result(
        self, transaction_uid: Optional[str], *, stage: str,
    ) -> AcquirerResult:
        """Result of the operation that has just finished on this
        terminal. Asks by uid first; when the terminal answers E21
        (no operation with that uid), falls back to GetLastResult,
        which right after our own operation is that same operation."""
        try:
            return await self._read_result(transaction_uid)
        except TerminalUnavailable as exc:
            if not transaction_uid or exc.code != "e21":
                raise
            logger.warning(
                "[%s] %s GetResultByUid answered E21 for uid …%s, "
                "falling back to GetLastResult",
                self.descriptor.id, stage, transaction_uid[-6:],
            )
            return await self._read_result(None)

    async def get_last_result(
        self, transaction_uid: Optional[str] = None,
    ) -> AcquirerResult:
        """Fetch the final outcome of the most recent operation. Uses
        GetResultByUid when the caller has a transaction_uid (more
        precise — survives a second operation between the failure and
        the recovery call); otherwise GetLastResult. A value that is not
        an outcome is raised as `result_unknown`."""
        return _require_outcome(
            await self._read_result(transaction_uid), self.descriptor.id,
        )

    async def _read_result(self, transaction_uid: Optional[str]) -> AcquirerResult:
        """What the terminal holds for the operation, which may still be the
        first-step placeholder (status `_UNRESOLVED`)."""
        if transaction_uid:
            request: dict = {
                "method": "GetResultByUid",
                "params": {"transactionUid": transaction_uid},
            }
        else:
            request = {"method": "GetLastResult"}
        response = await self._send(request, timeout=5.0)
        # Same business-error short-circuit as charge(): E10-E12/E16/E17
        # are legitimate transaction outcomes and should surface as
        # AcquirerResult, not raise.
        business = _business_error_to_result(response)
        if business is not None:
            logger.info(
                "[get_last_result] business outcome via error envelope: "
                "status=%s code=%s",
                business.status, business.error_code,
            )
            return business
        _raise_if_error(response, default_code="result_fetch_failed")
        return _result_from_params(response.get("params") or {})


# SSI error codes from the "Operation" category (doc §4.3.3) that
# represent legitimate transaction outcomes, not service failures.
# Mapped to the unified AcquirerResult.status values consumed by the
# frontend (CreditCardPaymentStatus enum: Approved / Declined /
# Canceled / Error). Anything not in this table (E00-E09 = bad
# request, E13-E15/E18-E22 = state errors) keeps the existing
# TerminalUnavailable → HTTP 503 behaviour.
_BUSINESS_ERROR_CODES = {
    "e10": "declined",   # Connection error (issuer/bank link down)
    "e11": "declined",   # Verification error (PIN/signature)
    "e12": "cancelled",  # Transaction canceled (operator/cardholder)
    "e16": "declined",   # Card read error
    "e17": "declined",   # EMV error
}


def _require_outcome(result: AcquirerResult, terminal_id: str) -> AcquirerResult:
    """`result` when it is an outcome; otherwise `result_unknown`, which keeps
    the operation's key so the till does not charge again."""
    if result.status != _UNRESOLVED:
        return result
    logger.warning(
        "[%s] terminal result %r is not an outcome, the operation is left "
        "unknown — check the terminal",
        terminal_id, result.raw_transaction_result,
    )
    raise TerminalUnavailable(
        f"terminal answered {result.raw_transaction_result or 'an empty result'}: "
        "the outcome is unknown — check the terminal",
        code="result_unknown",
    )


def _business_error_to_result(response: dict) -> Optional[AcquirerResult]:
    """If `response` is an SSI error envelope (`error: true`) with an
    operation-category errorCode, synthesise an AcquirerResult so the
    route layer emits HTTP 200 + a structured outcome instead of 503.
    Returns None for non-errors and for request/state-category codes
    where TerminalUnavailable is still the right surface."""
    if not isinstance(response, dict) or not response.get("error"):
        return None
    code = (response.get("errorCode") or "").lower()
    status = _BUSINESS_ERROR_CODES.get(code)
    if not status:
        return None
    params = response.get("params") if isinstance(response.get("params"), dict) else {}
    return AcquirerResult(
        status=status,
        error_code=response.get("errorCode"),
        error_message=response.get("errorDescription") or None,
        error_details=params.get("details") or None,
    )


def _raise_if_error(response: dict, *, default_code: str = "error") -> None:
    """Standard SSI error envelope handling — convert any `error: true`
    response into TerminalUnavailable with the SSI code as `.code`."""
    if not isinstance(response, dict):
        raise TerminalUnavailable(
            f"unexpected response shape: {type(response).__name__}",
            code="protocol_error",
        )
    if response.get("error"):
        code = (response.get("errorCode") or default_code).lower()
        message = (
            response.get("errorDescription")
            or response.get("errorCode")
            or "terminal returned error"
        )
        raise TerminalUnavailable(message, code=code)


def _parse_terminal_datetime(params: dict) -> Optional[datetime]:
    """Parse transactionDate (DDMMYYYY or YYYYMMDD) + transactionTime (HHMMSS)
    from SSI GetLastResult params. Returns None if either field is absent or
    unparseable — callers treat None as "terminal didn't report a time"."""
    date_str = params.get("transactionDate") or ""
    time_str = params.get("transactionTime") or ""
    if not date_str or not time_str:
        return None
    combined = f"{date_str}{time_str}"
    for fmt in ("%d%m%Y%H%M%S", "%Y%m%d%H%M%S"):
        try:
            return datetime.strptime(combined, fmt)
        except ValueError:
            continue
    return None


def _result_from_params(params: dict) -> AcquirerResult:
    """Map SSI GetLastResult / GetResultByUid params onto the unified
    AcquirerResult shape. Unknown enum values pass through verbatim in
    `raw_transaction_result` so we don't lose information."""
    raw = (params.get("transactionResult") or "").upper().replace("-", "_")
    if raw in _OK_RESULTS:
        status = "ok"
    elif raw in _CANCELLED_RESULTS:
        status = "cancelled"
    elif raw in DECLINED_RESULTS:
        status = "declined"
    else:
        status = _UNRESOLVED
    return AcquirerResult(
        status=status,
        transaction_uid=params.get("transactionUid"),
        rrn=params.get("rrn"),
        auth_code=params.get("authCode"),
        cardmask=params.get("pan"),
        paysys=params.get("binName"),
        bank_name=params.get("bankName"),
        terminal_id=params.get("terminalId"),
        pos_entry_mode=params.get("posEntryMode"),
        invoice_num=params.get("invoiceNum"),
        response_code=params.get("responseCode"),
        raw_transaction_result=raw or None,
        error_code=params.get("errorCode") or None,
        error_message=params.get("errorDescription") or None,
        error_details=params.get("errorDetails") or None,
        payment_date=_parse_terminal_datetime(params),
        vendor_data=params,
    )


class _suppress:  # tiny stand-in for contextlib.suppress in async land
    def __init__(self, *exc_types):
        self._exc_types = exc_types

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type, self._exc_types)


def _kind_from_package(package_name: str) -> Optional[TerminalKind]:
    """Heuristic label for a terminal discovered over the SSI probe.

    Anything that answered the SSI frame *speaks SSI* regardless of brand,
    so only `mono_pos` (SSI is its native protocol) and `generic_ssi` are
    valid here — returning e.g. `raif_pos` would mis-route to the Printec
    PosAPI adapter. A Raiffeisen/PUMB unit that happens to run SSI firmware
    is correctly registered as `generic_ssi`. Non-mono packages that we
    still want to name land as generic_ssi.
    """
    if "monobank" in package_name:
        return TerminalKind.mono_pos
    # Recognised-but-SSI-speaking brands (raif / pumb / pivdenny / privat
    # over SSI middleware) → generic_ssi so the SSI adapter drives them.
    if any(b in package_name for b in ("raif", "pumb", "pivdenny", "privat")):
        return TerminalKind.generic_ssi
    return None


__all__ = [
    "SSITerminalAdapter",
    "FrameError",
    "calc_lrc",
    "encode_frame",
    "decode_frame",
    "send_tcp",
    "STX_PREFIX",
    "DEFAULT_TCP_PORT",
    "REQUEST_TIMEOUT_S",
    "INTER_REQUEST_PAUSE_S",
]
