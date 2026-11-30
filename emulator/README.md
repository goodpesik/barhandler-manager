# Emulators (local test tools)

This package holds device-side emulators so you can exercise the full
manager flow with no hardware:

| Run | Emulates | What you do |
|---|---|---|
| `python3 -m emulator` | **POS terminal** — any supported bank (SSI / Privat / PosAPI / BPOS / Oschad) | pick a bank, approve / decline / cancel charges **and refunds** from a console menu |
| `python3 -m emulator.printer` | **ESC/POS thermal printer** (RAW/9100) | watch receipts render live in your browser |
| `python3 -m emulator.label_printer` | **TSPL label printer** (RAW/9100) | watch labels render live in your browser |
| `python3 -m emulator.zebra_printer` | **Zebra LP 2824 Plus** (ZPL II + EPL2, RAW/9100) | every label saved as a PNG; a TSPL job pauses it like the real printer |
| `python3 -m emulator.fiscal_epos` | **Epson RT fiscal printer** (Fiscal ePOS-Print / EpsonFPMate, HTTP) | watch Documenti Commerciali render live; test Z/X + error 17 |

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

Емулятор принтера етикеток Zebra LP 2824 Plus для перевірки друку цінників
без принтера. Файл `emulator/zebra_printer.py` самодостатній: потрібні лише
Python 3.10+ і Pillow.

Поведінка, як у LP 2824 Plus:

- приймає завдання на TCP-порт 9100 (RAW), 203 dpi (8 точок/мм), найбільша
  ширина друку 448 точок (56 мм);
- мову кожного завдання визначає сам: ZPL II (`^XA ... ^XZ`) або EPL2
  (`N`, `q`, `Q`, `GW`, `A`, `B`, `P`);
- кожну надруковану етикетку зберігає у PNG у папці виводу
  (`<дата-час>_<zpl|epl>_<номер>.png`), журнал — у `zebra-emulator.log`
  в тій самій папці та в консолі;
- відповідає на запити стану: `~HS` (три рядки стану, прапорець паузи),
  `~HI` (`LP2824 Plus,V61.17.17Z,8,8176KB`), EPL2 `UQ`;
- завдання TSPL (або нерозпізнані дані) переводить принтер у стан
  «пауза»: нічого не друкується, наступні завдання відкидаються, `~HS`
  повертає прапорець паузи `1`.

Підтримувані команди:

| Мова | Команди |
|---|---|
| ZPL II | `^XA ^XZ ^PW ^LL ^LH ^PO ^FO ^FT ^A ^CF ^CI (28 = UTF-8, 33 = Windows-1251) ^FH ^FD ^FS ^GB ^GFA/^GFB (hex, стиснення ZPL, :Z64:, :B64:) ~DG ^XG ^BY ^BE ^BC ^PQ ~HS ~HI ~PS ~JA`; `^MN ^MT ^MD ^PR ^MM ^LT ^LS` приймаються без впливу на зображення |
| EPL2 | `N q Q R ZT ZB I8 A B (E30 = EAN-13, решта — Code 128) GW LO X P UQ` |

Графіка: у ZPL `^GF` біт 1 — чорна точка; у EPL2 `GW` біт 0 — чорна точка.
Штрихкоди EAN-13 і Code 128 малюються повноцінними штрихкодами з підписом.
Текст малюється шрифтом Noto Sans Mono з репозиторію (або Arial у Windows),
кирилиця відображається при `^CI28` (ZPL) або `I8,C,001` (EPL2). Шрифти
принтера не відтворюються точно: розміри тексту наближені.

## Запуск у Windows

1. Встановити Python 3 з <https://www.python.org/downloads/> (позначити
   «Add python.exe to PATH»).
2. У командному рядку (`cmd`):

   ```bat
   pip install pillow
   cd <папка з barhandler-manager>
   python -m emulator.zebra_printer --out C:\zebra-labels
   ```

   Без репозиторію достатньо скопіювати один файл `zebra_printer.py` і
   запустити `python zebra_printer.py --out C:\zebra-labels`.

