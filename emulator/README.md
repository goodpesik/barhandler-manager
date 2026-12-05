# Emulators (local test tools)

This package holds device-side emulators so you can exercise the full
manager flow with no hardware:

| Run | Emulates | What you do |
|---|---|---|
| `python3 -m emulator` | **POS terminal** — any supported bank (SSI / Privat / BPOS / Oschad / Printec PosAPI) | pick a bank, approve / decline / cancel charges **and refunds** from a console menu |
| `python3 -m emulator.printer` | **ESC/POS thermal printer** (RAW/9100) | watch receipts render live in your browser |
| `python3 -m emulator.label_printer` | **TSPL label printer** (RAW/9100) | watch labels render live in your browser |
| `python3 -m emulator.zebra_label_printer` | **Zebra LP 2824 Plus** (ZPL II + EPL2, RAW/9100) | watch labels render live in your browser; a TSPL job pauses it like the real printer |
| `python3 -m emulator.fiscal_epos` | **Epson RT fiscal printer** (Fiscal ePOS-Print / EpsonFPMate, HTTP) | watch Documenti Commerciali render live; test Z/X + error 17 |

An emulator on this machine listens on the loopback, and the manager
registers a device at a loopback address (`127.0.0.1`, `::1`) only when it
was started with `BHM_ALLOW_LOOPBACK_DEVICES=1`:

```bash
BHM_ALLOW_LOOPBACK_DEVICES=1 .venv/bin/python main.py
```

No installer sets it: a shop's manager refuses a loopback device.

---

# ESC/POS printer emulator (local test tool)

Acts as a **network thermal printer**: it listens on the raw-9100 print
port exactly like a real ESC/POS printer, so the manager's python-escpos
`Network` driver prints to it **without any manager-side change**. Every
job is reconstructed pixel-for-pixel into a PNG and shown on a **live web
page** — newest receipt on top. Nothing is written to disk; receipts live
in memory only.

It supports both paper modes the manager drives — **58mm (384 dots)** and
**80mm (576 dots)** — and *auto-detects* which one from the `GS v 0`
raster header, so you don't have to configure it. The default **bitmap**
render mode (every glyph + the fiscal QR rasterised) reproduces exactly;
the `native` code-page text mode is decoded best-effort for the preview.

> **Local only.** Not imported by the manager app, not wired into any
> route, not for production.

## Install & run

```bash
cd barhandler-manager
pip install -r emulator/requirements.txt
python -m emulator.printer            # RAW sink on 0.0.0.0:9100, viewer on :8089
```

