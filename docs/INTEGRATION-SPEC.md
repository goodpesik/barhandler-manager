# BarHandler ↔ Barhandler Manager integration spec

How the BarHandler web app drives `barhandler-manager` for receipt /
kitchen printing. **Status:** API is implemented in the manager;
BarHandler-side wiring lands when we start the web integration phase.

## Architecture in one paragraph

The manager runs locally (`http://localhost:9999`). The frontend asks it
to discover physical printers on demand, then registers each one with a
role (`receipt` / `kitchen` / `label`). Each registration gets a stable
ID; the frontend persists the IDs in app settings and reuses them in
every print call. Connections to the printers are lazy — opened on the
first print to that ID and kept warm afterwards.

```
              ┌─────────────────────┐
   user ─────►│ Settings → Printers │
              │  • [Discover]       │  POST /devices/discover
              │  • picks STMicro    │
              │  • role: receipt    │
              │  • nickname: Бар-чек│  POST /devices/register {id, kind, ...}
              └────────┬────────────┘
                       │ saves id in app settings
                       ▼
              ┌─────────────────────┐
              │  Transaction paid   │  POST /print/fiscal?printer_id=...
              │  → POST /print/...  │
              └─────────────────────┘
```

## Endpoints

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /health` | no | server + per-printer status pills |
| `POST /devices/discover` | yes | scan USB (+ LAN+BT in Phase 2); returns descriptors with stable `id` |
| `GET /devices` | yes | list currently registered printers |
| `POST /devices/register` | yes | persist `{id, kind, nickname, paper_width, render_mode, code_page, drawer_pin}` |
| `PATCH /devices/{id}` | yes | change settings of a registered printer; only the fields sent change (see «Settings change body») |
| `DELETE /devices/{id}` | yes | unregister |
| `POST /devices/{id}/probe-codepage` | yes | native-mode aid — prints labelled cyrillic samples in 6 code pages so the operator picks the readable one |
| `POST /devices/{id}/test-print` | yes | print a friendly demo receipt in the printer's current settings — powers the Settings UI's "залишити цей режим" check |
| `POST /print/receipt[?printer_id=]` | yes | internal/non-fiscal JSON receipt |
| `POST /print/fiscal[?printer_id=]`  | yes | unified fiscal (Checkbox + Vchasno) — Vchasno-PDF look |
| `POST /print/text[?printer_id=]`    | yes | raw text (Checkbox `/api/v1/receipts/{id}/text`) |
| `POST /print/kitchen[?printer_id=]` | yes | kitchen ticket (large item names, no totals) |
| `POST /print/label[?printer_id=]`   | yes | label image (base64 PNG); Windows spooler queue checked before sending, as for `test-print` |
| `POST /drawer/open[?printer_id=]` | yes | pulse cash drawer |
| `POST /terminal/charge` | yes | card payment on the registered terminal (see «Printec PosAPI terminals» for that protocol); result `ok` / `declined` / `cancelled`. A terminal answer that is none of these (operation still in progress, no result, a value the manager does not know) is HTTP 503 `result_unknown`, never `declined`: check the terminal before charging again. The same holds for refunds and `GET /terminal/{id}/last-result` on every protocol. A failed charge or refund (503) also carries `detail.request_sent`: `false` only when nothing could have reached the card; `true` means the operation may have reached the terminal — check it before charging again |
| `POST /terminal/{id}/close-day` | yes | close the terminal's financial day (Printec PosAPI only; other protocols answer 409 `close_day_unsupported`) |
| `GET /terminal` | yes | registered terminals; each carries `duplicate_of`: the id of the terminal registered with a serial number that this serial-less registration duplicates, else `null` — offer to remove the duplicate. Each also carries `registered_again`: `null`, or `{at, changes: [{field, from, to}]}` when the terminal was registered again (`/terminal/register`, `/terminal/register-manual`, `/terminal/register-serial`) with a changed address, protocol or default merchant. `at` is ISO-8601 UTC; `field` is `address` (`host:port` or the COM port), `protocol` (the `kind`) or `default_merchant_id`; `from` / `to` are the values before and after, `null` when there was none. A later re-registration that changes one of these before the acknowledgement is added to it: per field, `from` stays the value before the first change and `to` becomes the value after the latest one, a field back at its first value stays listed with `from` equal to `to` (the setting was changed in between), and `at` is the latest re-registration; one that changes none keeps it. It stays until acknowledged, for every browser of this manager; only `POST /terminal/{id}/registered-again/ack` clears it |
| `POST /terminal/{id}/registered-again/ack` | yes | acknowledge and clear `registered_again`: `{terminal_id, cleared}`; `cleared` is `false` when nothing was kept (repeating the call changes nothing); 404 `unknown_terminal` |
| `POST /terminal/{id}/ping` | yes | `{ok, terminal_id}`. A network terminal with a serial number that does not answer at its stored address is looked up by that serial number in the local subnets and checked at the address found; the answer then also carries `address_updated: {from, to}` (`host:port`). `/terminal/charge` and `/terminal/refund` do the same when the request provably never reached the terminal, and send it once more to the new address; inside a payment the failed attempt plus the lookup end within 20 s from the start, and with under 4 s left no lookup runs in the payment (the 503 message says to refresh the address; the lookup runs after the answer). A move is accepted only into a private address (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16; never 100.64.0.0/10) in the stored /24 or a local interface /24 (loopback only from loopback), with the same model and kind when reported |
| `POST /terminal/{id}/refresh-address` | yes | «Оновити адресу»: the same lookup on demand, without removing the terminal. `{terminal_id, outcome, previous_address, address, terminal}`; `outcome` is `moved`, `unchanged`, `not_found`, `no_serial` (added by address, nothing to look up by), `not_network`, `busy` (the terminal runs a card operation; try after it) or `failed`; 404 `unknown_terminal` |
| `GET /system/keep-awake` | yes | macOS sleep setting: `{supported, enabled, active}` |
| `POST /system/keep-awake` | yes | `{enabled}` — on macOS keep the Mac on mains power from system sleep; saved as `mac_keep_awake` in config.yaml, default off; 409 `keep_awake_unsupported` elsewhere |
| `GET /system/uplink` | yes | remote diagnostics state; includes `install_id` and `has_uplink_token` (see «Remote diagnostics token») |
| `POST /system/uplink` | yes | switch remote diagnostics on/off: `{enabled, uplink_token?}` |
| `POST /system/uplink/token` | yes | replace only the saved uplink token: `{uplink_token}` |

### Remote diagnostics token

Remote diagnostics connect only with an uplink token issued by the product
server for this install and tenant. The admin:

1. reads `install_id` and `tenant_id` from `GET /system/uplink`;
2. asks its own server for the token of that `install_id` and `tenant_id`;
3. sends it to the manager: `POST /system/uplink` with `{"enabled": true, "uplink_token": "<token>"}`,
   or `POST /system/uplink/token` with `{"uplink_token": "<token>"}` to replace only the token.

The token is a string of letters, digits, `-` and `_` (at most 128
characters); anything else is refused with HTTP 422. An empty string clears it.
It is kept in `config.yaml` and never returned by the API (`has_uplink_token`
says whether one is saved). `POST /system/uplink` without `uplink_token`
keeps the saved token while the tenant is unchanged and clears it when the
tenant changed. A running connection sends the new token at once.

The token is valid for 30 days. The manager renews it with the logs server
while it is connected and saves the new one in `config.yaml`. A token that ran
out less than 90 days ago (the machine was off) is exchanged for a new one by
the logs server when the manager reconnects, and the manager sends its
handshake again with it; a token that ran out earlier is issued again by the
steps above. On its first run the manager creates a random install secret next to
`install_id.txt`; the logs server binds the install to it, so the install
cannot be taken over by another account that knows its `install_id`. The
secret is never returned by the API.
Builds without an install secret, and tokens without an expiry, are
accepted by the logs server until the release of Device Handler 3.0.0; from
that release on they are refused.

Windows spooler queue check (`POST /devices/{id}/test-print`, `POST /print/label`):
the queue state is read before the job is sent. A queue that cannot print is
refused with HTTP 503 and `detail = {code, message}`; nothing is sent to the
queue. `message` names the queue and the spooler flags.

| Queue state (spooler flags) | `detail.code` |
|---|---|
| `offline`, `not_available`, `work_offline` («Use Printer Offline») | `queue_offline` |
| `paused` | `queue_paused` |
| `paper_out` | `out_of_paper` |
| `door_open` | `cover_open` |
| `error`, `paper_jam`, `paper_problem`, `user_intervention`, `pending_deletion`, `server_unknown` | `queue_error` |

When the queue state cannot be read (spooler call fails, or no answer within
3 s), the job is sent and a warning is logged. `/print/receipt`, `/print/fiscal`, `/print/text`,
`/print/lines`, `/print/kitchen` and `/drawer/open` do not read the queue state.

`printer_id` is **optional**. When omitted, the manager picks the first
registration matching the role implied by the endpoint
(`/print/kitchen` → first `kind=kitchen`, others → first `kind=receipt`).

## Fiscal signing pairing

The register routes under `/offline/fiscal…` that sign with the shop's key or
remove data need a pairing of the calling browser, approved by a person on the
manager's own page (`http://localhost:9999`). The rest of the register routes
(list, add/save/PATCH a register, `cashier-key/prepare`, GET/PUT
registration) need only `X-Api-Key` and an allowed page, as before.