Параметри: `--host` (типово `127.0.0.1`; `0.0.0.0` — приймати завдання з
мережі), `--port` (типово `9100`), `--out` (папка для PNG і журналу,
типово `zebra-labels` у поточній папці), `--verbose` (журнал кожної
команди). Якщо порт 9100 зайнятий, емулятор повідомляє про це і
завершується: порт принтера Windows має збігатися з портом емулятора.

## Принтер Windows «Generic / Text Only» на 127.0.0.1:9100

Так завдання проходять тим самим шляхом, що й у клієнта (через диспетчер
друку Windows). Емулятор має бути запущений.

1. «Параметри» → «Bluetooth і пристрої» → «Принтери та сканери» →
   «Додати пристрій» → «Потрібного принтера немає в списку».
2. «Додати принтер за TCP/IP-адресою або іменем вузла» → «Далі».
3. Тип пристрою «Пристрій TCP/IP», адреса `127.0.0.1`, зняти позначку
   «Опитати принтер і автоматично вибрати драйвер» → «Далі».
4. Якщо Windows запитує додаткові відомості про порт: «Особливий» →
   «Параметри» → протокол **Raw**, номер порту **9100** → «OK» → «Далі».
5. Драйвер: виробник **Generic**, принтер **Generic / Text Only** →
   «Далі». Назва принтера, наприклад, `Zebra LP2824 Plus (емулятор)`.
6. Спільний доступ не надавати. **Пробну сторінку не друкувати**: вона
   надходить як звичайний текст, і емулятор переходить у паузу (див. нижче,
   як зняти паузу).

Перевірити порт: властивості принтера → «Порти» → вибраний порт
`127.0.0.1` → «Налаштувати порт»: протокол Raw, порт 9100.

## Реєстрація в Device Handler

1. У налаштуваннях пристроїв натиснути «Знайти пристрої».
2. У розділі «Знайдені (ще не зареєстровані)» вибрати принтер
   `Zebra LP2824 Plus (емулятор)`.
3. «Роль» — **Принтер цінників**, «Ширина паперу» — **40 мм** →
   «Зареєструвати».
4. «Тестовий друк» або друк цінника з програми. Етикетка з'являється у
   папці виводу як PNG, у консолі — рядок `PRINTED ZPL label` або
   `PRINTED EPL label` з розміром у точках і міліметрах.

Мову принтера Device Handler визначає під час реєстрації: принтер Windows
з «Zebra», «ZDesigner» або «ZPL» у назві принтера чи драйвера — ZPL, з
«EPL» — EPL2. Тому назва принтера Windows має містити «Zebra» (як у
прикладі вище); принтер `Generic / Text Only` без такої назви
реєструється як TSPL. Мову можна обрати вручну в колонці «Мова»
інтерфейсу Device Handler (`http://127.0.0.1:9999`, «Сканувати
принтери»): **ZPL (Zebra)** або **EPL2 (Zebra)**.

Якщо на принтер цінників іде TSPL (стара версія Device Handler або мова
TSPL при реєстрації), емулятор, як і справжній LP 2824 Plus, переходить
у паузу, у консолі — рядок `PAUSED: TSPL job`, PNG не створюється.

## Запуск на macOS

1. Python 3: `python3 --version` у Терміналі; якщо його немає —
   `xcode-select --install` або інсталятор з
   <https://www.python.org/downloads/>.
2. У Терміналі:

   ```sh
   python3 -m pip install pillow
   cd <папка з barhandler-manager>
   python3 -m emulator.zebra_printer --host 0.0.0.0 --out ~/zebra-labels
   ```

   Без репозиторію: `python3 zebra_printer.py --host 0.0.0.0 --out ~/zebra-labels`.
   Якщо macOS запитує дозвіл на вхідні з'єднання для Python — дозволити.

**Чому `--host 0.0.0.0`.** На macOS Device Handler не використовує
системний список принтерів (CUPS). Принтери він знаходить через USB або в
локальній мережі: опитує порт 9100 на адресах своєї мережі /24 і адресу
`127.0.0.1` пропускає. Емулятор, що слухає лише `127.0.0.1`, пошук не
знайде; з `0.0.0.0` він відповідає на мережевій адресі Mac
(наприклад, `192.168.1.25`), і Device Handler бачить його як мережевий
принтер. Це той самий шлях, яким Device Handler друкує на мережевий
Zebra.

Реєстрація:

