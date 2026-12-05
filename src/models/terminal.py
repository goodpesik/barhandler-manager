"""POS terminal models — discovery, registration, charge request/result.

The data shapes mirror the SSI ECR JSON protocol vocabulary (because
that's the only adapter we ship today), but the public types are bank-
agnostic — `TerminalKind` carries the brand so the future PrivatBank /
Raiffeisen adapters slot into the same registry without breaking
clients. SSI-specific payload fields like `bankProfileId` /
`splitData` are kept under a free-form `vendor_data` dict in the
result so the route layer doesn't have to chase every new doc revision.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class TerminalKind(str, Enum):
    """Bank brand / protocol family of a physical terminal.

    `kind` picks the wire adapter via `_ADAPTER_FOR_KIND` in the registry.
    Bank brands map to their *dominant* ECR protocol; when a merchant's
    terminal actually speaks a different one (e.g. an SSI-firmware
    Raiffeisen unit instead of the usual Printec), register it under the
    matching `generic_*` kind.

    Protocol families:
      - SSI ECR JSON (TCP 3000)       → mono_pos, generic_ssi
      - PrivatBank ECR JSON (TCP 2000)→ privat_pos
      - Printec PosAPI, direct LAN (TCP 5001) → printec_pos, pumb_pos,
        raif_pos, generic_posapi
      - BPOS1 / BPOS Light (bridge 8888) → pivdenny_pos, sense_pos, generic_bpos
      - Oschad ECR (bridge 7777)      → oschad_pos
    """

    # SSI ECR JSON
    mono_pos = "mono_pos"
    generic_ssi = "generic_ssi"      # any other SSI-protocol terminal
    # PrivatBank ECR JSON
    privat_pos = "privat_pos"
    # Printec PosAPI spoken directly to the terminal over the LAN
    printec_pos = "printec_pos"      # any bank's Printec terminal
    pumb_pos = "pumb_pos"
    raif_pos = "raif_pos"
    generic_posapi = "generic_posapi"
    # BPOS (Pivdenny BPOS1 / Sense BPOS Light)
    pivdenny_pos = "pivdenny_pos"
    sense_pos = "sense_pos"          # Sense Bank (formerly Alfa-Bank Ukraine)
    generic_bpos = "generic_bpos"
    # Oschadbank ECR
    oschad_pos = "oschad_pos"


class TerminalTransport(str, Enum):
    network = "network"  # TCP 3000 framed or HTTP 3001 plain
    usb = "usb"  # USB-C with vendor driver — out of scope for now
    # Serial / virtual COM port. On Windows a USB-connected terminal
    # (Ingenico / PAX / Verifone) enumerates as a virtual COM port; the SAME
    # ECR JSON protocol is spoken over it, just serial instead of TCP. This is
    # how Checkbox PayLink & co. drive PrivatBank terminals over USB.
    serial = "serial"


class TerminalNetworkAddress(BaseModel):
    host: str
    port: int = 3000  # TCP framed default; HTTP variant uses 3001
    use_http: bool = False


class TerminalSerialAddress(BaseModel):
    """A virtual COM port (USB-connected terminal on Windows: COM3, etc.)."""

    port: str                 # "COM4" on Windows, "/dev/ttyACM0" on Linux
    baudrate: int = 115200    # 115200 or 9600 for PrivatBank terminals
    # 8N1 — standard; kept explicit so the adapter/emulator agree.  # SPEC:
    bytesize: int = 8
    parity: str = "N"
    stopbits: int = 1


class TerminalDescriptor(BaseModel):
    """What `/terminal/discover` returns. `id` is the stable identifier
    the frontend persists; same physical terminal → same id across
    reboots even if its DHCP lease shifts (we'd then re-discover and
    update the network address)."""

    model_config = ConfigDict(use_enum_values=True)

    id: str
    transport: TerminalTransport
    label: str  # human-readable, e.g. "Mono POS @ 192.168.0.42"
    kind: Optional[TerminalKind] = None  # may be unknown until first probe
    model: Optional[str] = None  # from GetTerminalInfo: "Verifone X990" etc.
    serial: Optional[str] = None  # terminalSerialNumber / pos_sn (NOT the port)
    network: Optional[TerminalNetworkAddress] = None
    com: Optional[TerminalSerialAddress] = None  # virtual COM port (USB)


class MerchantBinding(BaseModel):
    """Operator-named binding to one SSI merchantId/terminalId pair.

    A single physical POS terminal can host several merchants (a
    restaurant ФОП + a takeaway-window ФОП on the same device — both
    legal in Ukraine). The terminal returns them via
    `GetMerchantListDetailed` with bank-side names that are usually
    legal-entity boilerplate; the operator overrides those with a
    short nickname ("Бар", "Тераса") that's actually pickable at the
    cash drawer.
    """

    merchant_id: str
    terminal_id: Optional[str] = None  # SSI multi-merchant-multi-terminal case
    nickname: Optional[str] = None     # operator override; falls back to
    merchant_name: Optional[str] = None  # the bank-side name (from SSI)


#: How many addresses a terminal has left are remembered with it.
PREVIOUS_HOSTS_KEPT = 8


class RegistrationChange(BaseModel):
    """One setting a re-registration changed. `field` is
    "address", "protocol" or "default_merchant_id"; `from` / `to` are the
    values before and after (null when there was none)."""

    model_config = ConfigDict(
        validate_by_name=True, validate_by_alias=True, serialize_by_alias=True,
    )

    field: str
    from_: Optional[str] = Field(default=None, alias="from")
    to: Optional[str] = None


class RegisteredAgain(BaseModel):
    """A terminal registered again with a changed address, protocol or
    default merchant, kept until someone acknowledges it. `at` is
    ISO-8601 UTC (the latest re-registration)."""

    at: str
    changes: list[RegistrationChange]


class TerminalRegistration(BaseModel):
    """Operator-saved binding: descriptor + per-merchant defaults."""

    descriptor: TerminalDescriptor
    kind: TerminalKind = TerminalKind.generic_ssi
    nickname: Optional[str] = None  # "Каса 1" / "Бар"
    default_merchant_id: Optional[str] = None  # picked from GetMerchantListDetailed
    default_terminal_id: Optional[str] = None  # multi-merchant-multi-terminal case
    known_ids: list[str] = Field(default_factory=list)
    # ^ Ids this same registration has been reachable by before, kept so
    # the POS is answered after the id has changed under it (PET-1304).
    # The derived old id only survives while the address it was hashed
    # from is still the stored one, and a DHCP move — the very thing
    # this ticket is about — rewrites that address. So every id we move
    # a registration away from is written down here instead of being
    # recomputed later. An older manager ignores the field (the model
    # does not forbid extra keys) but drops it when it rewrites the
    # file; nothing can be done about that from here.
    previous_hosts: list[str] = Field(default_factory=list)
    # ^ Addresses this terminal was found to have left, newest last
    # (PET-1759). A registration added by hand at one of them, without a
    # serial number, is the same device registered twice, and the device
    # list says so. Bounded by `PREVIOUS_HOSTS_KEPT`.
    registered_again: Optional[RegisteredAgain] = None
    # ^ Set when the terminal is registered again where card payments go
    # differently. That includes the till's own Add after discovery found
    # the terminal at a new address: the manager cannot tell it from an
    # operator's re-registration, so it is shown either way. A later
    # change is added to it (earliest "from", latest "to" per field);
    # POST /terminal/{id}/registered-again/ack clears it.
    merchants: list[MerchantBinding] = Field(default_factory=list)
    # ^ Snapshot of what's on the terminal at registration time, with
    # operator-set nicknames preserved across reboots. The route layer
    # refreshes this on every /merchants call so the bank-side names
    # stay current, but nicknames are sticky.


class TerminalRegistrationRequest(BaseModel):
    """Body for POST /terminal/register.

    `kind` is optional and means "the caller names the protocol family".
    Omitted, the registry takes the kind from the descriptor the probe
    identified, so a caller that only knows the id (the POS "Add"
    button sends `id` + `nickname` and nothing else) cannot pin a
    Printec terminal to an SSI adapter. A caller that does name a kind
    overrides the probe — an SSI-firmware unit of a bank whose terminals
    are normally Printec is registered that way on purpose.
    """

    id: str = Field(min_length=1)
    kind: Optional[TerminalKind] = None
    nickname: Optional[str] = None
    default_merchant_id: Optional[str] = None
    default_terminal_id: Optional[str] = None
    merchants: Optional[list[MerchantBinding]] = None


class MerchantNicknameUpdate(BaseModel):
    """Body for PUT /terminal/{id}/merchants. Operator submits the full
    list — server merges nicknames in by merchant_id+terminal_id."""

    merchants: list[MerchantBinding]


class ChargeRequest(BaseModel):
    """What the frontend sends to `/terminal/{id}/charge`. Bank-agnostic
    shape — `splitData` and other SSI-only knobs go in `extras` so we
    don't have to teach the model every doc revision."""

    amount_kopecks: int = Field(gt=0)
    currency: str = "980"  # ISO 4217, UAH default
    merchant_id: Optional[str] = None  # falls back to registration.default_merchant_id
    transaction_uid: Optional[str] = None  # our external ID; terminal echoes back
    discounted_amount_kopecks: Optional[int] = None  # external-system discount calc
    extras: dict = Field(default_factory=dict)  # splitData etc — passed through