Routes that need a pairing (`?product=` as for every register route):

| Method | Path below `/offline/fiscal` |
|---|---|
| `POST` | `/lookup` |
| `DELETE` | `/registers/{id}` |
| `POST` | `/registers/{id}/cashier-key/check` |
| `POST` | `/registers/{id}/grant` |
| `POST` | `/registers/{id}/device` |
| `POST` | `/registers/{id}/return-online` |
| `POST` | `/registers/{id}/discard-test-session` |
| `POST` | `/registers/{id}/shift` |
| `POST` | `/registers/{id}/shift/close` |
| `POST` | `/registers/{id}/registration/payer` |
| `POST` | `/registers/{id}/registration/submit` |
| `POST` | `/registers/{id}/registration/receipt` |
| `POST` | `/registers/{id}/registration/refresh` |
| `DELETE` | `/registers/{id}/registration/submissions/{uid}` |

Pairing, from the app:

1. Make a secret of 32 random bytes in the browser (`crypto.getRandomValues`),
   encoded as base64url without padding (43 characters). Keep it in
   `localStorage` under `fiscalPairing:<product>` together with the pairing id.
2. `POST /offline/pairing?product=<product>` with `X-Api-Key` and body
   `{"label": "<up to 60 characters, e.g. the till or browser name>",
   "verifier": "<SHA-256 of the secret's ASCII bytes, lowercase hex>"}`.
   Answer `200 {"id", "code", "expiresIn"}`: `code` is 6 digits, the request
   waits `expiresIn` seconds (300). Only the products' admin pages may ask
   (403 `fiscal_pairing_origin_not_allowed` from any other page); at most 3
   requests wait at once (429 `fiscal_pairing_too_many`), one per page: a new
   request from the same page replaces its older one, which then reads
   `expired`.
