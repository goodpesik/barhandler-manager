"""Render a FiscalReceipt → ESC/POS commands.

Visual reference: the layout of a fiscal receipt printed by Vchasno Kasa
(sketched below; sample payloads live in docs/samples/). We try to match
that layout as closely as a 58mm thermal printer allows.

BH-173 — назву документа друкуємо ОДИН раз і саме внизу, у фіскальному блоці:
верхній банер у зірочках повторював її й з'їдав три рядки паперу на кожному
чеку. Чек починається з назви закладу:

              ФОП ТЕСТОВИЙ ТЕСТ                        (bold, centered)
                Тестова торгова точка                  (centered)
            Україна, м.Київ, вул. ...                  (centered)
                  ІД 0000000000                        (centered)
  ------------------------------------------------
                  Тестовий заклад                        (establishment line, centered)
  ------------------------------------------------
  1 x 263.00
  УКТЗЕД 12345
  Бурбон 50                              263.00 Ж
  ------------------------------------------------
  Вид операції                            Оплата
  Картка                              263.00 грн
  ------------------------------------------------
  СУМА                                  263.00         (bold, double-size)
  Без ПДВ + акциз 5% Ж                       0.00
  Акцизний податок 5% Ж                     12.52
  До сплати                          263.00 грн
  ------------------------------------------------
  ЧЕК № TEST_e5...
  21.04.2026 09:15:42
                  [QR code]                            (native ESC/POS)
  ------------------------------------------------
  Режим роботи: Онлайн
  ФН ПРРО 9999990000000000
                ФІСКАЛЬНИЙ ЧЕК                         (bold, centered)
"""

from __future__ import annotations

import qrcode
from PIL import Image, ImageFilter

from src.models.fiscal_receipt import FiscalReceipt, FiscalReceiptItem
from src.services.bitmap_render import dots_for, image_to_gs_v_0


