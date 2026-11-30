"""Zebra LP 2824 Plus emulator: graphics polarity, language detection and
the paused state a TSPL job puts the printer in."""

from __future__ import annotations

from emulator.zebra_printer import (
    PrinterState,
    ZebraInterpreter,
    decode_epl_gw,
    decode_zpl_graphic,
    detect_language,
    host_status,
)

# One row, two bytes: left byte all bits set, right byte all clear.
_ROW = bytes([0xFF, 0x00])


def _pixels(img) -> list[int]:
    return [img.getpixel((x, 0)) for x in (0, 7, 8, 15)]


def test_zpl_graphic_bit_one_is_black_in_hex_and_binary():
    assert _pixels(decode_zpl_graphic("A", 2, b"FF00")) == [0, 0, 255, 255]
    assert _pixels(decode_zpl_graphic("B", 2, _ROW)) == [0, 0, 255, 255]


def test_zpl_hex_compression_expands_rows():
    # "I" = 3 repeats, "," = rest of row zero, ":" = repeat previous row.
    img = decode_zpl_graphic("A", 2, b"IF,:")
    assert img.size == (16, 2)
    assert [img.getpixel((x, 1)) for x in (0, 11, 12)] == [0, 0, 255]


def test_epl_gw_bit_zero_is_black():
    assert _pixels(decode_epl_gw(2, 1, _ROW)) == [255, 255, 0, 0]


def test_language_detection():
    assert detect_language(b"\x10\x04\x01^XA^FO0,0^XZ") == "zpl"
    assert detect_language(b"~HS") == "zpl"
    assert detect_language(b"\nN\nq320\nQ200,18\nP1\n") == "epl"
    assert detect_language(b"SIZE 40 mm, 25 mm\r\nGAP 2 mm, 0 mm\r\n") == "tspl"
    assert detect_language(b"hello printer\n") == "unknown"
    assert detect_language(b"SIZE 40 mm", final=False) == ""


def _feed(state: PrinterState, data: bytes):
    labels = []
    interp = ZebraInterpreter(state, lambda img, lang, copies: labels.append((img, lang)))
    reply = interp.feed(data) + interp.close()
    return labels, reply


def test_tspl_job_pauses_and_hs_reports_it_until_feed():
    state = PrinterState()
    labels, _ = _feed(state, b"SIZE 40 mm, 25 mm\r\nCLS\r\nBITMAP 0,0,1,1,0,\x00\r\nPRINT 1\r\n")
    assert labels == [] and state.paused

    # While paused a ZPL label is not printed, and ~HS carries pause flag = 1.
    labels, reply = _feed(state, b"^XA^PW320^LL200^FO0,0^GFA,2,2,2,FF00^FS^XZ~HS")
    assert labels == []
    assert reply.split(b",")[2] == b"1"

    state.resume("Feed button")
    assert host_status(state).split(b",")[2] == b"0"
    labels, _ = _feed(state, b"^XA^PW320^LL200^FO0,0^GFA,2,2,2,FF00^FS^XZ")
    assert [(img.size, lang) for img, lang in labels] == [((320, 200), "ZPL")]
    assert labels[0][0].getpixel((0, 0)) == 0


def test_epl_job_prints_with_gw_graphic():
    state = PrinterState()
    labels, _ = _feed(state, b"\nN\nq320\nQ200,18\nGW8,4,2,1," + _ROW + b"\nP1\n")
    assert not state.paused
    img, lang = labels[0]
    assert (img.size, lang) == ((320, 200), "EPL")
    assert [img.getpixel((x, 4)) for x in (8, 16)] == [255, 0]


def test_feed_resumes_a_connection_that_is_already_open():
    # Device Handler keeps its socket open between jobs: Feed must resume it.
    state = PrinterState()
    labels: list = []
    interp = ZebraInterpreter(state, lambda img, lang, copies: labels.append(lang))
    interp.feed(b"SIZE 40 mm, 25 mm\r\nCLS\r\n")
    assert state.paused
    state.resume("Feed button")
    interp.feed(b"^XA^PW320^LL200^FO0,0^GFA,2,2,2,FF00^FS^XZ")
    assert labels == ["ZPL"]