class RefundRequest(BaseModel):
    """PET-882 — гроші назад на ту саму картку, через термінал.

    Протокол уміє це двома різними операціями, і вони не взаємозамінні:

    * ``Void`` / ``PartialVoid`` скасовує операцію ДНЯ за номером чека на
      терміналі (``invoice_num``) і працює лише доти, доки не зроблено
      звірку підсумків. Після звірки операції вже немає що скасовувати.
    * ``Refund`` — окрема операція повернення за ``rrn`` та/або
      ``auth_code``; днем не обмежена, але потребує саме цих номерів і
      того ж мерчанта.

    Тому спосіб вибирає той, хто знає обставини (див.
    ``choose_refund_operation``), а не адаптер.
    """

    amount_kopecks: int = Field(gt=0)
    currency: str = "980"
    merchant_id: Optional[str] = None
    # Наш ключ ідемпотентності: народжується разом із наміром повернути,
    # а не в момент кліку, тож повтор не зробить другого повернення.
    transaction_uid: Optional[str] = None
    # Від початкової оплати. Що з цього потрібно — вирішує операція.
    rrn: Optional[str] = None
    auth_code: Optional[str] = None
    invoice_num: Optional[str] = None
    extras: dict = Field(default_factory=dict)


class AcquirerResult(BaseModel):
    """Unified outcome the FiscalReceipt `acquirer` block consumes."""

    status: str  # "ok" | "declined" | "cancelled"
    transaction_uid: Optional[str] = None
    rrn: Optional[str] = None
    auth_code: Optional[str] = None
    cardmask: Optional[str] = None
    paysys: Optional[str] = None  # "Visa" / "MasterCard"
    bank_name: Optional[str] = None
    terminal_id: Optional[str] = None
    pos_entry_mode: Optional[str] = None  # "CONTACTLESS" / "CONTACT_EMV" / ...
    invoice_num: Optional[str] = None
    response_code: Optional[str] = None
    raw_transaction_result: Optional[str] = None  # SSI enum value verbatim
    error_code: Optional[str] = None  # E00-E22 if non-ok
    error_message: Optional[str] = None
    error_details: Optional[str] = None
    # PrivatBank embedded-fiscal fields. Populated from Purchase response's
    # `adv` field (host advert 63.29) when the merchant has activated "Каса"
    # bank-side; absent for SSI / for PrivatBank merchants without "Каса".
    # `fiscal_receipt_id` → Національний е-чек ID (ДПС). Surface this in
    # Reports so the operator can cross-reference in Приват24.
    payment_date: Optional[datetime] = None  # transactionDate+transactionTime from terminal
    fiscal_receipt_id: Optional[str] = None  # adv.natr — ДПС fiscal
    bank_receipt_id: Optional[int] = None    # adv.rid — bank е-чек
    fiscal_receipt_text: Optional[str] = None  # GetReceiptInfo.receipt — printable text
    # Bank-side acquirer slip ("чек термінала"): the strip of text the
    # cardholder normally gets — RRN, masked PAN, auth code, amount,
    # bank/merchant name. In stand-alone use the terminal prints this
    # itself; in SSI-driven mode the terminal hands it back via
    # GetLastReceipt (doc §5.5.2) and the ECR is responsible for
    # printing it on its receipt roll. Plain text on Linux terminals,
    # XML (with optional hex-encoded logos) on Android.
    terminal_receipt: Optional[str] = None
    vendor_data: dict = Field(default_factory=dict)  # full GetLastResult.params