def _qr_box_size(modules_across: int, paper_w: int) -> int:
    """Dots per QR module.

    The 80 mm printer already scans fine — leave it EXACTLY as it was
    (target ~3 cm, floor 4 dots, no ink-spread erosion). Only the cheap 58 mm
    head needs the fix, so this branches on paper width and touches 80 mm not
    at all.

    58 mm story: that head over-inks — every black module bleeds ~1-2 dots
    outward and, at the old ~6-dot modules, the white gaps close and the whole
    code merges into one unscannable blob. Proven by *decoding a real failed
    print* — ~64 % black (a clean QR is ~50 %), no decoder could read it, while
    our source bitmap decoded fine and only failed once ≥2 dots of bleed were
    simulated. Fix (58 mm only): bigger modules (~4 cm, floor 7 dots so a
    fixed ~2-dot bleed is a smaller fraction) plus ink-spread compensation in
    the renderer (erode black 1 dot). The floor matters *with* the erosion —
    below ~7 dots the erosion eats too much and a crisp printer stops scanning.

    Never wider than the paper, so `box * modules_across <= paper_w` and we
    never resize a 1-bit QR (which misaligns modules and breaks scanning)."""
    m = max(1, modules_across)
    fit = max(1, paper_w // m)               # largest that still fits the paper
    if paper_w <= 384:                       # 58 mm — big modules for ink-spread
        box = max(7, round(320 / m))         # ~4 cm, floor 7 dots
    else:                                    # 80 mm — unchanged, it already scans
        box = max(4, round(240 / m))         # ~3 cm, floor 4 dots (old behaviour)
    return max(1, min(box, fit))             # but never overflow the paper


def _print_qr(printer, data: str, width: int, *, lead_blank: bool = True) -> None:
    """Друк одного QR — і податкового, і власного QR закладу (PET-921).

    Одна функція на обидва, щоб вони виходили ОДНАКОВИМ квадратом: розмір
    задає `_qr_box_size` від цільової ширини (~3 см на 80 мм, ~4 см на 58 мм),
    тож код із коротшим вмістом друкується тими самими сантиметрами, просто
    товщими модулями. Друга копія цього коду неминуче розійшлася б із першою —
    саме тут лежать ерозія проти розпливання чорного й підлога розміру модуля,
    без яких дешева 58-мм голова не зчитується.
    """
    # Порожній рядок перед кодом — для ПОДАТКОВОГО, під яким іде суцільний
    # текст. У QR закладу над кодом стоїть власний підпис, і цей рядок
    # відривав підпис від коду (власник показав скріншотом).
    if lead_blank:
        printer.text("\n")
    # Render the QR through PIL + the bitmap pipeline so it lands on the
    # paper centred regardless of the current alignment command — the
    # native printer.qr() bypasses our bitmap patch and was always
    # left-justified on this hardware.
    paper_w = 576 if width >= 48 else 384
    # 80 mm scans fine and MUST stay exactly as it was — so the two
    # fixes below (wider quiet zone, bigger modules, ink-spread erosion)
    # apply to 58 mm ONLY. On 80 mm this is byte-for-byte the old code.
    narrow = paper_w <= 384  # 58 mm — the cheap head that over-inks
    #
    # box_size is an integer and box_size * modules_across <= paper_w by
    # construction, so we never resize (resizing a 1-bit QR misaligns
    # modules and is exactly what breaks scanning).
    #
    # Quiet zone: 58 mm uses border=4 (ISO/IEC 18004 minimum) for a bit
    # more breathing room; 80 mm keeps its original border=2.
    border = 4 if narrow else 2
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=border)
    qr.add_data(data)
    qr.make(fit=True)
    modules_across = qr.modules_count + qr.border * 2
    qr.box_size = _qr_box_size(modules_across, paper_w)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("1")
    if narrow:
        # Ink-spread compensation — 58 mm ONLY. That head bleeds black
        # outward ~1-2 dots; printing the modules a dot thinner cancels it
        # so the white gaps survive and the code scans (proven by decoding
        # a real failed print + a bleed simulation; the box>=7 floor keeps
        # this from over-thinning a crisp printer). MaxFilter(3) grows
        # white / shrinks black by 1 px. 80 mm skips this entirely.
        qr_img = (
            qr_img.convert("L")
            .filter(ImageFilter.MaxFilter(3))
            .point(lambda p: 255 if p >= 128 else 0)
            .convert("1")
        )
    # Centre on the paper. A bottom gap is baked into the canvas instead
    # of a trailing LF: GS v 0 already feeds its own height, and an extra
    # "\n" would add a firmware-dependent feed. On 58 mm add a matching
    # top gap so the quiet zone survives contact with the text above; on
    # 80 mm keep it exactly as it was (bottom gap only, pasted at y=0).
    bottom_gap = 8
    top_gap = 8 if narrow else 0
    canvas = Image.new("1", (paper_w, qr_img.height + top_gap + bottom_gap), 1)
    canvas.paste(qr_img, ((paper_w - qr_img.width) // 2, top_gap))
    # BH-162 — віддаємо картинку пристрою, а не жорстко ESC/POS-растром.
    # Прямий `_raw(image_to_gs_v_0(...))` на TSPL-принтері означав чек БЕЗ
    # QR: прошивка приймала байти й викидала. Хук ставить bitmap-шим; якщо
    # його немає (render_mode="native"), лишається старий шлях.
    emit = getattr(printer, "_bh_emit_image", None)
    if callable(emit):
        emit(canvas)
    else:
        printer._raw(image_to_gs_v_0(canvas))


def _format_money(value: float) -> str:
    return f"{value:.2f}"


def _two_col(left: str, right: str, width: int) -> str:
    right_len = len(right)
    left_budget = max(0, width - right_len - 1)
    if len(left) > left_budget:
        left = left[: max(left_budget - 1, 0)] + "…"
    return f"{left:<{left_budget}} {right:>{right_len}}"


def _wrap_lines(text: str, width: int) -> list[str]:
    """Word-wrap text into rows ≤ `width` columns. Caller handles
    centering via `printer.set(align="center")` — we never pad with
    spaces because the bitmap renderer would then center the padded
    string and the line would drift further right."""
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if len(candidate) <= width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _separator(width: int, char: str = "-") -> str:
    return char * width


def _render_item(printer, item: FiscalReceiptItem, width: int) -> None:
    # Quantity / unit-price header line. Matches Vchasno PDF: "1 x 263.00".
    qty = f"{item.quantity:g}"
    printer.text(f"{qty} x {_format_money(item.price)}\n")
    if item.uktzed:
        printer.text(f"УКТЗЕД {item.uktzed}\n")
    if item.barcode:
        printer.text(f"Код {item.barcode}\n")
    if item.excise_codes:
        printer.text(f"Акциз {','.join(item.excise_codes)}\n")

    # Name + price + tax marker right-aligned.
    right = _format_money(item.sum)
    if item.tax_symbol:
        right = f"{right} {item.tax_symbol}"
    printer.text(_two_col(item.name, right, width) + "\n")

    # Per-line discount, like the fiscal receipt: the discount and the
    # discounted line total below the full price. Indented under the item.
    if item.discount and item.discount > 0:
        printer.text(
            _two_col("  Знижка", f"-{_format_money(item.discount)}", width) + "\n"
        )
        printer.text(
            _two_col(
                "  Сума зі знижкою",
                _format_money(item.sum - item.discount),
                width,
            )
            + "\n"
        )


def render_fiscal_receipt(printer, receipt: FiscalReceipt, *, chars_per_line: int) -> None:
    """Drive `printer` (python-escpos instance) to print `receipt`."""
    width = chars_per_line

    # ---- Header ----
    # BH-173 — назву документа друкуємо ОДИН раз, і саме внизу, у фіскальному
    # блоці (там вона стоїть і в стандартній формі українського чека). Верхній
    # банер у зірочках повторював її втретє на кожному чеку й з'їдав три рядки
    # паперу. Чек починається з назви закладу.
    printer.set(align="center", bold=True, double_height=False, double_width=False)
    if receipt.business_name:
        for line in _wrap_lines(receipt.business_name, width):
            printer.text(line + "\n")
    printer.set(align="center", bold=False)
    for text in filter(None, (receipt.point_name, receipt.address, receipt.tax_id)):
        for line in _wrap_lines(text, width):
            printer.text(line + "\n")

    # ---- Establishment (venue header) ----
    # Centered like the rest of the header (business_name / address / tax_id);
    # the separator is full-width so centering only affects the venue lines.
    if receipt.establishment:
        printer.set(align="center")
        printer.text(_separator(width) + "\n")
        for line in receipt.establishment.splitlines():
            line = line.strip()
            if line:
                printer.text(line + "\n")

    # ---- Items ----
    printer.set(align="left", bold=False)
    printer.text(_separator(width) + "\n")
    for item in receipt.items:
        _render_item(printer, item, width)

    # ---- Payment ----
    printer.text(_separator(width) + "\n")
    printer.text(_two_col("Вид операції", receipt.operation, width) + "\n")
    # Чек могли закрити кількома способами — тоді кожна частина йде своїм
    # рядком зі СВОЄЮ сумою. Доти друкувався один спосіб і весь підсумок:
    # «Готівка 300.00» там, де готівкою дали 200, а карткою 100.
    if receipt.payments:
        for part in receipt.payments:
            printer.text(
                _two_col(part.name, f"{_format_money(part.sum)} грн", width) + "\n"
            )
    else:
        printer.text(
            _two_col(
                receipt.payment_name,
                f"{_format_money(receipt.paid_sum)} грн",
                width,
            )
            + "\n"
        )
    if receipt.acquirer:
        a = receipt.acquirer
        if a.cardmask:
            printer.text(_two_col("Картка", a.cardmask, width) + "\n")
        if a.terminal_id:
            printer.text(_two_col("Термінал", a.terminal_id, width) + "\n")
        if a.rrn:
            printer.text(_two_col("RRN", a.rrn, width) + "\n")
        if a.auth_code:
            printer.text(_two_col("Код авторизації", a.auth_code, width) + "\n")
        if a.payment_date:
            printer.text(_two_col("Дата оплати", a.payment_date.strftime("%d.%m.%Y %H:%M:%S"), width) + "\n")
        if a.paysys:
            printer.text(_two_col("Платіжна система", a.paysys, width) + "\n")

    # ---- Total — emphasised ----
    printer.text(_separator(width) + "\n")
    printer.set(bold=True, double_height=True, double_width=False)
    printer.text(_two_col("СУМА", _format_money(receipt.total_sum), width) + "\n")
    printer.set(bold=False, double_height=False, double_width=False)

    # ---- Tax breakdown ----
    for tax in receipt.taxes:
        rate_part = f" {tax.rate:g}%" if tax.rate else ""
        symbol_part = f" {tax.symbol}" if tax.symbol else ""
        label = f"{tax.name}{rate_part}{symbol_part}".strip()
        printer.text(_two_col(label, _format_money(tax.value), width) + "\n")
    printer.text(_two_col("До сплати", f"{_format_money(receipt.total_sum)} грн", width) + "\n")

    # ---- Comment / footer ----
    if receipt.comment:
        printer.text(_separator(width) + "\n")
        printer.text("Коментар:\n")
        printer.text(receipt.comment + "\n")

    if receipt.footer:
        printer.text(_separator(width) + "\n")
        printer.set(align="center")
        for line in _wrap_lines(receipt.footer, width):
            printer.text(line + "\n")
        printer.set(align="left")

    # ---- Fiscal block ----
    printer.text(_separator(width) + "\n")
    if receipt.fiscal_number:
        printer.text(f"ЧЕК № {receipt.fiscal_number}\n")
    printer.text(receipt.fiscal_date.strftime("%d.%m.%Y %H:%M:%S") + "\n")
    if receipt.cashier:
        printer.text(f"Касир: {receipt.cashier}\n")

    # ---- QR code ----
    if receipt.qr_url:
        _print_qr(printer, receipt.qr_url, width)

    # ---- Pos footer ----
    printer.text(_separator(width) + "\n")
    printer.text(f"Режим роботи: {'Онлайн' if receipt.online_mode else 'Офлайн'}\n")
    if receipt.pos_fiscal_number:
        printer.text(f"ФН ПРРО {receipt.pos_fiscal_number}\n")
    printer.set(align="center", bold=True)
    printer.text(receipt.receipt_type + "\n")
    printer.set(align="left", bold=False)

    # ---- QR закладу (PET-921) ----
    # Саме тут, за словами власника: «перед petshandler та назвою фіскального
    # оператора». Підпис над кодом, бо сам по собі QR не каже, нащо його
    # сканувати.
    if receipt.promo_qr:
        caption = bool(receipt.promo_qr_caption)
        if caption:
            # Жирним, як і назва чека вище: це заклик прочитати, а не службовий
            # рядок, і він мусить читатись першим.
            printer.set(align="center", bold=True)
            for line in _wrap_lines(receipt.promo_qr_caption, width):
                printer.text(line + "\n")
            printer.set(align="left", bold=False)
        # Є підпис — код іде одразу під ним, без порожнього рядка між ними.
        _print_qr(printer, receipt.promo_qr, width, lead_blank=not caption)

    if receipt.operator:
        printer.set(align="center")
        printer.text(receipt.operator.replace("_", ".").upper() + "\n")
        printer.set(align="left")

    printer.text("\n\n")
    printer.cut()