3. Show the code and ask the person to open `http://localhost:9999` and
   approve it there. Poll `GET /offline/pairing/{id}?product=<product>` from
   the same page: `{"status": "pending" | "approved" | "refused" | "expired"}`;
   404 `fiscal_pairing_request_gone` when the request is no longer known.
4. On `approved`, send `X-Fiscal-Pairing: <id>.<secret>` on every route of the
   table above. A pairing does not expire.

Refusals of a route in the table (HTTP 403, `detail = {code, message}`, the
message is Ukrainian text for the person):

- `fiscal_pairing_required` — no header, or the call came from another page
  than the one that paired: start the pairing.
- `fiscal_pairing_unknown` — the pairing is not known here (revoked on the
  manager page, removed when offline mode was switched off for the product,
  or the manager was reinstalled): forget the stored pairing and pair again.

Nothing is forwarded to the offline service on a refusal. A manager released
before pairing answers `POST /offline/pairing` with 404 and no `detail.code`:
call the routes without the header, as before. Until release 3.0.0 the
manager logs a missing or wrong pairing and forwards the call; from 3.0.0 it
refuses it (`server.enforce_strict_checks` in config.yaml overrides this per
install).

## Discovery response (sample)

```json
{
  "printers": [
    {
      "id": "f81ba96ad564",
      "transport": "usb",
      "label": "STMicroelectronics USB POS Printer",
      "manufacturer": "STMicroelectronics",
      "product": "USB POS Printer",
      "usb": {
        "vendor_id": 1110,
        "product_id": 2056,
        "in_ep": 129,
        "out_ep": 3,
        "serial": null
      }
    }
  ]
}
```

