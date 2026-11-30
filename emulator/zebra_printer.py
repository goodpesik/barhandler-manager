"""Zebra LP 2824 Plus emulator (ZPL II + EPL2) — the device side of the wire.

Listens on a raw TCP port (RAW/9100) like a networked Zebra desktop label
printer and behaves like an LP 2824 Plus: 203 dpi (8 dots/mm), 448 dots
maximum print width, ZPL II and EPL2 co-resident with automatic language
detection per job. Every printed label is rendered to a timestamped PNG in
an output folder.

    python -m emulator.zebra_printer                      # 127.0.0.1:9100, ./zebra-labels
    python emulator/zebra_printer.py --host 0.0.0.0 --out C:\\labels

The file is self-contained (stdlib + Pillow only) so it can be copied to a
Windows PC and run on its own.

Language detection (per job, like the firmware):
  * first meaningful byte `^` or `~`                     -> ZPL II
  * first line is a known EPL2 command (`N`, `q320`, ...) -> EPL2
  * TSPL (`SIZE 40 mm, 25 mm`, `BITMAP`, ...) or garbage  -> the printer
    goes PAUSED: nothing is rendered, `~HS` reports the pause flag, and only
    the Feed button (Enter in the console) or ZPL `~PS` resumes it. This is
    what a real LP 2824 Plus does with a TSPL job.

Graphics polarity:
  * ZPL `^GF` / `~DG`: bit 1 = black dot (inverse of PIL "1" packing).
  * EPL2 `GW`: bit 0 = black dot (PIL "1" packing verbatim). The EPL guide
    does not state the polarity; this follows EPL driver behaviour and must
    be confirmed on the first real print.

Status replies: ZPL `~HS` (three STX/ETX strings), `~HI` (identity), EPL2
`UQ` (configuration lines). Control bytes before a job (for example the
ESC/POS `DLE EOT` pre-flight query) are skipped without a reply, as a real
Zebra does.

Local test tool only. Not imported by the manager app.
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import logging
import os
import re
import socketserver
import sys
import threading
import zlib
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("emulator.zebra")

DOTS_PER_MM = 8
MAX_WIDTH_DOTS = 448            # LP 2824 Plus: 56 mm print head
MAX_LENGTH_DOTS = 7928          # 991 mm
DEFAULT_LENGTH_DOTS = 200       # 25 mm, used when the job sets no length
MODEL = "LP2824 Plus"
FIRMWARE = "V61.17.17Z"

STX, ETX = b"\x02", b"\x03"

# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

_TSPL_KEYWORDS = {
    "SIZE", "GAP", "BLINE", "DIRECTION", "CLS", "BITMAP", "PRINT", "TEXT",
    "BARCODE", "DENSITY", "SPEED", "REFERENCE", "CODEPAGE", "OFFSET",
    "SHIFT", "SET", "HOME", "FEED", "BOX", "BAR", "QRCODE", "SOUND", "CUT",
    "LIMITFEED", "SELFTEST", "INITIALPRINTER", "EOP", "PUTBMP", "ERASE",
}

_EPL_LINE = re.compile(
    rb"^(N|M|ZT|ZB|UQ|US|UN|UE|UI|UP|U|JF|JB|JC|xa|X|"
    rb"O[A-Za-z,0-9]*|q\d+|Q\d+(,.*)?|GW\d+,.*|GG\d+,.*|GK\".*|GI|"
    rb"A\d+,.*|B\d+,.*|b\d+,.*|P\d+(,\d+)?|PA\d+(,\d+)?|I8,.*|"
    rb"R\d+,\d+|D\d+|S\d+|LO\d+,.*|LE\d+,.*|LW\d+,.*|LS\d+,.*|X\d+,.*|"
    rb"r[YN]|W[YN]|oR.*|oH.*|FK.*|FE|FI.*|FR.*|\^ee|\^@|\^default)$"
)


def _skip_noise(data: bytes) -> int:
    """Index of the first byte that is not whitespace or a control byte."""
    i = 0
    while i < len(data) and data[i] <= 0x20:
        i += 1
    return i


def classify_epl_line(line: bytes) -> str:
    """Language of one command line: "tspl", "epl" or "unknown"."""
    text = line.strip()
    first_word = text.split(b" ", 1)[0].split(b"\t", 1)[0].upper()
    if first_word.decode("ascii", "replace") in _TSPL_KEYWORDS:
        return "tspl"
    if _EPL_LINE.match(text):
        return "epl"
    return "unknown"


def detect_language(data: bytes, *, final: bool = True) -> str:
    """Language of the job starting at ``data``.

    Returns "zpl", "epl", "tspl", "unknown", or "" when nothing meaningful
    has arrived yet (or, with ``final=False``, the first line is incomplete).
    """
    start = _skip_noise(data)
    if start >= len(data):
        return ""
    if data[start] in b"^~":
        return "zpl"
    end = data.find(b"\n", start)
    if end == -1:
        if not final:
            return ""
        end = len(data)
    return classify_epl_line(data[start:end])


# ---------------------------------------------------------------------------
# Graphics decoding
# ---------------------------------------------------------------------------


def _bits_black_one(raw: bytes, bytes_per_row: int, rows: int) -> Image.Image:
    """Bytes where bit 1 = black -> PIL "1" image (PIL: 1 = white)."""
    inverted = bytes(b ^ 0xFF for b in raw)
    return Image.frombytes("1", (bytes_per_row * 8, rows), inverted)


def _zpl_counts() -> dict[str, int]:
    counts = {chr(ord("G") + i): i + 1 for i in range(19)}           # G..Y = 1..19
    counts.update({chr(ord("g") + i): (i + 1) * 20 for i in range(20)})  # g..z = 20..400
    return counts


_ZPL_REPEAT = _zpl_counts()
_HEX = set("0123456789ABCDEFabcdef")


def decode_zpl_hex(data: str, bytes_per_row: int) -> bytes:
    """Expand ZPL ASCII-hex graphic data, including the ZPL compression
    scheme (G-Y/g-z repeat counts, `,` = rest of row 0, `!` = rest of row
    1, `:` = repeat previous row) and `:Z64:` / `:B64:` encodings."""
    if data.startswith(":Z64:") or data.startswith(":B64:"):
        body = data[5:].split(":", 1)[0]
        raw = base64.b64decode(body)
        return zlib.decompress(raw) if data.startswith(":Z64:") else raw
    row_chars = bytes_per_row * 2
    rows: list[str] = []
    row: list[str] = []
    count = 0
    for ch in data:
        if ch in _ZPL_REPEAT:
            count += _ZPL_REPEAT[ch]
        elif ch in _HEX:
            row.append(ch * max(count, 1))
            count = 0
        elif ch in ",!":
            filled = "".join(row)
            rows.append(filled + ("0" if ch == "," else "F") * (row_chars - len(filled)))
            row = []
            count = 0
            continue
        elif ch == ":":
            rows.append(rows[-1] if rows else "0" * row_chars)
            row = []
            count = 0
            continue
        else:
            continue
        filled = "".join(row)
        while len(filled) >= row_chars:
            rows.append(filled[:row_chars])
            filled = filled[row_chars:]
        row = [filled] if filled else []
    if row:
        filled = "".join(row)
        rows.append(filled + "0" * (row_chars - len(filled)))
    return bytes.fromhex("".join(rows))


def decode_zpl_graphic(fmt: str, bytes_per_row: int, data: bytes) -> Image.Image:
    """`^GF` / `~DG` data -> image. ``fmt`` is "A" (hex) or "B" (binary)."""
    if bytes_per_row <= 0:
        raise ValueError("bytes per row must be positive")
    if fmt.upper() == "B":
        raw = bytes(data)
    else:
        raw = decode_zpl_hex(data.decode("ascii", "replace").strip(), bytes_per_row)
    rows = len(raw) // bytes_per_row
    return _bits_black_one(raw[: rows * bytes_per_row], bytes_per_row, rows)


def decode_epl_gw(bytes_per_row: int, rows: int, data: bytes) -> Image.Image:
    """EPL2 `GW` data -> image. Bit 0 = black, i.e. PIL "1" bytes verbatim."""
    return Image.frombytes("1", (bytes_per_row * 8, rows), bytes(data))


# ---------------------------------------------------------------------------
# Barcodes (drawn as real symbols, not placeholders)
# ---------------------------------------------------------------------------

_EAN_L = ["0001101", "0011001", "0010011", "0111101", "0100011",
          "0110001", "0101111", "0111011", "0110111", "0001011"]
_EAN_R = ["".join("1" if c == "0" else "0" for c in code) for code in _EAN_L]
_EAN_G = [code[::-1] for code in _EAN_R]
_EAN_PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG",
               "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def ean13_check_digit(digits12: str) -> int:
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(digits12))
    return (10 - total % 10) % 10


def ean13_modules(data: str) -> tuple[str, str]:
    """Module string ("1" = bar) and the 13-digit text for EAN-13 data."""
    digits = "".join(c for c in data if c.isdigit())[:12].ljust(12, "0")
    digits += str(ean13_check_digit(digits))
    parity = _EAN_PARITY[int(digits[0])]
    left = "".join((_EAN_L if p == "L" else _EAN_G)[int(d)] for p, d in zip(parity, digits[1:7]))
    right = "".join(_EAN_R[int(d)] for d in digits[7:])
    return "101" + left + "01010" + right + "101", digits


_C128 = (
    "212222 222122 222221 121223 121322 131222 122213 122312 132212 221213 "
    "221312 231212 112232 122132 122231 113222 123122 123221 223211 221132 "
    "221231 213212 223112 312131 311222 321122 321221 312212 322112 322211 "
    "212123 212321 232121 111323 131123 131321 112313 132113 132311 211313 "
    "231113 231311 112133 112331 132131 113123 113321 133121 313121 211331 "
    "231131 213113 213311 213131 311123 311321 331121 312113 312311 332111 "
    "314111 221411 431111 111224 111422 121124 121421 141122 141221 112214 "
    "112412 122114 122411 142112 142211 241211 221114 413111 241112 134111 "
    "111242 121142 121241 114212 124112 124211 411212 421112 421211 212141 "
    "214121 412121 111143 111341 131141 114113 114311 411113 411311 113141 "
    "114131 311141 411131 211412 211214 211232 2331112"
).split()


def code128_modules(data: str) -> str:
    """Module string for Code 128: subset C for an even run of digits,
    otherwise subset B. ZPL `>x` invocation pairs are dropped."""
    text = re.sub(r">[0-9:;<=>]", "", data)
    if len(text) >= 4 and len(text) % 2 == 0 and text.isdigit():
        values = [105] + [int(text[i:i + 2]) for i in range(0, len(text), 2)]
    else:
        values = [104] + [ord(c) - 32 for c in text if 32 <= ord(c) <= 127]
    checksum = (values[0] + sum(v * i for i, v in enumerate(values[1:], start=1))) % 103
    values += [checksum, 106]
    modules = []
    for v in values:
        for i, width in enumerate(_C128[v]):
            modules.append(("1" if i % 2 == 0 else "0") * int(width))
    return "".join(modules)


# ---------------------------------------------------------------------------
# Label canvas
# ---------------------------------------------------------------------------

_FONT_CANDIDATES = [
    str(Path(__file__).resolve().parent.parent / "src" / "assets" / "fonts" / "NotoSansMono-Regular.ttf"),
    "arial.ttf",
    "DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]


def _font(size: int) -> ImageFont.ImageFont:
    size = max(6, int(size))
    for candidate in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


class Label:
    """One label being composed: an "L" canvas, white = 255."""

    def __init__(self) -> None:
        self.width: Optional[int] = None
        self.length: Optional[int] = None
        self.home = (0, 0)
        self.inverted = False
        self.canvas = Image.new("L", (MAX_WIDTH_DOTS, MAX_LENGTH_DOTS), 255)
        self.bottom = 0

    def _origin(self, x: int, y: int) -> tuple[int, int]:
        return x + self.home[0], y + self.home[1]

    def paste_bitmap(self, x: int, y: int, img: Image.Image) -> None:
        x, y = self._origin(x, y)
        mask = Image.eval(img.convert("L"), lambda v: 255 - v)  # black -> opaque
        self.canvas.paste(0, (x, y), mask)
        self.bottom = max(self.bottom, y + img.height)

    def box(self, x: int, y: int, w: int, h: int, thickness: int) -> None:
        x, y = self._origin(x, y)
        w, h = max(w, thickness, 1), max(h, thickness, 1)
        draw = ImageDraw.Draw(self.canvas)
        if thickness * 2 >= min(w, h):
            draw.rectangle([x, y, x + w - 1, y + h - 1], fill=0)
        else:
            draw.rectangle([x, y, x + w - 1, y + h - 1], outline=0, width=thickness)
        self.bottom = max(self.bottom, y + h)

    def text(self, x: int, y: int, text: str, height: int, rotation: str = "N") -> None:
        font = _font(height)
        left, top, right, bottom = font.getbbox(text or " ")
        tile = Image.new("L", (max(1, right), max(1, bottom)), 255)
        ImageDraw.Draw(tile).text((0, 0), text, font=font, fill=0)
        angle = {"R": 270, "I": 180, "B": 90}.get(rotation.upper(), 0)
        if angle:
            tile = tile.rotate(angle, expand=True, fillcolor=255)
        self.paste_bitmap(x, y, tile.point(lambda v: 255 if v > 128 else 0).convert("1"))

    def barcode(self, x: int, y: int, modules: str, module_w: int, height: int,
                caption: Optional[str]) -> None:
        module_w = max(1, module_w)
        bar_img = Image.new("1", (len(modules) * module_w, max(1, height)), 1)
        draw = ImageDraw.Draw(bar_img)
        for i, m in enumerate(modules):
            if m == "1":
                draw.rectangle([i * module_w, 0, (i + 1) * module_w - 1, height - 1], fill=0)
        self.paste_bitmap(x, y, bar_img)
        if caption:
            size = max(10, module_w * 9)
            text_w = _font(size).getbbox(caption)[2]
            self.text(x + max(0, (bar_img.width - text_w) // 2), y + height + 2, caption, size)

    def render(self) -> Image.Image:
        width = min(self.width or MAX_WIDTH_DOTS, MAX_WIDTH_DOTS)
        length = self.length or max(self.bottom, DEFAULT_LENGTH_DOTS)
        img = self.canvas.crop((0, 0, width, min(length, MAX_LENGTH_DOTS)))
        if self.inverted:
            img = img.rotate(180)
        return img.point(lambda v: 255 if v > 128 else 0).convert("1")


# ---------------------------------------------------------------------------
# Shared printer state (pause flag, settings) — one per emulated printer
# ---------------------------------------------------------------------------


class PrinterState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.paused = False
        self.pause_reason = ""
        self.label_length = DEFAULT_LENGTH_DOTS
        self.label_width = MAX_WIDTH_DOTS
        self.printed = 0

    def pause(self, reason: str) -> None:
        with self._lock:
            self.paused = True
            self.pause_reason = reason
        log.warning("PAUSED: %s (press Enter in the console = Feed button, or send ~PS)", reason)

    def resume(self, source: str) -> None:
        with self._lock:
            was = self.paused
            self.paused = False
            self.pause_reason = ""
        if was:
            log.info("resumed by %s", source)


def host_status(state: PrinterState) -> bytes:
    """ZPL `~HS` reply: three `<STX>...<ETX><CR><LF>` strings.

    String 1: comm settings, paper out, PAUSE, label length, formats in
    buffer, buffer full, diag mode, partial format, unused, RAM corrupt,
    under temp, over temp. String 2: function settings, unused, head up,
    ribbon out, thermal transfer, print mode, width mode, label waiting,
    labels remaining, format while printing, graphics stored. String 3:
    password, static RAM installed.
    """
    paused = "1" if state.paused else "0"
    s1 = f"030,0,{paused},{state.label_length:04d},000,0,0,0,000,0,0,0"
    s2 = "001,0,0,0,0,2,4,0,00000000,1,000"
    s3 = "1234,0"
    return b"".join(STX + s.encode("ascii") + ETX + b"\r\n" for s in (s1, s2, s3))


def host_identification() -> bytes:
    """ZPL `~HI` reply: model, firmware, dots/mm, memory."""
    return STX + f"{MODEL},{FIRMWARE},{DOTS_PER_MM},8176KB".encode("ascii") + ETX + b"\r\n"


def epl_config(state: PrinterState, codepage: str) -> bytes:
    """EPL2 `UQ` reply (configuration lines)."""
    lines = [
        f"{MODEL}     {FIRMWARE}",
        "S4 D10 R0,000 ZT UN",
        f"I8,{codepage},001 rY JF WY",
        f"q{state.label_width} Q{state.label_length},18",
        "Option:D,Ff",
        "oEv,w,x,y,z",
        "Emem:239K,0239K avl",
        "Gmem:000K,0239K avl",
        "Fmem:000.0K,060.9K avl",
    ]
    if state.paused:
        lines.append("Paused")
    return "".join(line + "\r\n" for line in lines).encode("ascii")


# ---------------------------------------------------------------------------
# Stream interpreter (one per connection)
# ---------------------------------------------------------------------------

_ZPL_IMMEDIATE = {"HS", "HI", "PS", "JA", "HM", "HD", "HB", "JC", "WC"}
_ZPL_CHARSETS = {"28": "utf-8", "33": "cp1251", "27": "cp1252", "0": "cp437"}
_EPL_CODEPAGES = {"C": "cp1251", "10": "cp866", "9": "cp855", "0": "cp437", "1": "cp850"}
_EPL_FONTS = {"1": 12, "2": 16, "3": 20, "4": 24, "5": 48}   # height in dots @203 dpi
_ZPL_BITMAP_FONTS = {"A": 9, "B": 11, "C": 18, "D": 18, "E": 28, "F": 26, "G": 60, "H": 21}


def _ints(params: list[str], defaults: list[int]) -> list[int]:
    out = []
    for i, default in enumerate(defaults):
        try:
            out.append(int(params[i].strip()) if i < len(params) and params[i].strip() else default)
        except ValueError:
            out.append(default)
    return out


class ZebraInterpreter:
    """Parse a byte stream the way an LP 2824 Plus does.

    ``feed(data)`` returns the bytes to write back (status replies). Each
    finished label fires ``on_label(image, language, copies)``.
    """

    def __init__(self, state: PrinterState,
                 on_label: Callable[[Image.Image, str, int], None]) -> None:
        self.state = state
        self._on_label = on_label
        self._buf = bytearray()
        self._mode = "idle"            # idle | zpl | epl | paused
        self._label: Optional[Label] = None
        self._graphics: dict[str, Image.Image] = {}
        self._default_font_h = 18
        self._by = (2, 3.0, 10)        # ^BY module width, ratio, height
        self._copies = 1
        self._reset_zpl_field()
        self._charset = "cp1252"
        self._epl_codepage = "0"

    # -- public ------------------------------------------------------------

    def feed(self, data: bytes) -> bytes:
        self._buf += data
        resp = bytearray()
        while True:
            if self.state.paused:
                self._mode = "paused"
            elif self._mode == "paused":
                # Feed pressed (or ~PS on another connection): an open
                # connection resumes too, as on the printer.
                self._mode = "idle"
            if self._mode == "paused":
                if not self._paused_step(resp):
                    break
            elif self._mode == "idle":
                if not self._idle_step():
                    break
            elif self._mode == "zpl":
                if not self._zpl_step(resp, final=False):
                    break
            elif not self._epl_step(resp):
                break
        return bytes(resp)

    def close(self) -> bytes:
        """Connection ended: process a trailing command without terminator;
        a label never closed by `^XZ` / `P` is not printed (as on the printer)."""
        resp = bytearray()
        if self._mode == "zpl" and self._buf:
            while self._buf and self._mode == "zpl" and self._zpl_step(resp, final=True):
                pass
        elif self._mode == "epl" and self._buf.strip():
            self._buf += b"\n"
            resp += self.feed(b"")
        elif self._mode == "idle" and self._buf.strip():
            lang = detect_language(bytes(self._buf), final=True)
            if lang in ("tspl", "unknown"):
                self._pause_on(lang, bytes(self._buf))
        if self._label is not None:
            log.warning("connection closed inside an unfinished %s label; nothing printed", self._mode)
        self._label = None
        return bytes(resp)

    # -- idle / paused -----------------------------------------------------

    def _idle_step(self) -> bool:
        start = _skip_noise(self._buf)
        if start:
            del self._buf[:start]
        if not self._buf:
            return False
        lang = detect_language(bytes(self._buf), final=len(self._buf) > 4096)
        if lang == "":
            return False
        if lang == "zpl":
            self._mode = "zpl"
        elif lang == "epl":
            self._mode = "epl"
            self._label = None
        else:
            self._pause_on(lang, bytes(self._buf))
        return True

    def _pause_on(self, lang: str, data: bytes) -> None:
        first = data[_skip_noise(data):].split(b"\n", 1)[0][:60]
        name = "TSPL job" if lang == "tspl" else "unrecognised data"
        self.state.pause(f"{name}, first line {first!r}")
        self._mode = "paused"

    def _paused_step(self, resp: bytearray) -> bool:
        """While paused, only the immediate commands ~HS / ~HI / ~PS / ~JA are
        honoured; everything else is discarded unprinted."""
        tokens = (b"~HS", b"~HI", b"~PS", b"~JA")
        hits = [(self._buf.find(t), t) for t in tokens]
        hits = [(i, t) for i, t in hits if i != -1]
        if not hits:
            keep = 2 if len(self._buf) > 2 else len(self._buf)
            dropped = len(self._buf) - keep
            if dropped:
                log.info("paused: discarded %d bytes", dropped)
            del self._buf[: len(self._buf) - keep]
            return False
        index, token = min(hits)
        del self._buf[: index + len(token)]
        if token == b"~HS":
            resp += host_status(self.state)
            log.info("~HS answered (paused=1)")
        elif token == b"~HI":
            resp += host_identification()
            log.info("~HI answered")
        else:
            self.state.resume(token.decode())
            self._mode = "idle"
            if token == b"~JA":
                self._buf.clear()
        return True

    # -- ZPL ---------------------------------------------------------------

    def _reset_zpl_field(self) -> None:
        self._fo = (0, 0)
        self._fo_baseline = False
        self._font_h = self._default_font_h
        self._font_rot = "N"
        self._barcode: Optional[tuple] = None
        self._fh = False
        self._fd: Optional[bytes] = None

    def _zpl_step(self, resp: bytearray, *, final: bool) -> bool:
        start = _skip_noise(self._buf)
        if start:
            del self._buf[:start]
        if not self._buf:
            return False
        if self._buf[0] not in b"^~":
            nxt = min([i for i in (self._buf.find(b"^"), self._buf.find(b"~")) if i != -1] or [-1])
            if nxt == -1:
                if final:
                    self._buf.clear()
                return False
            log.info("ZPL: skipped %d stray bytes", nxt)
            del self._buf[:nxt]
        if len(self._buf) < 3:
            return False
        prefix = chr(self._buf[0])
        name = self._buf[1:3].decode("ascii", "replace").upper()
        if prefix == "^" and name == "XZ":
            del self._buf[:3]
            self._zpl_end_format()
            return True
        if prefix == "^" and name == "GF":
            return self._zpl_graphic_field(final)
        if prefix == "~" and name == "DG":
            return self._zpl_download_graphic(final)
        if prefix == "~" and name in _ZPL_IMMEDIATE:
            # host queries act at once: the sender waits for the reply
            del self._buf[:3]
            self._zpl_command(prefix + name, b"", resp)
            if self._label is None:
                self._mode = "idle"
            return True
        is_font = prefix == "^" and name[0] == "A" and name != "A@"
        body_start = 2 if is_font else 3   # ^A carries the font letter in its name
        end = self._next_command(body_start, until_fs=(name == "FD"))
        if end == -1:
            if not final:
                return False
            end = len(self._buf)
        params_raw = bytes(self._buf[body_start:end])
        del self._buf[:end]
        if is_font:
            self._zpl_font(params_raw.decode("ascii", "replace"))
            return True
        self._zpl_command(prefix + name, params_raw, resp)
        return True

    def _next_command(self, offset: int, *, until_fs: bool) -> int:
        if until_fs:
            # field data runs to the next caret (normally ^FS)
            return self._buf.find(b"^", offset)
        hits = [i for i in (self._buf.find(b"^", offset), self._buf.find(b"~", offset)) if i != -1]
        return min(hits) if hits else -1

    def _ensure_label(self) -> Label:
        if self._label is None:
            self._label = Label()
        return self._label

    def _zpl_command(self, cmd: str, raw: bytes, resp: bytearray) -> None:
        params = raw.decode("ascii", "replace").replace("\r", "").replace("\n", "").split(",")
        if cmd == "^XA":
            self._label = Label()
            self._reset_zpl_field()
            log.info("ZPL: start of format")
        elif cmd == "~HS":
            resp += host_status(self.state)
            log.info("~HS answered (paused=%d)", int(self.state.paused))
        elif cmd == "~HI":
            resp += host_identification()
            log.info("~HI answered")
        elif cmd == "~PS":
            self.state.resume("~PS")
        elif cmd == "~JA":
            log.info("~JA: cancel all")
            self._label = None
        elif cmd == "^PW":
            self._ensure_label().width = _ints(params, [MAX_WIDTH_DOTS])[0]
            self.state.label_width = self._label.width
        elif cmd == "^LL":
            self._ensure_label().length = _ints(params, [DEFAULT_LENGTH_DOTS])[0]
            self.state.label_length = self._label.length
        elif cmd == "^LH":
            self._ensure_label().home = tuple(_ints(params, [0, 0]))
        elif cmd == "^PO":
            self._ensure_label().inverted = params[0].strip().upper() == "I"
        elif cmd in ("^FO", "^FT"):
            self._fo = tuple(_ints(params, [0, 0]))
            self._fo_baseline = cmd == "^FT"
        elif cmd == "^CF":
            font = params[0].strip()[:1].upper() or "0"
            h = _ints(params[1:], [_ZPL_BITMAP_FONTS.get(font, 18)])[0]
            self._default_font_h = self._font_h = h
        elif cmd == "^CI":
            code = params[0].strip()
            self._charset = _ZPL_CHARSETS.get(code, "cp1252")
            log.info("ZPL: ^CI%s -> %s", code, self._charset)
        elif cmd == "^FH":
            self._fh = True
        elif cmd == "^BY":
            w, h = _ints([params[0]] + params[2:3], [2, 10])
            self._by = (w, 3.0, h)
        elif cmd in ("^BE", "^BC"):
            rot = params[0].strip()[:1].upper() or "N"
            h, = _ints(params[1:2], [self._by[2]])
            interp = (params[2].strip().upper() if len(params) > 2 else "Y") or "Y"
            self._barcode = (cmd, rot, h, interp != "N")
        elif cmd == "^FD":
            self._fd = raw
        elif cmd == "^FS":
            self._zpl_field_separator()
        elif cmd == "^GB":
            w, h, t = _ints(params, [1, 1, 1])
            self._ensure_label().box(self._fo[0], self._fo[1], w, h, t)
        elif cmd == "^XG":
            name = params[0].strip()
            img = self._graphics.get(name)
            if img is None:
                log.warning("ZPL: ^XG %s not stored", name)
            else:
                self._ensure_label().paste_bitmap(self._fo[0], self._fo[1], img)
        elif cmd == "^PQ":
            self._copies = _ints(params, [1])[0]
        elif cmd in ("^MN", "^MT", "^MD", "^PR", "^MM", "^LT", "^LS", "^JU", "^FX",
                     "~SD", "^MF", "^JM", "^PM", "^FW", "^FR", "~TA", "~JS", "^XB", "^PF"):
            log.debug("ZPL: %s accepted", cmd)
        else:
            log.info("ZPL: %s not emulated, ignored", cmd)

    def _zpl_font(self, raw: str) -> None:
        # raw = "<font><orientation>,h,w" e.g. "0N,30,30"
        head, _, rest = raw.partition(",")
        font = head[:1].upper() or "0"
        self._font_rot = head[1:2].upper() or "N"
        h, = _ints(rest.split(","), [_ZPL_BITMAP_FONTS.get(font, 18)])
        self._font_h = h

    def _decode_field(self, raw: bytes) -> str:
        if self._fh:
            raw = re.sub(rb"_([0-9A-Fa-f]{2})", lambda m: bytes([int(m.group(1), 16)]), raw)
        return raw.decode(self._charset, "replace")

    def _zpl_field_separator(self) -> None:
        label = self._ensure_label()
        if self._fd is not None:
            text = self._decode_field(self._fd)
            x, y = self._fo
            if self._barcode:
                cmd, _rot, h, interp = self._barcode
                if self._fo_baseline:
                    y -= h
                if cmd == "^BE":
                    modules, digits = ean13_modules(text)
                    label.barcode(x, y, modules, self._by[0], h, digits if interp else None)
                    log.info("ZPL: EAN-13 %s at %d,%d", digits, x, y)
                else:
                    label.barcode(x, y, code128_modules(text), self._by[0], h,
                                  re.sub(r">[0-9:;<=>]", "", text) if interp else None)
                    log.info("ZPL: Code 128 %r at %d,%d", text, x, y)
            else:
                if self._fo_baseline:
                    y -= self._font_h
                label.text(x, y, text, self._font_h, self._font_rot)
                log.info("ZPL: text %r at %d,%d h=%d", text, x, y, self._font_h)
        self._reset_zpl_field()

    def _zpl_graphic_field(self, final: bool) -> bool:
        header = self._header_after(3, commas=4)
        if header is None:
            return False if not final else self._drop_all()
        params, data_start = header
        fmt = params[0].strip().upper() or "A"
        byte_count, _field_count, bpr = _ints(params[1:4], [0, 0, 0])
        if fmt == "B":
            if len(self._buf) < data_start + byte_count:
                return False if not final else self._drop_all()
            data = bytes(self._buf[data_start:data_start + byte_count])
            del self._buf[:data_start + byte_count]
        else:
            end = self._next_command(data_start, until_fs=False)
            if end == -1:
                if not final:
                    return False
                end = len(self._buf)
            data = bytes(self._buf[data_start:end])
            del self._buf[:end]
        try:
            img = decode_zpl_graphic(fmt, bpr, data)
        except (ValueError, zlib.error) as exc:
            log.warning("ZPL: ^GF data not decodable (%s); field skipped", exc)
            return True
        self._ensure_label().paste_bitmap(self._fo[0], self._fo[1], img)
        log.info("ZPL: ^GF%s %dx%d dots at %d,%d", fmt, img.width, img.height, *self._fo)
        return True

    def _zpl_download_graphic(self, final: bool) -> bool:
        header = self._header_after(3, commas=2)
        if header is None:
            return False if not final else self._drop_all()
        params, data_start = header
        end = self._next_command(data_start, until_fs=False)
        if end == -1:
            if not final:
                return False
            end = len(self._buf)
        data = bytes(self._buf[data_start:end])
        del self._buf[:end]
        name = params[0].strip()
        if ":" not in name:
            name = "R:" + name
        _total, bpr = _ints(params[1:3], [0, 0])
        try:
            self._graphics[name] = decode_zpl_graphic("A", bpr, data)
            log.info("ZPL: ~DG stored %s", name)
        except (ValueError, zlib.error) as exc:
            log.warning("ZPL: ~DG %s not decodable (%s)", name, exc)
        return True

    def _header_after(self, offset: int, *, commas: int) -> Optional[tuple[list[str], int]]:
        found = []
        for i in range(offset, len(self._buf)):
            if self._buf[i] == 0x2C:
                found.append(i)
                if len(found) == commas:
                    break
        if len(found) < commas:
            return None
        header = bytes(self._buf[offset:found[-1]]).decode("ascii", "replace")
        return header.split(","), found[-1] + 1

    def _drop_all(self) -> bool:
        log.warning("truncated command at end of connection; dropped")
        self._buf.clear()
        return False

    def _zpl_end_format(self) -> None:
        label = self._label
        self._label = None
        self._mode = "idle"
        copies, self._copies = self._copies, 1
        if label is None:
            return
        self._on_label(label.render(), "ZPL", copies)

    # -- EPL2 --------------------------------------------------------------

    def _epl_step(self, resp: bytearray) -> bool:
        if not self._buf:
            return False
        if self._buf[:3] == b"^XA" or self._buf[:1] == b"~":
            self._mode = "idle"                    # job switched to ZPL
            return True
        if self._buf[:2] == b"GW":
            return self._epl_graphic()
        idx = self._buf.find(b"\n")
        if idx == -1:
            return False
        line = bytes(self._buf[:idx]).rstrip(b"\r")
        del self._buf[:idx + 1]
        self._epl_line(line, resp)
        return True

    def _epl_graphic(self) -> bool:
        header = self._header_after(2, commas=4)
        if header is None:
            return False
        params, data_start = header
        x, y, bpr, rows = _ints(params, [0, 0, 0, 0])
        need = bpr * rows
        if len(self._buf) < data_start + need:
            return False
        data = bytes(self._buf[data_start:data_start + need])
        del self._buf[:data_start + need]
        if self._buf[:2] == b"\r\n":
            del self._buf[:2]
        elif self._buf[:1] == b"\n":
            del self._buf[:1]
        if bpr > 0 and rows > 0:
            img = decode_epl_gw(bpr, rows, data)
            self._ensure_label().paste_bitmap(x, y, img)
            log.info("EPL: GW %dx%d dots at %d,%d", img.width, img.height, x, y)
        return True

    def _epl_text_arg(self, line: str) -> tuple[list[str], str]:
        head, quote, rest = line.partition('"')
        text = rest[:rest.rfind('"')] if quote and '"' in rest else rest
        return head.rstrip(",").split(","), text.replace('\\"', '"')

    def _epl_line(self, line: bytes, resp: bytearray) -> None:
        text = line.decode(_EPL_CODEPAGES.get(self._epl_codepage, "cp437"), "replace").strip()
        if not text:
            return
        if text == "N":
            self._label = Label()
            log.info("EPL: clear image buffer")
        elif text == "UQ":
            resp += epl_config(self.state, self._epl_codepage)
            log.info("UQ answered")
        elif text[0] == "q" and text[1:].isdigit():
            self._ensure_label().width = int(text[1:])
            self.state.label_width = self._label.width
        elif text[0] == "Q" and text[1:2].isdigit():
            length = _ints(text[1:].split(","), [DEFAULT_LENGTH_DOTS])[0]
            self._ensure_label().length = length
            self.state.label_length = length
        elif text.startswith("I8,"):
            self._epl_codepage = text.split(",")[1].strip()
            log.info("EPL: code page %s", _EPL_CODEPAGES.get(self._epl_codepage, self._epl_codepage))
        elif text in ("ZB", "ZT"):
            self._ensure_label().inverted = text == "ZB"
        elif text[0] == "R" and text[1:2].isdigit():
            self._ensure_label().home = tuple(_ints(text[1:].split(","), [0, 0]))
        elif text[0] == "A" and text[1:2].isdigit():
            params, value = self._epl_text_arg(text[1:])
            x, y, rot, font, hmul, vmul = _ints(params, [0, 0, 0, 1, 1, 1])
            height = _EPL_FONTS.get(str(font), 16) * max(1, vmul)
            self._ensure_label().text(x, y, value, height, "NRIB"[rot % 4])
            log.info("EPL: text %r at %d,%d h=%d", value, x, y, height)
        elif text[0] == "B" and text[1:2].isdigit():
            params, value = self._epl_text_arg(text[1:])
            x, y, _rot = _ints(params, [0, 0, 0])
            kind = params[3].strip() if len(params) > 3 else "1"
            narrow, _wide, height = _ints(params[4:7], [2, 2, 50])
            human = (params[7].strip().upper() if len(params) > 7 else "N") == "B"
            label = self._ensure_label()
            if kind.upper().startswith("E30"):
                modules, digits = ean13_modules(value)
                label.barcode(x, y, modules, narrow, height, digits if human else None)
                log.info("EPL: EAN-13 %s at %d,%d", digits, x, y)
            else:
                label.barcode(x, y, code128_modules(value), narrow, height, value if human else None)
                log.info("EPL: barcode type %s %r drawn as Code 128 at %d,%d", kind, value, x, y)
        elif text.startswith("LO"):
            x, y, w, h = _ints(text[2:].split(","), [0, 0, 1, 1])
            self._ensure_label().box(x, y, w, h, min(w, h))  # solid line
        elif text[0] == "X" and text[1:2].isdigit():
            x, y, t, ex, ey = _ints(text[1:].split(","), [0, 0, 1, 0, 0])
            self._ensure_label().box(x, y, ex - x, ey - y, t)
        elif text[0] == "P" and text[1:2].isdigit():
            copies = _ints(text[1:].split(","), [1])[0]
            label = self._label
            self._label = None
            self._mode = "idle"
            if label is None:
                log.warning("EPL: P with an empty image buffer; nothing printed")
                return
            self._on_label(label.render(), "EPL", copies)
        elif classify_epl_line(line) == "epl":
            log.debug("EPL: %s accepted", text[:20])
        else:
            log.info("EPL: %r not an EPL2 command, ignored", text[:40])


# ---------------------------------------------------------------------------
# Output + TCP server
# ---------------------------------------------------------------------------


class PngSink:
    """Writes each label to ``<out>/<timestamp>_<lang>_<n>.png``."""

    def __init__(self, out_dir: Path, state: PrinterState) -> None:
        self.out_dir = out_dir
        self.state = state
        self._lock = threading.Lock()
        out_dir.mkdir(parents=True, exist_ok=True)

    def __call__(self, img: Image.Image, language: str, copies: int) -> Path:
        with self._lock:
            self.state.printed += 1
            n = self.state.printed
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        path = self.out_dir / f"{stamp}_{language.lower()}_{n:03d}.png"
        img.save(path, format="PNG")
        log.info("PRINTED %s label #%d: %dx%d dots (%.1f x %.1f mm), copies=%d -> %s",
                 language, n, img.width, img.height, img.width / DOTS_PER_MM,
                 img.height / DOTS_PER_MM, copies, path)
        return path


def make_server(host: str, port: int, state: PrinterState,
                on_label: Callable[[Image.Image, str, int], None]) -> socketserver.ThreadingTCPServer:
    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            log.info("connection from %s:%s", *self.client_address[:2])
            interp = ZebraInterpreter(state, on_label)
            try:
                while True:
                    chunk = self.request.recv(65536)
                    if not chunk:
                        break
                    reply = interp.feed(chunk)
                    if reply:
                        self.request.sendall(reply)
                reply = interp.close()
                if reply:
                    self.request.sendall(reply)
            except OSError as exc:
                log.info("connection error: %s", exc)
                interp.close()

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        # On Windows SO_REUSEADDR lets a second process bind the same port.
        allow_reuse_address = os.name != "nt"

    return Server((host, port), Handler)


def _console_loop(state: PrinterState) -> None:
    """Enter = Feed button (clears the pause); `s` + Enter = show status."""
    for line in sys.stdin:
        cmd = line.strip().lower()
        if cmd == "s":
            log.info("status: paused=%s %s printed=%d", state.paused, state.pause_reason, state.printed)
        else:
            if not state.paused:
                log.info("Feed pressed: printer was not paused")
            state.resume("Feed button")


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Zebra LP 2824 Plus emulator (ZPL II + EPL2)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (0.0.0.0 to accept jobs from the LAN)")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--out", default="zebra-labels", help="folder for label PNGs and the log")
    parser.add_argument("--verbose", action="store_true", help="log every accepted command")
    args = parser.parse_args(argv)

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(out_dir / "zebra-emulator.log", encoding="utf-8")],
    )
    state = PrinterState()
    try:
        server = make_server(args.host, args.port, state, PngSink(out_dir, state))
    except OSError as exc:
        log.error("cannot listen on %s:%d (%s); is another emulator running?", args.host, args.port, exc)
        sys.exit(1)
    log.info("Zebra %s emulator listening on %s:%d (RAW, ZPL II + EPL2, 203 dpi, %d dots max)",
             MODEL, args.host, args.port, MAX_WIDTH_DOTS)
    log.info("labels -> %s", out_dir)
    log.info("Enter = Feed button (clears pause), s + Enter = status, Ctrl+C = exit")
    threading.Thread(target=_console_loop, args=(state,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("exit")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