Open the viewer it prints (default <http://127.0.0.1:8089>) and leave it
up. Options: `--host`/`--port` (RAW sink, default `0.0.0.0:9100`),
`--web-host`/`--web-port` (viewer, default `127.0.0.1:8089`),
`--paper {58,80}` (fallback width when a job has no raster),
`--manager-port`, `--register`.

**Address change (DHCP):** at the idle menu choose **📡 Змінити адресу (новий
DHCP)** and type `host` or `host:port` — the listener moves there with the same
serial number (`--serial`, default `EMU-0001`), the way a terminal on a mobile
hotspot comes back with a new address. Two emulators started with the same
`--serial` on two addresses are the same terminal too. The manager looks a
terminal with a known serial number up by it when the stored address stops
answering, and **Оновити адресу** in its dashboard does the same on demand.
The lookup sweeps this machine's /24 and `127.0.0.1` on the registered port,
so on one machine register the emulator at `127.0.0.1`, then move it to the
machine's own LAN address with the same port.

## Point the manager at it

The manager finds network printers by scanning its **LAN /24** (loopback
is skipped), so the realistic flow is discover → register:

```bash
# 1) discover — the emulator answers on the host's LAN IP:9100
curl -s -X POST http://127.0.0.1:9999/devices/discover \
  -H "X-Api-Key: bf11b47b-e139-4f03-8e02-9c2e692f91b8" | jq

# 2) register the returned network-printer id
curl -X POST http://127.0.0.1:9999/devices/register \
  -H "X-Api-Key: bf11b47b-e139-4f03-8e02-9c2e692f91b8" \
  -H "Content-Type: application/json" \
  -d '{"id":"<id>","kind":"receipt","paper_width":58}'
```

**Localhost, no LAN?** Discovery can't see `127.0.0.1`, so seed the
registration directly and restart the manager:

```bash
python -m emulator.printer --register printers.json    # writes a 127.0.0.1:9100 entry
```

Then print from the app (or `POST /devices/<id>/test-print`) and the
receipt appears in the viewer instantly.

## How it works

The manager's bitmap pipeline emits each line — and the fiscal QR — as a
single `GS v 0` raster (`src/services/bitmap_render.image_to_gs_v_0`), so
that's the only image command on the wire. The emulator:

1. Parses the ESC/POS stream (handling partial commands across TCP reads).
2. Decodes every `GS v 0` back into a 1-bit bitmap and stacks them.
3. On the paper cut (`GS V`) finalises the stack into one PNG receipt.
4. Answers the manager's pre-flight status queries (`DLE EOT 1` / `DLE EOT
   4`) with a single `0x12` byte → *online + paper adequate*; without this
   the manager's `is_online()` check refuses to print.

Wire-level detail and unhandled-command logging go to
`printer-emulator.log`.

---

# TSPL label printer emulator (local test tool)

Same idea as the ESC/POS printer emulator above, but for **label**
printers. Dedicated label printers (Xprinter XP-246B/235B/237B class,
TSC, GoDEX) speak **TSPL**, not ESC/POS — the manager sends them a
`SIZE / GAP / DIRECTION / CLS / BITMAP / PRINT` job (see
`src/services/tspl_render.py`). This emulator listens on RAW/9100,
reconstructs each `BITMAP` into a PNG, and shows it in a **live web
viewer** — newest label first. In-memory only.

Byte-for-byte consistent with the manager's TSPL encoder:
`tests/test_label_emulator.py` feeds real `image_to_tspl_bitmap` output
through the emulator's parser and asserts pixel-perfect reconstruction.

> **Local only.** Not imported by the manager app, not wired into any
> route, not for production.

## Install & run

```bash
cd barhandler-manager
pip install -r emulator/requirements.txt
python -m emulator.label_printer      # RAW sink on 0.0.0.0:9100, viewer on :8090
```

Open the viewer it prints (default <http://127.0.0.1:8090>). Options:
`--host`/`--port` (RAW sink, default `0.0.0.0:9100`),
`--web-host`/`--web-port` (viewer, default `127.0.0.1:8090`),
`--label-width` / `--label-height` / `--gap` (mm — used in the register
hint; actual width auto-detected from the `BITMAP` header),
`--manager-port`, `--register`.

> Both emulators default to RAW port 9100. You can now run the receipt
> **and** the label emulator together on one host: whichever starts second
> finds 9100 busy and automatically steps to the next free port (9101/9102),
> printing a notice. LAN discovery scans 9100–9102, so **both** show up in
> Discover — register each with its role.

## Point the manager at it

Discovery finds it as a network printer; register it as a **label** with
the TSPL protocol (the console prints the exact `curl`):

```bash
curl -X POST http://127.0.0.1:9999/devices/register \
  -H "X-Api-Key: bf11b47b-e139-4f03-8e02-9c2e692f91b8" \
  -H "Content-Type: application/json" \
  -d '{"id":"<id>","kind":"label","protocol":"tspl","paper_width":40,"label_height":30,"label_gap":2}'
```

**Localhost, no LAN?** Seed it directly and restart the manager:

```bash
python -m emulator.label_printer --register printers.json    # 127.0.0.1:9100 label entry
```

Then print a label from the app (or `POST /devices/<id>/test-print`) and
it appears in the viewer instantly. Wire detail → `label-emulator.log`.

---

# Емулятор Zebra LP 2824 Plus (ZPL II / EPL2)

Те саме, що й емулятор TSPL вище, але для принтера етикеток **Zebra
LP 2824 Plus**. Емулятор слухає RAW-порт 9100, як мережевий Zebra, сам
визначає мову кожного завдання — ZPL II (`^XA … ^XZ`) або EPL2 (`N`, `q`,
`Q`, `GW`, `A`, `B`, `P`) — і показує кожну етикетку на **веб-сторінці**
(найновіша — першою). На диск нічого не пишеться, етикетки зберігаються
лише в пам'яті.

Поведінка, як у LP 2824 Plus:

- 203 dpi (8 точок/мм), найбільша ширина друку 448 точок (56 мм);
- відповідає на запити стану: `~HS` (три рядки стану, прапорець паузи),
  `~HI` (`LP2824 Plus,V61.17.17Z,8,8176KB`), EPL2 `UQ`;
- завдання TSPL (або нерозпізнані дані) переводить принтер у стан
  «пауза»: нічого не друкується, наступні завдання відкидаються, `~HS`
  повертає прапорець паузи `1`. Сторінка показує паузу та її причину і
  кнопку **«Feed — продовжити друк»** (аналог кнопки Feed на принтері).

Узгодженість з Device Handler перевіряє `tests/test_zebra_labels.py`:
Device Handler друкує на емулятор, а тест читає етикетки зі сторінки
емулятора.

> **Лише для локальної перевірки.** Device Handler емулятор не імпортує.

| Мова | Команди |
|---|---|
| ZPL II | `^XA ^XZ ^PW ^LL ^LH ^PO ^FO ^FT ^A ^CF ^CI (28 = UTF-8, 33 = Windows-1251) ^FH ^FD ^FS ^GB ^GFA/^GFB (hex, стиснення ZPL, :Z64:, :B64:) ~DG ^XG ^BY ^BE ^BC ^PQ ~HS ~HI ~PS ~JA`; `^MN ^MT ^MD ^PR ^MM ^LT ^LS` приймаються без впливу на зображення |
| EPL2 | `N q Q R ZT ZB I8 A B (E30 = EAN-13, решта — Code 128) GW LO X P UQ` |

Графіка: у ZPL `^GF` біт 1 — чорна точка; у EPL2 `GW` біт 0 — чорна точка.
Штрихкоди EAN-13 і Code 128 малюються повноцінними штрихкодами з підписом.
Текст малюється шрифтом Noto Sans Mono з репозиторію, кирилиця
відображається при `^CI28` (ZPL) або `I8,C,001` (EPL2). Шрифти принтера не
відтворюються точно: розміри тексту наближені.

## Встановлення і запуск

macOS (Термінал):

```sh
cd barhandler-manager
python3 -m pip install -r emulator/requirements.txt
python3 -m emulator.zebra_label_printer    # RAW 0.0.0.0:9100, сторінка на :8091
```

Windows (`cmd`; Python 3 з <https://www.python.org/downloads/>, позначка
«Add python.exe to PATH»):

```bat
cd barhandler-manager
pip install -r emulator\requirements.txt
python -m emulator.zebra_label_printer
```

Відкрити сторінку, яку друкує емулятор (типово <http://127.0.0.1:8091>).
Параметри: `--host`/`--port` (RAW-порт, типово `0.0.0.0:9100`),
`--web-host`/`--web-port` (сторінка, типово `127.0.0.1:8091`),
`--protocol {zpl,epl}` (мова в підказці реєстрації та в записі
`--register`, типово `zpl`), `--label-width`/`--label-height` (розмір
паперу в мм для підказки реєстрації та запису `--register`, типово
58×40), `--gap` (мм, підказка реєстрації),
`--manager-port`, `--register`. Журнал — `zebra-emulator.log` у поточній
папці. Якщо macOS запитує дозвіл на вхідні з'єднання для Python —
дозволити.

> Усі емулятори принтерів типово слухають RAW-порт 9100. Якщо порт
> зайнятий (наприклад, уже запущено емулятор TSPL), емулятор Zebra займає
> наступний вільний (9101/9102) і повідомляє про це. Пошук Device Handler
> опитує 9100–9102, тож знаходить обидва. Так само сторінка переходить на
> наступний вільний порт, якщо 8091 зайнятий.

## Підключення до Device Handler

Device Handler шукає мережеві принтери в своїй мережі /24 і адресу
`127.0.0.1` пропускає, тому емулятор слухає `0.0.0.0` і знаходиться за
мережевою адресою комп'ютера.

1. Відкрити Device Handler (`http://127.0.0.1:9999`) → «Сканувати
   принтери». У списку знайдених — `Network printer <адреса>`.
2. «Роль» — **Етикетка**, «Мова» — **ZPL (Zebra)** (або **EPL2 (Zebra)**)
   → «Зареєструвати». У колонці «Папір» для етикетки вказати ширину та
   висоту паперу в цілих міліметрах (типово 58×40) — розмір рулону, що
   заправлений у принтер. Етикетка з Petshandler друкується в розмірі
   свого шаблону; розмір паперу з реєстрації застосовується до тестового
   друку та до завдання без розміру шаблону. Мову слід обрати вручну: запит ідентифікації Zebra
   (`~HI`) Device Handler надсилає лише принтеру, назва якого вказує на
   Zebra, а `Network printer <адреса>` такою назвою не є.
3. Друк етикетки з Petshandler або тестовий друк —
   етикетка з'являється на сторінці емулятора.

**Лише цей комп'ютер, без мережі?** Записати реєстрацію напряму і
перезапустити Device Handler:

```sh
python3 -m emulator.zebra_label_printer --register printers.json
```

**Windows, через диспетчер друку.** Щоб завдання проходили тим самим
шляхом, що й у клієнта: «Принтери та сканери» → «Додати пристрій» →
«Потрібного принтера немає в списку» → «Додати принтер за TCP/IP-адресою»
→ «Пристрій TCP/IP», адреса `127.0.0.1`, без опитування принтера; порт
«Особливий» → протокол **Raw**, порт **9100**; драйвер **Generic / Text
Only**; назва з «Zebra», наприклад `Zebra LP2824 Plus (емулятор)` — за
назвою Device Handler визначає мову ZPL. Пробну сторінку Windows не
друкувати: вона надходить як текст і переводить емулятор у паузу.

**macOS, друк з інших програм** (Device Handler черга CUPS не потрібна):

```sh
lpadmin -p ZebraEmu -E -v socket://127.0.0.1:9100 -m raw
```

Пробна сторінка CUPS теж переводить емулятор у паузу.

## Як зняти паузу

- кнопка **«Feed — продовжити друк»** на сторінці емулятора;
- або ZPL-команда `~PS` (відновити друк) чи `~JA` (скасувати все);
- або перезапуск емулятора (Ctrl+C і запуск знову).

---

# POS terminal emulator (local test tool)

Emulates the **terminal side** of every ECR protocol the manager supports, so
you can exercise the full `barhandler-manager → terminal` flow — discover,
register, charge, refund, approve/decline/cancel — with no real hardware. Pick
which bank to emulate at startup, and **switch banks while idle** without
restarting.

**Refunds** (BH-177) work on the two protocols whose adapters can refund at
all — SSI (`Refund` / `Void` / `PartialVoid`) and PrivatBank (`Refund`). The
console says which one it is asking about, and the emulator refuses a refund
that arrives without the key the real terminal needs: `rrn` or `authCode` for
a refund, the terminal receipt number for a void. BPOS / Oschad have
no refund in the manager either (`base.refund` answers `refund_unsupported`),
so their emulators do not pretend to have one: an unknown command is refused,
never answered with a quiet "success".

**Merchants (1 or 2).** The emulated terminal reports either one merchant or
two. The startup menu asks how many; the idle menu switches the count and
rebuilds the listener on the same port. A start with `--kind` uses one
merchant. The second is derived from the first: the trailing
number of `--merchant-id` and of `--terminal-id` steps up by one, and
`--merchant-name` gets its position appended. Every protocol reports the whole
list in its merchant-list response (`GetMerchantListDetailed`,
`ServiceMessage getMerchantList`, cmd `80`, `merchants`);
PrivatBank keys that response by the merchant's index, the other three carry the
merchant id. Operations run for the first merchant.

| Bank(s) | Protocol | Default port | `kind` |
|---|---|---|---|
| Monobank | SSI ECR JSON (STX/LEN/LRC) | 3000 | `mono_pos` |
| any SSI-firmware unit | SSI ECR JSON | 3000 | `generic_ssi` |
| PrivatBank | PrivatBank JSON (`\x00`-terminated) | 2000 | `privat_pos` |
| Bank Pivdenny / Sense (Alfa) | BPOS1 / Light (len-prefixed JSON) | 8888 | `pivdenny_pos` / `sense_pos` |
| Oschadbank | Oschad ECR (STX/ETX JSON) | 7777 | `oschad_pos` |
| PUMB / Raiffeisen / any Printec | Printec PosAPI (framed session) | 5001 | `pumb_pos` / `raif_pos` / `printec_pos` |

Each emulator is byte-consistent with its manager adapter
(`src/services/terminals/*.py`); `tests/test_emulator_roundtrip.py` drives the
real adapters against every emulator to keep them in lock-step.
The bridge protocols (BPOS/Oschad) reproduce our best-effort model of those wire
formats — see the `# SPEC:` notes in the adapters.

> **Local only.** Not imported by the manager app, not wired into any route,
> not for production.

## Install & run

```bash
cd barhandler-manager
pip install -r emulator/requirements.txt
python -m emulator                    # menu: pick a bank
python -m emulator --kind privat_pos  # or start straight on one bank
```

Options: `--kind {mono_pos,generic_ssi,privat_pos,pivdenny_pos,sense_pos,
oschad_pos,pumb_pos,raif_pos,printec_pos}`, `--host`, `--port` (override the bank's
default port), `--manager-port` (default 9999), `--merchant-id`,
`--merchant-name`, `--terminal-id` (all three name the **first** merchant),
`--answer {approve,decline,cancel}` (answer every operation that way with no
console menu; together with `--kind` the emulator starts waiting at once and
Ctrl-C quits), `--profile` (Printec only, see below).

**Switching banks:** at the idle menu choose **🔀 Змінити термінал** — the old
listener is torn down and the new protocol comes up on its own port. To leave
the "waiting for transactions" state back to that menu, press **Ctrl-C**.

**Merchants:** at the idle menu choose **🏪 Змінити кількість мерчантів** (1 or
2) — the listener is restarted with the new merchant list on the same port. The
banner lists every merchant with its `MID` and `TID`.

## Point the manager at it

Discovery scans the LAN, so for a localhost emulator register it manually. The
console prints the exact `curl` (with the right `kind` + port) for whichever
bank you picked:

```bash
curl -X POST http://127.0.0.1:9999/terminal/register-manual \
  -H "X-Api-Key: bf11b47b-e139-4f03-8e02-9c2e692f91b8" \
  -H "Content-Type: application/json" \
  -d '{"host":"127.0.0.1","port":2000,"kind":"privat_pos","nickname":"Емулятор"}'
```

(`X-Api-Key` is the manager's `DEFAULT_API_KEY`; override if your `config.yaml`
sets a custom one.) The terminal then shows up in the app's payment modal like
a real one.

## Use it

1. Start the emulator, pick a bank, register it (above).
2. In the app: card payment → pick the emulator terminal → Pay.
3. The emulator console shows the operation (Оплата / ПОВЕРНЕННЯ / СКАСУВАННЯ),
   the amount, and an arrow-key menu: **Approve / Decline / Cancel** (↑/↓, Enter).
4. The app receives the matching outcome (approved / declined / cancelled).

Wire traffic is logged to `emulator.log` (`tail -f emulator.log`).

## Printec PosAPI (PUMB / Raiffeisen / any Printec)

One PosAPI operation is a whole session on one connection: link open (ENQ →
ACK), request (DATA → ACK), then the terminal sends IDENTIFIER (its id of the
operation), waits for the console decision and sends CONFIRM / DECLINE /
BREAK. A cancel from the manager (BREAK) while the console is still deciding
cancels the operation. Approved operations are journalled, so the manager's
`last-result` (STATUS) finds them. The console shows, for every operation, the
`profile` the request carried or «без мерчанта» when it carried none.

**Merchants on Printec.** The protocol has no merchant list, so the emulator is
never asked for one. Device Handler answers `GET /terminal/{id}/merchants` for a
Printec terminal from its registration: an empty list when the terminal was
registered without `default_merchant_id`, one merchant (that profile) when it
was registered with it. `--profile P0006366` puts that field into the register
command the banner prints. Device Handler cannot report two merchants for a
Printec terminal.

Scenarios (start the emulator on the computer that runs Device Handler; it
listens on `127.0.0.1:5001`):

| Scenario | Start | Register (once per scenario, see the banner) |
|---|---|---|
| no merchant, approved | `python -m emulator --kind pumb_pos --answer approve` | without `default_merchant_id` |
| one profile, approved | `python -m emulator --kind pumb_pos --answer approve --profile P0006366` | with `"default_merchant_id":"P0006366"` |
| declined by the terminal | `python -m emulator --kind pumb_pos --answer decline` | either |
| cancelled on the terminal | `python -m emulator --kind pumb_pos --answer cancel` | either |
| decide by hand | `python -m emulator --kind pumb_pos` → «Чекати на транзакції» | either |

Switching between «no merchant» and «one profile» means registering the
terminal again: remove the old registration first
(`curl -X DELETE http://127.0.0.1:9999/terminal/<id> -H "X-Api-Key: ..."`, the
id is in `GET /terminal`), then run the register command the banner prints.

A merchant list that cannot be fetched is a Device Handler answer, not a
terminal one: for a Printec terminal Device Handler never asks the terminal.
To try it from the browser, block the request URL pattern
`*/terminal/*/merchants` in DevTools (Network → right click → Block request
URL) before opening the card payment.