ID is a 12-character SHA-1 prefix of `transport:vendor:product:serial`
(or `transport:host:port` for network, `transport:mac` for Bluetooth) so
the same physical printer always lands on the same id.

## Registration body

```json
{
  "id": "f81ba96ad564",
  "kind": "receipt",
  "nickname": "Бар-чек",
  "paper_width": 58,
  "code_page": null,
  "drawer_pin": 0
}
```

- `kind`: `receipt` | `kitchen` | `label`
- `paper_width`: the paper width in whole millimetres, 20–200 for a
  receipt, kitchen or label printer in every language; it is stored
  exactly as sent. A width of 80 mm or more prints 48 characters per
  line, a narrower one 32. A width out of range is refused with 422. For
  a `label` printer it is required together with `label_height`
  (10–200 mm); a request without either, or out of range, is refused
  with 422. A `/print/label` job that carries the label template's size
  (`width_mm` and `height_mm`, rounded to whole millimetres) prints at
  that size. A job without it, and the label test print, use
  `paper_width` × `label_height`. A label printer registered earlier
  keeps its stored `paper_width` × `label_height` (58 × 25 or 80 × 25 mm
  unless set otherwise) and needs no new registration: jobs with a
  template size print at the template size.
  The label image is converted to the printer's dots at the whole label
  width: TSPL at 8 dots/mm (58 mm = 464 dots), ZPL / EPL2 at the head's
  resolution from `~HI` (8, 12 or 24 dots/mm; 8 when unknown), no wider
  than the head; an ESC/POS printer in the label role prints its roll's
  printable width (58 mm = 384 dots). With a template size the bitmap is
  exactly the template's width × height in dots, whatever the image's
  proportions. Without a template size, a TSPL, ZPL or EPL2 bitmap is
  exactly `paper_width` × `label_height` in dots: the image is scaled to
  the paper width keeping its proportions and placed at the top of the
  label, the rest of the label white. An image that would then be taller
  than the label is scaled to the label height keeping its proportions
  and centred across the width; no part of the image is cut. A head
  narrower than the label scales both sides alike. On a Zebra printer
  whose head is narrower than `paper_width`, a job without a template
  size is scaled to the head width keeping the label's proportions, as
  a job with a template size is (58 × 25 mm paper on a 56 mm head prints
  56 × 24.1 mm). On an ESC/POS printer
  in the label role a job without a template size keeps the image's
  proportions. A stored `label_height` outside 10–200 mm is replaced
  with 40 mm. The image is binarized with a hard threshold and scaled
  with nearest neighbour; barcode bars stay even only when the image is
  rendered at a whole multiple of the printer's dots per mm.
- `render_mode`:
  - `"bitmap"` (default) — every glyph is rasterised through Noto Sans
    Mono and emitted as a `GS v 0` image. Guaranteed correct output on
    any ESC/POS printer for any Unicode input (cyrillic, ї/є/і/ґ,
    emoji). ~20–50 KB per receipt on the wire.
  - `"native"` — printer's built-in font with `code_page` selecting the
    table. Faster + thinner stroke, but the firmware must actually have
    the configured page. Run `/devices/{id}/probe-codepage` first to
    pick the right one.
- `code_page` (only used in `native` mode):
  - `null` — let python-escpos magic-encode pick per character.
  - `"ua_cp866"` — custom encoder that extends CP866 with Ї/Є/І/Ґ at
    0xF0–0xF7 (works on most Ukrainian POS printers).
  - `"cp866"` / `"cp1251"` / `"cp1125"` / ... — hand to magic_encode.
