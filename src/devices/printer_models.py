"""BH-160 — якою мовою говорить це залізо.

Протокол друку — властивість ПРИСТРОЮ, а не ролі, яку йому призначили.
Доти він дефолтився від ролі (`kind == label → tspl`, решта → `escpos`), і
через це оператор, обравши «чек» на етикетковому принтері, мовчки отримував
ESC/POS: прошивка приймає байти й викидає їх, а ми рапортуємо успіх.

ЗВІДКИ ТАБЛИЦЯ. З набору драйверів самого виробника — `net.xprinter.drv.receipt`
3.13.1, 313 PPD-файлів. Кожен PPD прямо каже, яким фільтром CUPS друкує:
`rastertosnailtspl` (TSPL) або `rastertosnailep` (ESC/POS). Розподіл: 310 → TSPL,
три → ESC/POS, і ці три — родові `XP-58` / `XP-76` / `XP-80`, тобто звичайні
чекові принтери, названі за шириною паперу.

ЧОМУ САМЕ НАЗВА, А НЕ ОПИТУВАННЯ ПРИСТРОЮ. І ESC/POS, і TSPL мають команди
статусу, але прочитати відповідь можна лише там, де є зворотний канал — USB
і мережа. На вінда-спулері його немає взагалі: `Win32Raw` пише й не читає.
А саме спулер — наш штатний шлях на вінді. Назва ж приходить зі СКАНУ, тож
працює на всіх транспортах.

ЧОМУ ЗБІГ ЗА ЯДРОМ НАЗВИ, А НЕ ЗА ПОВНОЮ. Те саме залізо продають під різними
марками: у клієнта принтер зветься `4BARCODE 3B-365B`, і це той самий
Xprinter XP-365B. Спільне в них — ядро моделі `365B`. Тому шукаємо ядро як
окреме слово в назві пристрою.

ЩО РОБИТИ З НЕВІДОМОЮ МОДЕЛЛЮ. Нічого не вигадувати: таблиця — це зріз однієї
версії драйверів, нові моделі зʼявлятимуться. Невідома назва повертає None,
і рішення приймає той, хто кличе: дефолт або оператор. Мовчазної підміни, з
якої почалась ця історія, бути не повинно.
"""

from __future__ import annotations

import re
from typing import Optional

