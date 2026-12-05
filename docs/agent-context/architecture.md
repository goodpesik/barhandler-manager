# Architecture

## What the manager does

A local HTTP service that sits between the operator's web POS (`bar-handler-app`) and the physical peripherals attached to the operator's machine:

- USB / Bluetooth / network thermal printers (receipt + label, ESC/POS or TSPL)
- POS terminals for card payments (Mono / Privat / Raif / Pivdenny — all speak the SSI ECR JSON protocol over TCP)

The browser can't talk to USB/Bluetooth/TCP directly. The manager exposes a JSON API on `http://localhost:9999` that the browser hits, and translates each call into the appropriate hardware operation.

## Repo layout

```
barhandler-manager/
├── main.py                     # Entry point — loads config, calls server.create_app()
├── cli.py                      # Operator CLI (start/stop/status/restart/logs)
├── config.yaml                 # Operator config (X-Api-Key, optional CORS overrides)
├── VERSION                     # Bumped by publish CI on every production release
├── requirements.txt
├── installers/
│   ├── install.sh              # macOS + Linux installer (Homebrew/apt)
│   ├── install-android.sh      # Termux installer
│   └── install.ps1             # Windows (field-untested)
├── scripts/
│   └── usb_probe.py            # Standalone USB diagnostic
├── src/
│   ├── server.py               # FastAPI app, middleware (CORS+PNA), routes wiring
│   ├── config.py               # YAML loader, install-root aware
│   ├── devices/
│   │   ├── registry.py         # Printer registry (persists to printers.json)
│   │   ├── printer.py          # Device wrapper, status, async job queue
│   │   ├── terminal_registry.py
│   │   └── scan.py             # Discover USB / network / BT
│   ├── models/
│   │   ├── printer.py          # PrinterDescriptor, PrinterRegistration, PrintProtocol
│   │   ├── terminal.py         # ChargeRequest, AcquirerResult, MerchantBinding
│   │   ├── receipt.py
│   │   └── fiscal_receipt.py
│   ├── routes/
│   │   ├── health.py           # GET /health (status, version, printers summary)
│   │   ├── devices.py          # /devices/* — discover, register, probe-codepage
│   │   ├── terminal.py         # /terminal/* — discover, register, charge, cancel
│   │   ├── print_routes.py     # /print/* — receipt, fiscal, label, kitchen, lines, text
│   │   ├── drawer.py           # /drawer/open
│   │   ├── system.py           # /system/* — update, logs, usb-probe
│   │   └── dashboard.py        # GET / — operator-facing HTML dashboard
│   └── services/
│       ├── bitmap_render.py    # PIL → ESC/POS raster, paper-width-aware
│       ├── tspl_render.py      # PIL → TSPL bitmap framing
│       ├── encoding.py         # Cyrillic codepage helpers for ESC/POS
│       ├── fiscal_receipt.py   # FiscalReceipt → printer ops
│       └── terminals/
│           ├── base.py         # TerminalAdapter ABC + TerminalUnavailable
│           ├── ssi.py          # SSI ECR JSON adapter (Mono / Raif / Pivdenny)
│           └── privatbank.py   # PrivatBank PB-JSON adapter
├── docs/
│   ├── SSI-ECR-JSON-protocol-v1.3.2.pdf   # Authoritative spec
│   ├── INTEGRATION-SPEC.md
│   └── agent-context/          # ← you are here
└── tests/                      # pytest, CI gates PRs on these
```

## Release flow

- Branch model: `main` (dev) → `production` (releases).
- CI on push to `production` (`.github/workflows/publish.yml`): builds, signs (ed25519) and uploads the release to `https://downloads.barhandler.com/device-handler/` (bucket `petshandler`, prefix `device-handler/`): `stable/manifest.json` + `.sig`, immutable `releases/<X.Y.Z>/<file>`, `stable/<file>` aliases for download buttons.
- Installers are staged by `scripts/stage_installers.py`: it embeds `src/release_verify.py` and `src/release_keys.py` byte for byte into `install.sh`, `install-android.sh` (via `installers/release-fetch.sh`) and `install.ps1`. The installers in git hold only markers and install nothing unstaged.
- Every installer downloads `stable/manifest.json` + `.sig`, verifies them with the embedded verifier, then downloads `barhandler-manager.tar.gz` (`.zip` for `install.ps1`) from `releases/<version>/` and checks its size and SHA-256 BEFORE unpacking. An older release than the installed one is refused; the same one may be reinstalled. Files sit at the archive root (no top-level folder).
- Bootstrap: `curl -fsSL https://downloads.barhandler.com/device-handler/stable/install.sh | bash` (+ `install-android.sh`, `install.ps1`). Rollback = a new, higher release (clients never downgrade).
- Operator updates: dashboard "Оновити" button → `POST /system/update` → spawns `update.sh` / `update.ps1` (written by the installer) → it verifies the installer with the INSTALLED `src/release_verify.py` and runs it with `--force` / `-Force` only after that. The mac app and the Windows exe update through the manager itself (`src/routes/system.py`, verified the same way).