- `drawer_pin`: `0` / `1` per the wiring; `null` disables the drawer
  endpoint for that printer.
- `label_gap`: gap between labels in mm (default 2.25).

## Settings change body

`PATCH /devices/{id}` changes a registered printer in place. Only the
fields present in the body change; every other stored value (drawer
contact, code page, render mode, label gap, Zebra head) stays as it is.

```json
{ "kind": "label", "paper_width": 58, "label_height": 40, "protocol": "zpl" }
```

| Field | Values | `null` |
|---|---|---|
| `kind` | `receipt` \| `kitchen` \| `label` | refused |
| `nickname` | text, up to 100 characters | clears the name |
| `paper_width` | 20–200 mm on every role and language | refused |
| `label_height` | 10–200 mm on every role | refused |
| `label_gap` | 0–20 mm | refused |
| `protocol` | `escpos` \| `tspl` \| `zpl` \| `epl` (operator's choice), `auto` (detect again) | refused |
| `code_page` | as in the registration body, up to 32 characters | clears the code page |
| `drawer_pin` | `0` \| `1` | no drawer |
| `render_mode` | `bitmap` \| `native` | refused |

Rules:

- The paper rule is the registration's and is checked on the printer as
  it will be after the change, whenever `kind`, `paper_width`,
  `label_height` or `protocol` is sent: the stored values merged with the
  fields sent, against the new role and language. Every role takes a
  width of 20–200 whole mm; a label printer also a height of 10–200 mm.
  A printer that becomes a label printer must send both `paper_width`
  and `label_height` (422 naming the missing field otherwise); a label
  printer keeps its stored size on other changes. A field the body does
  not name is never changed.
- `protocol`: a named language is stored as the operator's choice and is
  kept across later role changes. `auto` drops that choice and detects
  the language as a registration without `protocol` does (model table,
  the Zebra's own answer for a label printer, otherwise TSPL for a label
  printer and ESC/POS for the rest). A role change keeps the stored
  language, except a language set only from the old role (`protocol_source`
  `default`, `label-kind` or `legacy-upgrade`), which is detected again for
  the new role. A Zebra keeps the head resolution it reported at
  registration.
- A `fiscal_it` printer takes only `nickname`; any other field is refused
  with 409 `setting_not_supported` before its value is checked.
- An empty body, an unknown field, a value outside the table or a paper
  the role cannot print on → 422 (`invalid_paper` for the paper rule).
  Unknown id → 404.
- Answer: `{ "printer": <registration as in GET /devices>, "changed": ["kind", ...] }`.
  `changed` is empty when every value sent was already stored; nothing
  is written then.
- Every applied change is written to `bhm.log` at INFO: printer id and
  `field: before -> after` per field (the nickname by name only).

`GET /version` answers `"features": ["printer-settings"]` from the build
that has this route; an admin app shows the settings controls only when
the list holds `printer-settings`, and asks the operator to update
Device Handler otherwise.

## Frontend settings flow

```
 Settings → Принтери
 ─────────────────────────────────────────────
 [+ Виявити пристрої]   POST /devices/discover
 ─────────────────────────────────────────────
   ▢ STMicro USB POS Printer  (f81ba96ad564)
       Роль:   [Чеки ▼]
       Імʼя:   [Бар-чек          ]
       Папір:  ( ) 58мм   (•) 80мм
       Режим:  (•) Bitmap  ( ) Native
       [Тест друку]   POST /devices/{id}/test-print
       [Зберегти]     POST /devices/register
```

Bitmap is the default — UX-wise the operator can just press Save and
move on. The Native option exists for power users who want native-font
output and accept that they may need to run `/probe-codepage` to find a
table their hardware understands.

## Printec PosAPI terminals

Kinds `printec_pos` («Printec (PosAPI)»), `pumb_pos` (ПУМБ), `raif_pos`
(Райффайзен) and `generic_posapi` talk to the terminal directly over the LAN,
TCP port 5001 by default. A terminal of these kinds saved with port 8080 (the
local JSON bridge of earlier versions, no longer supported) is moved to port
5001 when the manager starts; its old id keeps resolving.

Registration (`POST /terminal/register-manual`): `host`, `port`, `kind`,
`nickname`, optional `default_merchant_id` — the terminal's authorization
profile (e.g. `P0006366`), required only when the terminal is set up for
several bank hosts. `GET /terminal/{id}/merchants` returns that profile as the
only merchant; a `merchant_id` sent with a charge or refund overrides it.

Registration by address — of a terminal of any kind and of a network printer
(`POST /devices/register-manual`) — accepts only an address of the local
network: 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, the shared
address space 100.64.0.0/10 or an IPv6 unique local address (fc00::/7). The
shared address space is accepted only at registration by address: terminal
discovery, the printer network scan and the automatic address update never
search it. Any other address is refused with HTTP 422,
`detail.code` `device_address_not_local` and a `detail.message` to show. A host
name is accepted when every address it resolves to is local; the device is
saved at the resolved address.

| Operation | Request | Notes |
|---|---|---|
| `POST /terminal/charge` | `amount_kopecks`, `currency`, `transaction_uid` | result `ok` / `declined` / `cancelled`; `invoice_num` is the terminal receipt number |
| `POST /terminal/refund`, `extras.operation = "Refund"` (default) | `amount_kopecks`, `rrn` (optional) | refund of an earlier payment |
| `POST /terminal/refund`, `extras.operation = "Void"` | `invoice_num` | cancels a payment of the current day; without `invoice_num` → `missing_invoice_num` |
| `POST /terminal/refund`, `extras.operation = "PartialVoid"` | `amount_kopecks`, `invoice_num` | partial cancel within the current day |
| `POST /terminal/{id}/cancel` | — | interrupts the running operation when the terminal still allows it |
| `GET /terminal/{id}/last-result?transaction_uid=` | — | the operation started with that uid on this manager, as the terminal's journal of successful operations holds it (the record survives a manager restart); `result_unknown` when the manager has no record of it or the terminal does not find it — not found is not a refusal: the day may have been closed or the operation may still be running, so check the terminal before charging again |
| `POST /terminal/{id}/close-day` | — | closes the day for the registered profile, or for every bank host when none is set; returns `{status, answer, receipt}` |

Remote diagnostics (uplink commands; none of them moves money):

| Command | Args | Does |
|---|---|---|
| `printec_probe` | `ip`, `port` | link-open frame; reports whether the terminal acknowledged it and the raw reply |
| `terminal_probe_protocol` | `ip`, `port`, `protocol: "printec"` | same check as `printec_probe` |
| `printec_echo` | `ip`, `port`, `profile` | the terminal checks its connection to the bank |
| `printec_status` | `ip`, `port`, `trans_id` | status of a journalled operation by the terminal's id (default: the last one seen) |
| `terminal_debug_log` | `ip`, `port`, `enabled: "on" \| "off"` | logs every frame to and from that terminal in hex, card data masked, until switched off, two hours pass or the manager restarts |

`printec_echo` and `printec_status` show only the operation, bank and terminal
fields of the reply; every other field is withheld and only its name is listed
under `withheld`.

A card operation with no final answer within two minutes fails with `timeout`;
the manager sends BREAK to the terminal, but the operation may still have
completed, so the key stays claimed and the terminal is checked before charging
again.

## Phase 2 transports (already scaffolded)

`src/devices/scan.py` exposes `discover_network()` and `discover_bluetooth()`
that currently return empty lists; `POST /devices/discover` aggregates
them. Plan:

- **Network** — mDNS Bonjour browse for `_pdl-datastream._tcp` and
  `_ipp._tcp`, plus a fallback nmap-style sweep of port 9100 over a CIDR
  the user supplies in settings.
- **Bluetooth** — list paired devices via `bluetoothctl` (Linux) or
  `pybluez` (cross-platform), filter on UUIDs/class advertised by ESC/POS
  thermal printers. Connect over RFCOMM channel 1.

In both cases the descriptor + id model is unchanged — only the transport
field and the address sub-object differ.

## BarHandler-side stories (proposed BH-*)

### Epic: "Local printer integration (barhandler-manager)"

#### Story 1 — Manager URL + API key in Settings → Інтеграції
Add a new "Принтери" subsection alongside the existing fiscal-integration
list with:
- `managerUrl` (default `http://localhost:9999`)
- `managerApiKey`
- "Тест підключення" button → `GET /health`, surfaces the per-printer
  status badges on success.

#### Story 2 — "Виявити пристрої" flow
- Button calls `POST /devices/discover`.
- Renders a list of cards: label / transport / vendor:product.
- Per card the user picks role (`Чеки` / `Кухня`) + optional nickname +
  paper width + code_page (default Auto).
- "Зберегти" → `POST /devices/register`. App settings store the returned
  `id` keyed by role (`receiptPrinterId`, `kitchenPrinterId`).

#### Story 3 — Fiscal print effect
- New NgRx action `PrintFiscalReceipt` triggered after
  `CheckboxGetReceiptSucceeded` / `VchasnoKasaGetReceiptSucceeded`.
- Mapper builds the `FiscalReceipt` body (numeric fields, not the
  pre-formatted strings already in `IReceiptModel`) — see field-mapping
  table below.
- POST to `${managerUrl}/print/fiscal?printer_id=${receiptPrinterId}`.
- 503 → "Принтер недоступний" toast.
- Network error → fall back to the existing browser-print path.

#### Story 4 — Kitchen ticket
- When an order is created with `Їжа` items, additionally POST to
  `/print/kitchen?printer_id=${kitchenPrinterId}` with `{order_number,
  table, guest, items: [{name, qty, note}]}`.

#### Story 5 — Checkbox text shortcut (optional perf path)
- Instead of building the `FiscalReceipt` payload for Checkbox, the
  frontend may call
  `GET https://api.checkbox.in.ua/api/v1/receipts/{id}/text?width=32`
  and POST the body to `/print/text` verbatim. Already legal-compliant
  per Наказ №329 від 08.06.2021.

#### Story 6 — Drawer toggle on payment
- Optional checkbox on payment modal "Відкрити касовий ящик". When set,
  include `"open_drawer": true` in the print payload.

#### Story 7 — Manager health pill
- Header status pill alongside existing fiscal POS pills — shows
  manager + each registered printer. Poll `GET /health` on login + every
  30 min.

## IReceiptModel → FiscalReceipt mapping

| FiscalReceipt field | Source today |
|---|---|
| `business_name` | from fiscal-operator settings (ФОП name) |
| `point_name` / `address` | from fiscal-operator settings |
| `tax_id` | Checkbox `transaction.tax_id` / Vchasno `company_edrpou` |
| `establishment` | current `Settings → Інтеграції → Заголовок чеку` |
| `items[].name` | `IReceiptModel.products[].name` |
| `items[].quantity` | numeric from raw response (currently buried in `quantityAndPrice`) |
| `items[].price` | numeric (Checkbox `good.price/100`, Vchasno `price`) |
| `items[].sum` | numeric (Checkbox `sum/100`, Vchasno `sum`) |
| `items[].tax_symbol` | currently last char of `priceAndTax` — keep numeric flag instead |
| `items[].uktzed` / `barcode` | already there |
| `items[].excise_codes` | split `exciseValue` into an array |
| `payment_name`, `operation` | already there |
| `paid_sum` / `total_sum` | numeric variants of current strings |
| `taxes[]` | split current `taxName` string into `{name, symbol, rate}` |
| `acquirer.*` | already there in `payment.*` (Vchasno only) |
| `fiscal_number`, `fiscal_date`, `pos_fiscal_number`, `cashier` | already there |
| `qr_url` | `qrCodeUrl` |
| `operator` | from `fiscalOperatorName` enum |
| `footer` | `receiptFooter` from settings |

## Out of scope (Phase 2+)

- LAN + Bluetooth printer discovery (stubs already present)
- Monobank acquiring through the manager
- Label printer (TSPL / ZPL)
- Web UI inside the manager — frontend lives in BarHandler / FitStudio