1. Запустити Device Handler, відкрити `http://127.0.0.1:9999` →
   «Сканувати принтери». У списку знайдених — `Network printer <адреса Mac>`
   або мережеве ім'я Mac.
2. «Роль» — **Етикетка**, «Мова» — **ZPL (Zebra)** → «Зареєструвати».
   Мову слід обрати вручну: запит ідентифікації Zebra (`~HI`) Device
   Handler надсилає лише принтеру, назва якого вказує на Zebra (бренд,
   мережеве ім'я `ZBR…`, USB-виробник Zebra), а `Network printer <адреса>`
   такою назвою не є. Для перевірки EPL2 обрати «Мова» — **EPL2 (Zebra)**.
3. Ширина 40 мм задається з програми Petshandler: «Налаштування» →
   «Інтеграції» → «Пристрої» → «Знайти пристрої» → роль «Принтер
   цінників», ширина 40 мм → «Зареєструвати». Програма мову не передає;
   мова, обрана в Device Handler, зберігається.
4. «Тестовий друк» або друк цінника. PNG — у `~/zebra-labels`.

Черга CUPS для Device Handler не потрібна. Вона знадобиться лише для
друку на емулятор з інших програм Mac:

```sh
lpadmin -p ZebraEmu -E -v socket://127.0.0.1:9100 -m raw
```

(або «Системні параметри» → «Принтери та сканери» → «Додати принтер» →
вкладка IP, адреса `127.0.0.1`, протокол «HP Jetdirect – Socket», драйвер
«Generic» / необроблений). Пробна сторінка CUPS надходить не як ZPL і
переводить емулятор у паузу.

## Як зняти паузу

- натиснути **Enter** у вікні емулятора (аналог кнопки Feed на принтері);
- або надіслати ZPL-команду `~PS` (відновити друк) чи `~JA` (скасувати
  все);
- або перезапустити емулятор (Ctrl+C і запуск знову).

`s` + Enter у вікні емулятора показує поточний стан (пауза, причина,
кількість надрукованих етикеток).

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
a refund, the terminal receipt number for a void. PosAPI / BPOS / Oschad have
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
`ServiceMessage getMerchantList`, `GET_MERCHANTS`, cmd `80`, `merchants`);
PrivatBank keys that response by the merchant's index, the other four carry the
merchant id. Operations run for the first merchant.

| Bank(s) | Protocol | Default port | `kind` |
|---|---|---|---|
| Monobank | SSI ECR JSON (STX/LEN/LRC) | 3000 | `mono_pos` |
| any SSI-firmware unit | SSI ECR JSON | 3000 | `generic_ssi` |
| PrivatBank | PrivatBank JSON (`\x00`-terminated) | 2000 | `privat_pos` |
| Raiffeisen / PUMB | Printec PosAPI (newline JSON) | 8080 | `raif_pos` / `pumb_pos` |
| Bank Pivdenny / Sense (Alfa) | BPOS1 / Light (len-prefixed JSON) | 8888 | `pivdenny_pos` / `sense_pos` |
| Oschadbank | Oschad ECR (STX/ETX JSON) | 7777 | `oschad_pos` |

Each emulator is byte-consistent with its manager adapter
(`src/services/terminals/*.py`); `tests/test_emulator_roundtrip.py` drives the
real adapters against every emulator to keep them in lock-step. The bridge
protocols (PosAPI/BPOS/Oschad) reproduce our best-effort model of those wire
formats — see the `# SPEC:` notes in the adapters.

> **Local only.** Not imported by the manager app, not wired into any route,
> not for production.

## Install & run

```bash
cd barhandler-manager
pip install -r emulator/requirements.txt
python -m emulator                    # menu: pick a bank
python -m emulator --kind raif_pos    # or start straight on one bank
```

Options: `--kind {mono_pos,generic_ssi,privat_pos,raif_pos,pumb_pos,
pivdenny_pos,sense_pos,oschad_pos}`, `--host`, `--port` (override the bank's
default port), `--manager-port` (default 9999), `--merchant-id`,
`--merchant-name`, `--terminal-id` (all three name the **first** merchant).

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
  -d '{"host":"127.0.0.1","port":8080,"kind":"raif_pos","nickname":"Емулятор"}'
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