## SSI ECR JSON protocol

Wire-level brief; full spec in `docs/SSI-ECR-JSON-protocol-v1.3.2.pdf`.

### Transport

- TCP socket on port 3000 (HTTP variant on 3001, we use TCP — universal across firmware versions).
- Frame: `<STX 02 66 01> <LEN 2B big-endian> <DATA UTF-8 JSON ≤64K> <LRC 1B>`, LRC = XOR of every DATA byte.
- 15-second per-request timeout; ≥0.25s pause between consecutive requests (protocol minimum, §1.1).
- No auth at the wire layer — terminal trusts everyone on the LAN.

### Purchase flow (§3.1, §5.2.1)

**Critical:** Mono SSI is a TWO-STEP transaction. Single-step PRs were declining cards in the field for an entire afternoon because step:2 was missing — see [troubleshooting.md → "Card declined when paid via SSI but works on manual entry"](./troubleshooting.md#card-declined-when-paid-via-ssi-but-works-on-manual-entry).

1. ECR sends `{"method":"Purchase", "step":"1", "params":{transAmount, transCurrency, merchantId, ...}}`.
   - `transAmount` is **kopecks** as a **string**: `"100"` = 1 UAH.
   - `transCurrency` is the ISO 4217 code as a string: `"980"` = UAH.
   - `merchantId` is the SSI merchant identifier (12-15 digits).
   - Optional: `transactionUid` (our external ID, echoed back), `discountedAmount`, `splitData`.
2. Terminal acks `{error: false}` immediately, then enters busy state (status S01→S02→S03→S04→S05).
3. ECR polls `{"method":"GetStatus"}` every 500ms (with 300ms inter-request pause). Wait for `status` to become **S00** (idle, single-step done) OR **S08** (waiting for step 2).
4. ECR calls `GetLastResult` (or `GetResultByUid` if we have a `transactionUid`).
   - If `transactionResult` = `"FIRST_STEP_COMPLETED"` OR the idle status was S08 → **send Purchase step:2 with same params**, wait for next S00, call GetLastResult again. The second call has the real `APPROVED`/`DECLINED` + `rrn` + `authCode`.
   - Otherwise it is the final outcome: `_OK_RESULTS` → ok, `_CANCELLED_RESULTS` → cancelled, `DECLINED*` → declined. Any other value (empty, a placeholder, unknown) is raised as `result_unknown`, never declined — a till reads declined as safe to charge again.
5. On `status == "ok"` (success), pull `{"method":"GetLastReceipt"}` — terminal hands back the cardholder slip text (plain text on Linux X990, JSON array with `DynamicImageItem` hex-PNG on Android). Stored in `AcquirerResult.terminal_receipt` so the frontend can print it on a receipt printer. (Terminal doesn't auto-print slip in SSI-driven mode by design — the ECR owns slip printing.)

### Status codes (§4.3.4)

| Code | Meaning |
|---|---|
| S00 | Idle (operation complete OR no operation) |
| S01 | Busy, executing transaction |
| S02 | Waiting for card insert |
| S03 | Waiting for PIN / signature |
| S04 | Talking to bank |
| S05 | Printing receipt |
| S06 | Needs Z-report |
| S07 | Cardholder must remove card |
| S08 | Waiting for step:2 of multi-pass operation |

### Error codes (§4.3.3)

**Two distinct categories — handle differently.**

**"Запит" (Request, E00–E09)** — protocol/format problems. These are SERVICE failures, raise `TerminalUnavailable` → HTTP 503 to the frontend.

| Code | Meaning |
|---|---|
| E01 | Protocol version not supported |
| E02 | Checksum error |
| E03 | JSON format error |
| E04 | Required fields missing |
| E05 | Unknown method |
| E06 | Terminal busy |
| E07 | Merchant ID not found |
| E18 | Printer out of paper / printer inoperational |
| E19 | Transaction amount out of limit |

**"Операція" (Operation, E10–E22, mostly)** — legitimate transaction outcomes. These should surface as `AcquirerResult{status:"declined"|"cancelled"}` with HTTP 200, not 503. Implemented in `_business_error_to_result()` in `ssi.py`:

| Code | Maps to | Meaning |
|---|---|---|
| E10 | declined | Connection error (bank link down) |
| E11 | declined | Verification error (PIN/signature) |
| E12 | **cancelled** | Operator/cardholder hit Cancel |
| E16 | declined | Card read error |
| E17 | declined | EMV error |

### `step` field

Generally `Optional` (§4.2.1 global key table), but **mandatory** for Purchase (§5.2.1.1 — bold in example = required). The reference emulator (`SSI Json Emul 2`) doesn't send `step` because it predates spec v1.2.6 (2025-01-31) which formalised it. **Trust the PDF, not the emulator** when they disagree.

## Frontend integration shape

The manager response on `POST /terminal/charge`:

```json
{
  "terminal_id": "651fc4b1dbac",
  "result": {
    "status": "ok",          // or "declined" / "cancelled"
    "rrn": "024106595666",
    "auth_code": "072934",
    "cardmask": "559532419******4",
    "paysys": "MASTERCARD",
    "bank_name": "АТ Універсал банк",
    "terminal_id": "PQ016684",
    "pos_entry_mode": "CONTACTLESS",
    "invoice_num": "000332",
    "raw_transaction_result": "APPROVED_ONLINE",
    "error_code": null,
    "error_message": null,
    "terminal_receipt": "<text or JSON-array of DynamicImageItem>",
    "vendor_data": { ...full GetLastResult.params verbatim... }
  }
}
```

Frontend should `switch` on `result.status`:
- `"ok"` → `CreditCardPaymentStatus.Approved`
- `"cancelled"` → `CreditCardPaymentStatus.Canceled` (Vchasno Kasa enum, reused)
- `"declined"` → `CreditCardPaymentStatus.Declined`
- everything else → `CreditCardPaymentStatus.Error`

## CORS + PNA

`src/server.py` has TWO middlewares:
1. `CORSMiddleware` (Starlette) — gates on `allow_origins` + `allow_origin_regex`. Default regex covers Firebase Hosting (`*.web.app`/`*.firebaseapp.com`), the exact product admin hosts (`OUR_PRODUCT_HOSTS`), `localhost` (any port, any scheme including `capacitor://`).
2. `cors_and_pna` (ours, `@app.middleware("http")`) — short-circuits Chrome 117+ Private Network Access preflight (`Access-Control-Request-Private-Network: true`). Starlette returns 400 on these by default with no opt-in; we answer them directly with `Access-Control-Allow-Private-Network: true` plus the standard CORS echo headers, gated on the same origin allow-list. See [troubleshooting.md → "PWA can't reach localhost manager"](./troubleshooting.md#pwa-cant-reach-localhost-manager).

### Fiscal signing pairing (PET-1728)

`src/services/fiscal_pairing.py` keeps the browsers allowed to call the register routes that sign with the shop's key or remove data: approved pairings in `APP_DIR/fiscal-pairings.json` (SHA-256 verifiers only, mode 0600, 20 per product, least recently used dropped), waiting requests in memory (5 min, 3 at once). `routes/offline.py` classifies every `_FISCAL_ROUTES` method as `OPEN` or `PAIRED` and checks `X-Fiscal-Pairing` before the body is read or anything is forwarded. Approve / refuse / list / revoke answer only the manager's own page (`origin_guard.own_page`: exact same Origin as Host, `Sec-Fetch-Site: same-origin` when sent; a GET may prove itself by `Sec-Fetch-Site` alone); the dashboard is served with `X-Frame-Options: DENY` and `frame-ancestors 'none'`. Asking for a pairing is allowed from the product admin pages only (`server.allow_local_pairing` for localhost). `/offline/deactivate` removes the product's pairings. Refusal vs log-only follows `src/services/cutover.py::strict_checks_enforced` — the one switch for all checks old app builds cannot pass, flipped by release 3.0.0 (`ENFORCED_BY_DEFAULT`), overridable by `server.enforce_strict_checks`.

`allow_credentials=False` — we auth via custom `X-Api-Key` header, not cookies, so credentials gain nothing and break stricter clients (Android Chrome) when combined with `allow_headers=["*"]`.