def make_terminal_id(transport: TerminalTransport, *parts: str) -> str:
    """Stable 12-char hex id from transport + the parts given.

    This is the raw hash. Callers should not decide the parts
    themselves for network terminals — use `make_network_terminal_id`,
    which knows which parts are allowed to change over the life of a
    device.
    """
    payload = ":".join([transport.value, *parts]).encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:12]


def make_network_terminal_id(
    host: str, port: int | str, serial: Optional[str],
) -> str:
    """Id for a terminal reached over the network.

    Two cases, and the difference matters:

    * Serial known (the probe got as far as identify / GetTerminalInfo)
      — the serial identifies the device, so only serial + port are
      hashed. The host address is deliberately left out: a DHCP lease
      shift must NOT mint a new id, otherwise the registration the POS
      holds is orphaned and the operator has to add the terminal again.
    * Serial unknown — the address is all we have, so host + port are
      hashed and the id does change when the terminal moves. Nothing
      better exists at that point; the next probe that reads the serial
      produces the stable id.

    The two spaces cannot collide: the serial slot is filled exactly
    when the host slot is empty.
    """
    if serial:
        return make_terminal_id(
            TerminalTransport.network, "", str(port), serial,
        )
    return make_terminal_id(
        TerminalTransport.network, host, str(port), "",
    )


def legacy_network_terminal_id(
    host: str, port: int | str, serial: Optional[str],
) -> str:
    """The id a network terminal had before serials stopped carrying the
    host address (PET-1304).

    Kept so a terminal already registered on an older manager is
    recognised on load and re-keyed in place instead of looking like a
    device nobody ever added.
    """
    return make_terminal_id(
        TerminalTransport.network, host, str(port), serial or "",
    )