# Ядра моделей, які за PPD виробника говорять TSPL. Токени коротші за чотири
# символи свідомо відкинуті — на трьох символах хибний збіг у довільній назві
# принтера цілком реальний.
TSPL_MODEL_CORES: frozenset[str] = frozenset({
    "230H",
    "233B",
    "233H",
    "233Q",
    "235B",
    "235H",
    "235Q",
    "236B",
    "236H",
    "236Q",
    "237B",
    "237H",
    "237Q",
    "239B",
    "239H",
    "239Q",
    "243B",
    "245B",
    "246B",
    "250B",
    "251B",
    "252B",
    "253B",
    "253Q",
    "256B",
    "256Q",
    "257B",
    "257Q",
    "258B",
    "258Q",
    "259B",
    "259Q",
    "263B",
    "273B",
    "283B",
    "300B",
    "303B",
    "305B",
    "310B",
    "310BM",
    "318B",
    "318BM",
    "320B",
    "323B",
    "325B",
    "330B",
    "330BM",
    "338B",
    "338BM",
    "350B",
    "350BM",
    "356B",
    "356BM",
    "358B",
    "358BM",
    "360B",
    "363B",
    "365B",
    "367B",
    "370B",
    "370BM",
    "378B",
    "378BM",
    "410B",
    "420B",
    "430B",
    "450B",
    "450E",
    "460B",
    "460E",
    "470B",
    "470E",
    "480B",
    "490B",
    "D31201B",
    "D31202B",
    "D3501E",
    "D3601B",
    "D3602B",
    "D3603B",
    "D3604B",
    "D361B",
    "D361E",
    "D362B",
    "D362E",
    "D363B",
    "D363E",
    "D364B",
    "D364E",
    "D365B",
    "D365E",
    "D41001E",
    "D41002E",
    "D41003E",
    "D41201B",
    "D41202B",
    "D4601B",
    "D4602B",
    "D4603B",
    "D4604B",
    "D461B",
    "D461E",
    "D462B",
    "D462E",
    "D463B",
    "D463E",
    "D464B",
    "D464E",
    "D465B",
    "D465E",
    "D8401E",
    "D8402E",
    "D8403E",
    "D841B",
    "D841E",
    "D8501B",
    "D8502B",
    "D8503B",
    "DT108A",
    "DT108B",
    "DT108C",
    "DT325B",
    "DT326B",
    "DT424B",
    "DT425B",
    "DT426B",
    "DT427B",
    "DT433B",
    "DT434B",
    "DT435B",
    "G480B",
    "H400A",
    "H400B",
    "H400E",
    "H500A",
    "H500B",
    "H500BC",
    "H500E",
    "H500EC",
    "P201G",
    "P223B",
    "P224B",
    "P225B",
    "P322B",
    "P323A",
    "P323B",
    "P324B",
    "P3301B",
    "P3301E",
    "P3302B",
    "P3302E",
    "P3303B",
    "P332B",
    "P333B",
    "P3401B",
    "P423B",
    "P424B",
    "P4401B",
    "P4401E",
    "P4402B",
    "P4403B",
    "P441B",
    "P8101B",
    "P8101E",
    "P8102B",
    "P8102E",
    "P8103B",
    "P8103E",
    "P81B",
    "P81E",
    "P82B",
    "P82E",
    "P83B",
    "P83E",
    "Q301F",
    "Q302F",
    "Q303F",
    "Q304F",
    "Q305F",
    "Q361U",
    "Q362U",
    "Q363U",
    "Q364U",
    "Q365U",
    "Q371U",
    "Q372U",
    "Q373U",
    "Q374U",
    "Q375U",
    "T201F",
    "T201FD",
    "T201U",
    "T201UA",
    "T201UD",
    "T202F",
    "T202FD",
    "T202U",
    "T202UA",
    "T202UD",
    "T203U",
    "T203UA",
    "T271F",
    "T271FD",
    "T271U",
    "T271UA",
    "T271UD",
    "T272F",
    "T272FD",
    "T272U",
    "T272UA",
    "T272UD",
    "T273F",
    "T273U",
    "T301F",
    "T302F",
    "T303F",
    "T304F",
    "T305F",
    "T361U",
    "T362U",
    "T363U",
    "T364U",
    "T365U",
    "T371U",
    "T372U",
    "T373U",
    "T374U",
    "T375U",
    "T41001E",
    "T41002E",
    "T41003E",
    "T41201B",
    "T41202B",
    "T41203B",
    "T4401E",
    "T4402E",
    "T4403E",
    "T4501B",
    "T4501E",
    "T4502B",
    "T4502E",
    "T4503B",
    "T4503E",
    "T451B",
    "T451E",
    "T451EKM",
    "T452E",
    "T459B",
    "T459E",
    "T4601B",
    "T4601E",
    "T4602B",
    "T4602E",
    "T4603B",
    "T4603E",
    "T469E",
    "T4801B",
    "T4801E",
    "T4802B",
    "T4802E",
    "T4803B",
    "T4803E",
    "T8101B",
    "T8101E",
    "T8102B",
    "T8102E",
    "T8103B",
    "T8103E",
    "T81B",
    "T81E",
    "T82B",
    "T82E",
    "T83B",
    "T83E",
    "T8401E",
    "T8402E",
    "T8403E",
    "T8501B",
    "T8502B",
    "T8503B",
    "TT325B",
    "TT335B",
    "TT336B",
    "TT424B",
    "TT425B",
    "TT426B",
    "TT427B",
    "TT428B",
    "TT429B",
    "TT433B",
    "TT434B",
    "TT435B",
    "TT436B",
    "TT437B",
    "TT452B",
})

_TOKEN_RE = re.compile(r"[A-Z0-9]+")

# Ідентифікатори USB у будь-якому написанні, які треба викинути ДО розбору
# назви на токени.
#
# ЧОМУ. PID — це чотири шістнадцяткові цифри, і більшість ядер у таблиці теж
# виглядають як чотири символи з [0-9A-F] (`410B`, `330B`, `246B`…). Тобто
# звичайний ESC/POS-принтер на чипі STMicro міг «упізнатись» як TSPL через
# власний PID — і перестати різати чеки, друкуючи сміття.
#
# Перша редакція вирізала лише форму `0483:410B`, і друге коло ревʼю показало,
# що цього мало: Windows Device Manager дає ідентифікатор як
# `USB\VID_0483&PID_410B&REV_0100`, а такий рядок цілком може потрапити в
# поле назви при ручній реєстрації — саме в тому випадку «скан не бачить
# принтер», заради якого ручна реєстрація й існує. Тому ловимо всі три
# написання: з двокрапкою, з дефісом і з префіксами VID_/PID_.
_USB_ID_RE = re.compile(
    r"(?:\bVID[_-]?[0-9A-F]{4}\b)"      # VID_0483
    r"|(?:\bPID[_-]?[0-9A-F]{4}\b)"     # PID_410B
    r"|(?:\bREV[_-]?[0-9A-F]{4}\b)"     # REV_0100 — той самий ризик
    r"|(?:\b[0-9A-F]{4}[:\-][0-9A-F]{4}\b)",  # 0483:410B, 0483-410B
)


# Zebra label printers. The Windows ZDesigner driver names its language:
# "ZDesigner LP 2824 Plus (ZPL)" / "ZDesigner LP 2844 (EPL)".
_EPL_WORD_RE = re.compile(r"\bEPL2?\b")
_ZPL_WORD_RE = re.compile(r"\bZPL(?:\s?II)?\b")
# The older LP/TLP 2824 and 2844 without "Plus" speak EPL2 only.
_EPL_ONLY_MODEL_RE = re.compile(r"\bT?LP\s?-?28[24]4\b")
# Real Zebra naming only: the brand ("Zebra Technologies" USB manufacturer,
# "ZTC ..." USB product, "ZDesigner ..." Windows driver) or the ZebraNet
# default host name "ZBR<digits>". A bare model family such as "GT800" or
# "ZD220" is not enough: other vendors reuse those letters.
_ZEBRA_RE = re.compile(r"\b(?:ZEBRA|ZDESIGNER|ZTC)\b|\bZBR[0-9A-F]{4,}\b")


def _names(*names: Optional[str]) -> str:
    return " ".join(n for n in names if n).upper()


def looks_like_zebra(*names: Optional[str]) -> bool:
    """The device or driver name says Zebra (brand, ZebraNet host name, or an
    LP/TLP 2824 / 2844 model)."""
    text = _names(*names)
    return bool(_ZEBRA_RE.search(text) or _EPL_ONLY_MODEL_RE.search(text))


def named_zebra_language(*names: Optional[str]) -> Optional[str]:
    """The language a Zebra name states outright: an "(EPL)" / "(ZPL)" driver
    name, or an LP/TLP 2824 / 2844 without "Plus" (EPL2 only). None when
    the name leaves it open or is not a Zebra name."""
    text = _names(*names)
    if not looks_like_zebra(text):
        return None
    if _EPL_WORD_RE.search(text):
        return "epl"
    if _ZPL_WORD_RE.search(text):
        return "zpl"
    if _EPL_ONLY_MODEL_RE.search(text) and "PLUS" not in text:
        return "epl"
    return None


def zebra_language_for(*names: Optional[str]) -> Optional[str]:
    """`"zpl"` / `"epl"` for a printer whose name says Zebra; None otherwise.

    A language stated in the name wins; any other Zebra name means ZPL
    (the "Plus" models switch between ZPL and EPL2 on their own, so ZPL is
    safe there).
    """
    if not looks_like_zebra(*names):
        return None
    return named_zebra_language(*names) or "zpl"


def tspl_model_named(label: Optional[str]) -> bool:
    """The device name carries a TSPL model core from the vendor table."""
    if not label:
        return False
    tokens = _TOKEN_RE.findall(_USB_ID_RE.sub(" ", label.upper()))
    return any(token in TSPL_MODEL_CORES for token in tokens)


def protocol_for_model(
    label: Optional[str], driver_name: Optional[str] = None,
) -> Optional[str]:
    """`"4BARCODE 3B-365B"` → `"tspl"`. None, якщо модель невідома.

    None означає саме «не знаю», а не «ESC/POS»: викликач мусить свідомо
    обрати дефолт, а не отримати його непомітно.

    The TSPL model table goes first; then a Zebra name (device or Windows
    driver) answers "zpl" / "epl": the driver name is the only language hint
    a write-only spooler gives.
    """
    if tspl_model_named(label):
        return "tspl"
    zebra = zebra_language_for(label, driver_name)
    if zebra is not None:
        return zebra
    # Свідомо БЕЗ зворотного списку «а це точно ESC/POS». Три родові чекові
    # моделі того набору (XP-58 / XP-76 / XP-80) нічого б не додали: ESC/POS
    # і так є дефолтом, а перелічувати те, що й так дефолт, означає плодити
    # другий список, який розійдеться з першим.
    return None
