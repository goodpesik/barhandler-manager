"""Generic ESC/POS printer device.

Wraps python-escpos so the rest of the codebase doesn't have to care
whether the printer is USB or network-attached, and so we can serialise
print jobs through an asyncio FIFO queue per device (the response to
POST /print/receipt blocks until that job has physically printed).

Any printer that speaks ESC/POS will work — we never hardcode a model.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from typing import Awaitable, Callable, Optional

from escpos.printer import Network, Usb

from src.services.bitmap_render import dots_for, image_to_gs_v_0, render_paragraph
from src.services.zebra_render import label_job_bytes, to_head_resolution
from src.services.encoding import encode_ua_cp866
from src.services import work_journal
from src.devices import win_queue, zebra
from src.models.printer import LABEL_LANGUAGES, ZEBRA_LANGUAGES

logger = logging.getLogger(__name__)


class PrinterUnavailable(RuntimeError):
    """Raised when a print job is attempted but the printer is offline.

    `code` carries a stable identifier the frontend can branch on
    (e.g. `out_of_paper`) so the operator gets a specific message
    instead of a generic "printer error" toast. `code` defaults to
    `unavailable` when the underlying cause isn't a query-able state
    (USB disconnected mid-print, manager itself died, etc).
    """

    def __init__(self, message: str, code: str = "unavailable") -> None:
        super().__init__(message)
        self.code = code


# Стеля висоти одного TSPL-джоба в точках. 2540 точок = 317 мм при 8 точках/мм
# — типова межа довжини етикетки в дешевих TSPL-прошивках. Вищий чек ріжеться
# на кілька послідовних `BITMAP`/`PRINT`, які на суцільній стрічці лягають
# упритул. Розріз проходить МІЖ рядками, не крізь них — див. `_finalize_tspl`.
#
# Окремий рядок, вищий за стелю, лишається цілим: краще один завеликий джоб,
# який прошивка, можливо, і подужає, ніж гарантовано розрізана літера.
_TSPL_MAX_DOTS = 2540

# BH-168 — стелі на роботу із залізом. Доти їх не було ЖОДНОЇ: USB-ручка
# створювалась як `Usb(...)` без `timeout`, а в python-escpos це буквально
# «чекати вічно» (`timeout=0` → `device.write(..., 0)`).
#
# Числа великі навмисно. Один `write` — це не «надіслати команду», а «дочекатись,
# поки принтер звільнить буфер»: чек із картинками на повільному термопринтері
# законно пише десятки секунд, і зарізати це малим таймаутом означало б рвати
# справні чеки навпіл. Тут потрібна саме СТЕЛЯ проти зависання, а не швидка
# відмова.
_USB_TIMEOUT_MS = 60_000
_NETWORK_TIMEOUT_S = 60

# Скільки ждати саме на ВІДКРИТТЯ ручки. Пошук і захоплення USB-пристрою
# `timeout` вище не обмежує (він стосується передач), а відкриття кличе кожні
# 15 с вартовий `_printer_connect_watcher` — тобто зависання тут
# накопичувалось би потоками.
_CONNECT_TIMEOUT_S = 10.0

# Скільки `disconnect()` чекає на закриття ручки. Закриття стоїть у черзі
# пристрою ПІСЛЯ запису, що йде, тож на великому чеку воно законно чекає
# десятки секунд. Не дочекались — закриття все одно відбудеться, щойно запис
# скінчиться; ми лише перестаємо на нього чекати.
_CLOSE_WAIT_S = 5.0

# How long a queue-checked job waits for the spooler's queue state. A spooler
# that does not answer within this time is treated like an unreadable queue:
# the job is sent and a warning is logged.
_QUEUE_READ_TIMEOUT_S = 3.0


def _settle_from(source: asyncio.Future, target: asyncio.Future) -> None:
    """Коли `source` завершиться — віддати його результат у `target`."""

    def _copy(src: asyncio.Future) -> None:
        if target.done():
            return
        if src.cancelled():
            target.set_exception(PrinterUnavailable("друк скасовано", code="cancelled"))
        elif src.exception() is not None:
            target.set_exception(
                PrinterUnavailable(str(src.exception()), code="unreachable"),
            )
        else:
            target.set_result(None)

    source.add_done_callback(_copy)


class PrintRenderError(PrinterUnavailable):
    """BH-182 — building the job's bytes failed; the printer was not touched.

    Rendering runs before any socket write, but a font Pillow cannot open
    raises OSError too — and the worker's OSError branch took it for a lost
    connection: «socket error — marking disconnected», printer shown offline,
    while the real cause (missing fonts) stayed out of the log.

    Code «render_failed», so every route that already turns PrinterUnavailable
    into a structured 503 hands it to the frontend too (found by review: the
    /print routes caught only PrinterUnavailable, and a plain error would have
    been a bare 500). The worker does not drop the connection for it: only its
    OSError branch does that.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, code="render_failed")


# Jobs that read the Windows queue state before they are sent and are refused
# (PrinterUnavailable with the queue code) when the queue cannot print.
# Receipt, fiscal, text, lines, kitchen and drawer jobs are sent without the
# read: some Windows USB drivers raise a spurious offline flag while printing
# works.
QUEUE_CHECKED_ACTIONS = frozenset({"test-print", "label"})


class PrinterDevice:
    """A single ESC/POS printer (USB or network) with a FIFO job queue."""

    def __init__(self, name: str, config: dict) -> None:
        self.name = name
        self._config = config or {}
        self._printer = None
        # PET-1087 — the action travels WITH the job: the worker is the only
        # place that knows whether the paper came out, and it has to name what
        # was printed in the journal row.
        self._queue: "asyncio.Queue[tuple[Callable[[object], Awaitable[None]], asyncio.Future, str]]" = (
            asyncio.Queue()
        )
        self._worker_task: Optional[asyncio.Task] = None
        # BH-164 — чи воркер саме зараз виконує джоб. Черга його вже
        # віддала, тож `qsize()` без цього прапорця бреше «вільно» рівно на
        # той час, коли принтер друкує.
        self._job_in_flight = False
        # BH-160 — зібрані рядки одного TSPL-джоба. Порожньо між джобами.
        self._tspl_pages: list = []
        # BH-168 — уся робота з ручкою йде в ОДНОМУ потоці цього пристрою.
        #
        # Перша версія мала `asyncio.to_thread` (спільний пул) і замок, і ревʼю
        # знайшло в ній три вади одного кореня — потік, запущений через
        # `to_thread`, скасувати неможливо, скасовується лише очікування:
        #   * `disconnect()` не дочікувався замка за 5 с і закривав ручку ПРЯМО
        #     посеред запису, що тривав у «скасованому» потоці;
        #   * завислий `Usb(...)` займав потік спільного пулу назавжди, а вартовий
        #     пробує кожні 15 с — за кілька хвилин пул вичерпувався, і ставали
        #     фіскальні звіти й пошук терміналів, тобто весь менеджер;
        #   * відкриття ручки отримало `await`, і два одночасні `connect()`
        #     відкривали дві ручки, одна з яких губилась незакритою.
        # Один потік на пристрій робить черговість властивістю, а не домовленістю:
        # закриття фізично стоїть ЗА записом, а завислий пристрій тримає лише
        # свій потік.
        self._executor: Optional[ThreadPoolExecutor] = None
        self._connect_lock = asyncio.Lock()
        # Відкриття, яке ще не повернулось (завислий USB). Поки воно висить,
        # нове не ставимо в чергу — інакше вартовий складав би їх туди кожні 15 с.
        self._pending_build: Optional[asyncio.Future] = None
        # Пристрій списано (`disconnect()`): реєстр уже викинув його з кешу й
        # більше до нього не звернеться. Відкрити на ньому ручку означало б
        # ручку й воркер, яких не закриє вже ніхто (третє коло ревʼю).
        self._retired = False

    # ----- lifecycle ---------------------------------------------------

    def _is_tspl(self) -> bool:
        """Чи говорить цей пристрій мовою TSPL.

        Протокол — властивість ПРИСТРОЮ, не ролі. Доти чековий шлях завжди
        слав ESC/POS, і на етикетковому залізі це означало тишу: прошивка
        приймає байти й мовчки їх викидає.
        """
        return self._protocol() == "tspl"

    def _protocol(self) -> str:
        return str(self._config.get("protocol") or "escpos").lower()

    def _prints_whole_labels(self) -> bool:
        """TSPL, ZPL and EPL2 print one bitmap per job and take no ESC/POS
        bytes: text lines are collected and sent as one label at the end."""
        return self._protocol() in LABEL_LANGUAGES

    def _speaks_zebra(self) -> bool:
        return self._protocol() in ZEBRA_LANGUAGES

    def _finalize_tspl(self) -> None:
        """Віддати зібрані рядки одним TSPL-джобом і очистити накопичувач.

        Чек — це не етикетка фіксованої висоти: висота рахується з того, що
        вийшло. `GAP 0 mm, 0 mm` каже «стрічка суцільна» — з ненульовим
        зазором принтер шукав би проміжок, якого немає, і гнав би порожнє.

        Викликається В БУДЬ-ЯКОМУ разі — і коли джоб відпрацював, і коли
        впав: інакше рядки впалого джоба лишились би в накопичувачі й
        вилізли б зверху наступного чека.
        """
        pages, self._tspl_pages = self._tspl_pages, []
        if not pages or self._printer is None:
            return

        from PIL import Image

        width = max(img.width for img in pages)

        # Ріжемо по МЕЖАХ РЯДКІВ, а не по сирих точках.
        #
        # Знайдено другим колом ревʼю: розріз за кратністю стелі міг лягти
        # ПОСЕРЕД рядка тексту, і тоді літера виявлялась розділеною між двома
        # окремими `PRINT`. На ідеально рівній подачі цього не видно, але два
        # послідовні проходи по суцільній стрічці неминуче мають люфт кроку —
        # і шов проходить зазубриною просто крізь рядок. Рядок цілий у своєму
        # шматку — і люфт лягає в міжрядковий проміжок, де його не видно.
        groups: list[list] = [[]]
        group_height = 0
        for img in pages:
            if group_height and group_height + img.height > _TSPL_MAX_DOTS:
                groups.append([])
                group_height = 0
            groups[-1].append(img)
            group_height += img.height

        for group in groups:
            if not group:
                continue
            height = sum(img.height for img in group)
            canvas = Image.new("1", (width, height), 1)  # 1 = білий у режимі "1"
            y = 0
            for img in group:
                canvas.paste(img, (0, y))
                y += img.height
            self._emit_tspl_canvas(canvas)

    def _emit_tspl_canvas(self, canvas) -> None:
        """Віддати один готовий бітмап як `SIZE / GAP / BITMAP / PRINT`.

        Or, for a Zebra, as a ZPL / EPL2 job on continuous stock."""

        # 203 dpi = 8 точок/мм — та сама пітч, з якої рахує `dots_for`.
        height_mm = max(1, -(-canvas.height // 8))
        protocol = self._protocol()
        dots_per_mm = self._config.get("head_dots_per_mm")
        if protocol in ZEBRA_LANGUAGES:
            # The receipt is drawn at 8 dots/mm; a 300/600 dpi Zebra gets it
            # enlarged so it prints at the same physical size.
            canvas = to_head_resolution(canvas, dots_per_mm)
        self._printer._raw(label_job_bytes(
            protocol,
            canvas,
            label_width_mm=self.paper_width,
            label_height_mm=height_mm,
            gap_mm=0,
            copies=1,
            head_dots=self._config.get("head_dots"),
            dots_per_mm=dots_per_mm,
        ))

    @property
    def enabled(self) -> bool:
        return bool(self._config.get("enabled"))

    @property
    def paper_width(self) -> int:
        return int(self._config.get("paper_width") or 58)

    @property
    def chars_per_line(self) -> int:
        return 48 if self.paper_width >= 80 else 32

    @property
    def code_page(self) -> str:
        return self._config.get("code_page") or "cp866"

    @property
    def drawer_pin(self):
        return self._config.get("drawer_pin")

    def is_connected(self) -> bool:
        return self._printer is not None

    @property
    def spool_queue_name(self) -> Optional[str]:
        """The Windows queue this device prints to; None for other transports."""
        if not self._is_spooler():
            return None
        return self._config.get("printer_name") or None

    def spool_queue_refusal(self) -> Optional[PrinterUnavailable]:
        """Refusal for a job on a queue that cannot print; None otherwise.

        Win32Raw accepts a job into an offline, paused or failed queue without
        complaint, so jobs whose action is in QUEUE_CHECKED_ACTIONS read the
        spooler's own state first. None when the device is not a spooler or
        the queue cannot be read (read_queue logs that at warning level).
        """
        state = win_queue.read_queue(self.spool_queue_name or "")
        if state is None:
            return None
        problem = state.problem()
        if problem is None:
            return None
        code, reason = problem
        logger.warning("[%s] spooler queue refused (%s): %s", self.name, code, state.describe())
        return PrinterUnavailable(reason, code=code)

    def _io(self, fn, *args) -> asyncio.Future:
        """Виконати `fn` у потоці ЦЬОГО пристрою (BH-168), по черзі з рештою."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=f"printer-{self.name}",
            )
        return asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    async def async_probe(self) -> bool:
        """Non-destructive liveness check. Returns False if the physical
        device is unreachable so the heartbeat can clear the stale handle.

        Network: opens a fresh TCP connection (2s timeout) and closes it.
        USB: calls is_online() on the existing handle.
        """
        if self._printer is None:
            return False
        connection = (self._config.get("connection") or "usb").lower()
        if connection == "network":
            host = self._config.get("host")
            port = int(self._config.get("port") or 9100)
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port), timeout=2.0,
                )
                # BOTH halves of the release go inside the guard. The
                # connect already succeeded, so the printer IS reachable;
                # a `close()` that raises on a half-dead socket would be
                # caught below and reported as offline, and the heartbeat
                # would drop a working handle.
                with suppress(Exception):
                    writer.close()
                    await writer.wait_closed()
                return True
            except Exception:
                return False
        else:
            if self._speaks_zebra():
                # `is_online()` is ESC/POS DLE EOT, which a Zebra takes as
                # junk; a lost USB handle shows up on the next write instead.
                return True
            if self._job_in_flight:
                # Принтер зараз друкує — він живий за визначенням, а смикати
                # ту саму ручку з другого потоку посеред запису pyusb не
                # пробачає (BH-168).
                return True
            try:
                return bool(
                    await asyncio.wait_for(
                        asyncio.shield(self._io(self._printer.is_online)),
                        timeout=_CONNECT_TIMEOUT_S,
                    ),
                )
            except Exception:
                return False

    def check_status(self) -> dict:
        """Best-effort real-time status query (ESC/POS DLE EOT n series).

        Cheap ESC/POS clones often ignore the status command — when they
        do, python-escpos returns an empty buffer and reports "paper OK
        / online" by default. That's a lying answer but the only one we
        can give, so we surface `supported: false` for the caller that
        wants to differentiate "actively healthy" from "didn't answer".

        Worker calls this before every job; if the printer truthfully
        reports `out_of_paper` we fail fast with a code the frontend can
        show ("Закінчився папір") instead of letting the print silently
        produce a blank ribbon.
        """
        if not self.is_connected():
            return {"online": False, "paper": "unknown", "supported": False}
        try:
            paper_raw = self._printer.paper_status()  # 0=empty, 1=low, 2=ok
            online = self._printer.is_online()
        except Exception as exc:  # noqa: BLE001 — vendor-specific exceptions vary
            logger.debug("[%s] status query failed: %s", self.name, exc)
            return {"online": True, "paper": "unknown", "supported": False}
        return {
            "online": bool(online),
            "paper": {0: "empty", 1: "low", 2: "ok"}.get(paper_raw, "unknown"),
            "supported": True,
        }

    def _exchange_on_handle(self) -> Optional["zebra.Exchange"]:
        """Write-and-read over the open handle; None when it has no back
        channel (the Windows spooler) or no handle."""
        printer = self._printer
        if printer is None:
            return None
        connection = (self._config.get("connection") or "usb").lower()
        if connection == "network":
            return zebra.socket_exchange(printer.device)
        if connection == "usb":
            return zebra.usb_exchange(
                printer.device,
                self._coerce_hex(self._config.get("in_ep")),
                self._coerce_hex(self._config.get("out_ep")),
            )
        return None

    def zebra_status_refusal(self) -> Optional[PrinterUnavailable]:
        """Refusal for a Zebra that cannot print (labels out, head open,
        paused); None when it can or cannot tell.

        ZPL: `~HS`. A printer that does not answer is let through with a
        warning: a missing answer is not proof of a fault. EPL2 has no status
        query that works without enabling error reporting (`US`), so there is
        no check.
        """
        if self._protocol() != "zpl":
            return None
        try:
            exchange = self._exchange_on_handle()
            reply = exchange(zebra.HOST_STATUS, zebra.STATUS_WAIT_S) if exchange else b""
        except Exception as exc:  # noqa: BLE001 — socket / pyusb errors vary
            logger.warning("[%s] ~HS status query failed (%s); sending the job", self.name, exc)
            return None
        status = zebra.parse_host_status(reply)
        if status is None:
            logger.warning("[%s] no ~HS status answer; sending the job", self.name)
            return None
        problem = zebra.status_problem(status)
        if problem is None:
            return None
        code, reason = problem
        logger.warning("[%s] label printer refused the job (%s): %s", self.name, code, reason)
        return PrinterUnavailable(f"{self.name}: {reason}", code=code)

    async def connect(self) -> bool:
        """Try to open the device. Returns True on success, False otherwise.

        Never raises — printer absence is a normal runtime state (the
        web app polls /health and shows a modal). The worker is spawned
        only when we actually have a printer to drive.
        """
        if not self.enabled:
            return False
        # BH-168 — відкриття тепер має `await`, тож вартовий і запит на друк
        # можуть прийти сюди одночасно. Без замка обидва бачили «не відкрито» й
        # відкривали по ручці; одна з них губилась незакритою (знайдено ревʼю).
        async with self._connect_lock:
            if self._retired:
                return False
            if self._printer is not None:
                return True
            if self._pending_build is not None and not self._pending_build.done():
                # Попереднє відкриття досі висить у потоці пристрою. Ставити
                # ще одне за ним — лише множити черги до завислого USB.
                return False
            # Відкриття ручки теж блокує: `Usb(...)` шукає й захоплює пристрій,
            # `Network(...)` тягне TCP-зʼєднання. Стеля окрема від `timeout`
            # передач: той на відкриття не діє.
            build = self._io(self._build_printer)
            self._pending_build = build
            try:
                self._printer = await asyncio.wait_for(
                    asyncio.shield(build), timeout=_CONNECT_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[%s] connect не вклався в %.0f с — вважаю недоступним",
                    self.name, _CONNECT_TIMEOUT_S,
                )
                # Відкриття може ще повернутись — тоді ручку треба закрити,
                # а не лишити захопленим USB, про який ніхто не знає.
                executor = self._executor
                build.add_done_callback(
                    lambda fut: self._close_late_handle(fut, executor),
                )
                return False
            except Exception as exc:  # noqa: BLE001 — pyusb/escpos can throw anything
                logger.warning("[%s] connect failed: %s", self.name, exc)
                return False
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker(), name=f"printer-{self.name}")
        logger.info("[%s] connected (%s)", self.name, self._config.get("connection"))
        return True

    def _job_finished(self, _flush: asyncio.Future) -> None:
        self._job_in_flight = False

    def _record_when_flushed(self, flush: asyncio.Future, action: str) -> None:
        """PET-1087 — the row is written when the write itself ends.

        A write running in the device thread cannot be cancelled; it finishes
        on its own. So the journal waits for it rather than guessing.
        """

        def _row(done_flush: asyncio.Future) -> None:
            # Called as soon as the write ends — and on the next pass of the
            # loop when it has ended already.
            if done_flush.cancelled():
                work_journal.record_printer(
                    self.name, action, work_journal.STATUS_CANCELLED,
                )
                return
            exc = done_flush.exception()
            if exc is not None:
                work_journal.record_printer(
                    self.name, action, work_journal.STATUS_FAILED,
                    str(exc) or type(exc).__name__,
                )
                return
            work_journal.record_printer(self.name, action, work_journal.STATUS_OK)

        flush.add_done_callback(_row)

    def _close_late_handle(
        self, build: asyncio.Future, executor: Optional[ThreadPoolExecutor],
    ) -> None:
        """Ручка, відкрита вже ПІСЛЯ того, як `connect()` здався, — закрити.

        Тим самим виконавцем, що її відкривав: `disconnect()` міг уже прибрати
        `self._executor`, а зачинений виконавець нових завдань не бере — тоді
        закриваємо окремим потоком, бо ручка без власника гірша за зайвий потік.
        """
        if build.cancelled() or build.exception() is not None:
            return
        late = build.result()
        if late is None or late is self._printer:
            return
        try:
            if executor is None:
                raise RuntimeError("no executor")
            executor.submit(self._close_handle, late)
        except RuntimeError:
            # Друге коло ревʼю: тут був прямий виклик — а цей колбек виконується
            # В ЦИКЛІ ПОДІЙ, тобто `close()` завислого USB спинив би оплату.
            threading.Thread(
                target=self._close_handle, args=(late,),
                name=f"printer-{self.name}-late-close", daemon=True,
            ).start()

    async def disconnect(self) -> None:
        # Третє коло ревʼю BH-168: `connect()` має `await` посередині, і реєстр
        # кличе `disconnect()` на перереєстрації саме тоді, коли вартовий може
        # відкривати ручку. Без замка `disconnect()` проходив повз, а `connect()`
        # потім ставив ручку й запускав воркер на вже викинутому пристрої —
        # захоплений USB, який не закриє вже ніхто, і новий пристрій на тому
        # самому порту не відкривався до перезапуску. Тепер `disconnect()` чекає,
        # поки відкриття скінчиться, і закриває те, що воно відкрило.
        self._retired = True
        async with self._connect_lock:
            await self._disconnect_locked()

    async def _disconnect_locked(self) -> None:
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker_task
            self._worker_task = None
        self._fail_queued_jobs()
        printer, self._printer = self._printer, None
        executor = self._executor
        if printer is not None and executor is not None:
            # BH-168 — закриття стоїть у черзі пристрою ЗА записом, що, можливо,
            # ще йде: ручку ніколи не закривають посеред запису. Чекаємо
            # обмежено; не дочекались — закриття відбудеться саме, щойно запис
            # скінчиться.
            closing = self._io(self._close_handle, printer)
            try:
                await asyncio.wait_for(asyncio.shield(closing), timeout=_CLOSE_WAIT_S)
            except asyncio.TimeoutError:
                logger.warning(
                    "[%s] запис іще триває — ручку закрию, щойно він скінчиться",
                    self.name,
                )
        if executor is not None:
            # Потік пристрою доробить те, що вже стоїть у черзі (запис, закриття),
            # і завершиться. Новий `connect()` створить новий.
            if self._pending_build is not None and not self._pending_build.done():
                # Відкриття досі висить — цей потік не звільниться, доки не
                # повернеться USB. Видно в лозі, а не накопичується мовчки.
                logger.warning(
                    "[%s] відкриття ручки досі висить — потік пристрою лишається зайнятим",
                    self.name,
                )
            executor.shutdown(wait=False)
            self._executor = None

    def _reset_render_state(self) -> None:
        """Прибрати за джобом: зібрані TSPL-сторінки і недописаний рядок."""
        self._tspl_pages.clear()
        reset = getattr(self._printer, "_bh_reset_render_state", None)
        if callable(reset):
            with suppress(Exception):
                reset()

    def _fail_queued_jobs(self, reason: str = "the printer is being reconfigured") -> None:
        """Розбудити всіх, хто чекає на джоби, які вже не виконаються.

        Знайдено ревʼю: скасований воркер лишав черзі невиконані елементи, а
        кожен із них — це HTTP-запит, що `await`-ить свій `done`. Без цього
        вони висять до таймауту клієнта й не бачать жодної помилки.
        """
        while True:
            try:
                _job, done, action = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            # PET-1087 — it will never print, and somebody is waiting for it:
            # that belongs in the journal as much as a failure does.
            work_journal.record_printer(
                self.name, action, work_journal.STATUS_CANCELLED, reason,
            )
            if not done.done():
                done.set_exception(
                    PrinterUnavailable(
                        f"{self.name}: друк скасовано — принтер перенастроюють",
                        code="cancelled",
                    ),
                )
            self._queue.task_done()

    # ----- queue interface ---------------------------------------------

    def pending_jobs(self) -> int:
        """Скільки друків іще не доведено до кінця — у черзі плюс той, що йде.

        BH-164: оновлення менеджера вбиває процес, і джоб, що лишився в
        черзі, зникає разом із ним.

        Черга рахується ЛИШЕ поки живий воркер. Знайдено ревʼю: воркер уміє
        померти сам (`OSError` виходить із циклу), і покладені після цього
        джоби лежали б у черзі до перестворення пристрою. Для друку це нічого
        не міняло й раніше, але тепер на цей лічильник дивиться оновлення — і
        мертвий воркер зробив би оновлення неможливим НАЗАВЖДИ. «Зайнятий
        вічно» гірше за вихідну ваду: там хоч можна було оновитись.
        """
        worker = self._worker_task
        queued = self._queue.qsize() if worker is not None and not worker.done() else 0
        return queued + (1 if self._job_in_flight else 0)

    async def enqueue(
        self,
        job: Callable[[object], Awaitable[None]],
        *,
        action: str = "print",
    ):
        """Submit a job and wait until it has been executed by the worker.

        `job` is `async def fn(printer): ...` — it receives the live
        python-escpos printer instance and is free to issue any commands.
        Raises PrinterUnavailable if the device isn't connected, or, for an
        action in QUEUE_CHECKED_ACTIONS, if its Windows queue cannot print —
        both before the job reaches the worker.

        PET-1087 — the journal row is written by the WORKER, not here. The
        first version recorded the outcome around this `await`, and review
        found it says the wrong thing in the commonest interruption: a client
        that disconnects cancels THIS await, while the write to the printer is
        shielded and finishes — the paper comes out and the row said
        «cancelled». The worker sees the write itself, so that is where the
        truth is. What stays here is the one case the worker never sees: a
        printer that is not connected at all, so the job never reaches it.
        """
        if not self.is_connected():
            work_journal.record_printer(
                self.name, action, work_journal.STATUS_FAILED, "printer is not connected",
            )
            raise PrinterUnavailable(f"{self.name} printer is not connected")
        if action in QUEUE_CHECKED_ACTIONS and self.spool_queue_name:
            try:
                refusal = await asyncio.wait_for(
                    asyncio.to_thread(self.spool_queue_refusal), _QUEUE_READ_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "[%s] spooler queue state not read within %.1f s; sending the job",
                    self.name, _QUEUE_READ_TIMEOUT_S,
                )
                refusal = None
            if refusal is not None:
                work_journal.record_printer(
                    self.name, action, work_journal.STATUS_FAILED, str(refusal),
                )
                raise refusal
        loop = asyncio.get_running_loop()
        done: asyncio.Future = loop.create_future()
        await self._queue.put((job, done, action))
        return await done

    async def open_drawer(self) -> None:
        """Pulse the cash-drawer connector. Silent no-op when disabled."""
        if self.drawer_pin is None or not self.is_connected():
            return  # graceful — most setups have no drawer
        pin = int(self.drawer_pin)

        async def _job(printer):
            printer.cashdraw(pin)

        await self.enqueue(_job, action="drawer")

    # ----- off-loop I/O (BH-168) ---------------------------------------

    @contextmanager
    def _buffered(self, printer):
        """Зібрати байти джоба в памʼять, замість писати їх у залізо одразу.

        BH-168. Доти друк ішов ПРЯМО з циклу подій: `_raw()` у python-escpos —
        це `self.device.write(self.out_ep, msg, self.timeout)`, а ручка
        створювалась без таймауту, тобто «ждати вічно». Поки принтер жував чек
        (або поки він висів), процес не робив більше НІЧОГО:

          * той самий цикл веде SSI-обмін із платіжним терміналом — оплата
            зависала разом із друком;
          * власні стелі на кшталт `STATUS_POLL_MAX_S = 180` зроблені через
            `asyncio.wait_for`, а йому потрібен живий цикл, щоб спрацювати:
            «оплата обмежена трьома хвилинами» переставало бути правдою саме
            тоді, коли це найважливіше;
          * `GET /busy` не відповідало — а з BH-164 його питають три
            інсталятори перед тим, як убити менеджер, і «не відповів»
            вінда-інсталятор трактує як «можна ставити».

        Чому перехоплення саме на `_raw`, а не «виконати весь джоб у потоці»:
        через `_raw` проходять УСІ байти в усіх режимах (растровий рендер,
        `ua_cp866`, віддавання картинок, TSPL-фінал, `cut`, `cashdraw` —
        escpos кличе його всередині). Тобто на дріт іде та сама послідовність
        тих самих кусків, що й доти, лише з іншого потоку. А джоб лишається в
        циклі подій, тож нічого не змінюється ні в скасуванні, ні в
        `asyncio`-примітивах, якими джоб міг би користуватись.

        Побічний виграш: скасування ДО зливу тепер не лишає надрукованим
        пів-чека — не надрукованим нічого.
        """
        chunks: list[bytes] = []
        had_own = "_raw" in getattr(printer, "__dict__", {})
        original = printer._raw

        def _collect(data) -> None:
            chunks.append(bytes(data))

        printer._raw = _collect
        try:
            yield chunks
        finally:
            # Відновити навіть якщо джоб упав: інакше наступний друк писав би
            # у список, якого вже ніхто не зливає, і чек зникав би безслідно.
            if had_own:
                printer._raw = original
            else:
                with suppress(Exception):
                    del printer.__dict__["_raw"]

    def _flush_blocking(self, printer, chunks: list, spooler: bool) -> Optional[int]:
        """Записати зібрані куски в залізо. Виконується В ПОТОЦІ (BH-168).

        Замка немає й не треба: усе, що торкається ручки, іде в потоці
        пристрою по черзі (див. `_executor`).

        Returns the spooler job id (Win32Raw sets it on open) so the caller
        can check whether the job left the queue; None for other transports.
        """
        if spooler:
            # Windows-спулер: один документ на весь чек, інакше кожен
            # кусок поїхав би окремим завданням друку.
            printer.open(job_name="barhandler", raise_not_found=True)
        try:
            for chunk in chunks:
                printer._raw(chunk)
            return getattr(printer, "current_job", None) if spooler else None
        finally:
            if spooler:
                with suppress(Exception):
                    printer.close()

    @staticmethod
    def _close_handle(printer) -> None:
        """Закрити ручку. Виконується в потоці пристрою, тобто ПІСЛЯ запису."""
        with suppress(Exception):
            printer.close()

    # ----- internals ---------------------------------------------------

    def _is_spooler(self) -> bool:
        return (self._config.get("connection") or "").lower() == "windows_spooler"

    def _build_printer(self):
        connection = (self._config.get("connection") or "usb").lower()
        if connection == "network":
            host = self._config.get("host")
            port = int(self._config.get("port") or 9100)
            if not host:
                raise ValueError("network printer requires host")
            return Network(
                host=host,
                port=port,
                profile=self._config.get("profile"),
                timeout=self._config.get("network_timeout_s") or _NETWORK_TIMEOUT_S,
            )

        if connection == "windows_spooler":
            # Windows print spooler (win32print RAW). The printer is a normal
            # Windows printer (its own driver / Generic-Text) — no WinUSB, and
            # every other app can still print to it. We open a fresh spool
            # document per receipt in the worker (Win32Raw = one doc per
            # open/close), so we DON'T auto-open here.
            from escpos.printer import Win32Raw
            return Win32Raw(printer_name=self._config.get("printer_name") or "")

        # USB — PrinterRegistry supplies fully-resolved vendor/product/
        # endpoints from a discovered descriptor, so we never need to scan
        # here. Missing values are a configuration bug, not a runtime
        # condition.
        vendor_id = self._coerce_hex(self._config.get("vendor_id"))
        product_id = self._coerce_hex(self._config.get("product_id"))
        in_ep = self._coerce_hex(self._config.get("in_ep"))
        out_ep = self._coerce_hex(self._config.get("out_ep"))
        if vendor_id is None or product_id is None or in_ep is None or out_ep is None:
            raise ValueError(
                "usb printer requires vendor_id, product_id, in_ep and out_ep — "
                "register the printer via POST /devices/register first"
            )
        return Usb(
            idVendor=vendor_id,
            idProduct=product_id,
            in_ep=in_ep,
            out_ep=out_ep,
            profile=self._config.get("profile"),
            # BH-168 — БЕЗ цього рядка python-escpos пише `device.write(ep, msg, 0)`,
            # а нуль у pyusb означає «ждати вічно». Тобто принтер, який
            # перестав забирати байти (закінчився папір на моделі без
            # реального статусу, зависла прошивка, хтось висмикнув кабель
            # наполовину), тримав менеджер до перезапуску.
            timeout=self._config.get("usb_timeout_ms") or _USB_TIMEOUT_MS,
        )

    def _install_bitmap_patch(self) -> None:
        """Replace text()/set() so every glyph is rasterised through PIL.

        State (bold / align / double-height / double-width) is tracked
        across set() calls and applied to the next text() render. We also
        buffer until we see a newline so each printed line ends up as a
        single image command instead of one per `text()` invocation.
        """
        printer = self._printer
        if getattr(printer, "_bh_bitmap_patched", False):
            return

        width_px = dots_for(self.paper_width)
        state = {
            "bold": False,
            "align": "left",
            "double_height": False,
            "double_width": False,
        }
        buffer: list[str] = []

        def flush() -> None:
            if not buffer:
                return
            chunk = "".join(buffer)
            buffer.clear()
            if not chunk:
                return
            scale_h = 2.0 if state["double_height"] else 1.0
            scale_w = 2.0 if state["double_width"] else 1.0
            for piece in chunk.split("\n")[:-1] + (
                [chunk.rsplit("\n", 1)[-1]] if not chunk.endswith("\n") else []
            ):
                img = render_paragraph(
                    piece,
                    width_px=width_px,
                    bold=state["bold"],
                    align=state["align"],
                    scale_height=scale_h,
                    scale_width=scale_w,
                )
                # Bypass python-escpos image() — write raw GS v 0 directly
                # so the printer's text/raster decoder boundaries stay
                # exactly where we want them.
                #
                # Do NOT emit a trailing "\n": GS v 0 already feeds the
                # paper by the raster's own height and returns the head to
                # the start of the line (ESC/POS spec). An extra LF makes
                # the firmware feed a *second* line at the default spacing
                # (~1/6"), which double-spaces every line — exactly the
                # loose look seen on the client's 80mm Xprinter. The
                # render already carries per-line padding, so consecutive
                # rasters stack tight on every printer. (Bottom margin is
                # handled by cut()'s print-and-feed, which is unaffected.)
                if self._prints_whole_labels():
                    # BH-160 — TSPL друкує не рядками, а ЕТИКЕТКАМИ: `PRINT`
                    # на кожен рядок виплюнув би окрему етикетку на рядок.
                    # Тому копичимо рядки й віддаємо один високий бітмап у
                    # кінці джоба — див. `_finalize_tspl`.
                    self._tspl_pages.append(img)
                else:
                    printer._raw(image_to_gs_v_0(img))

        def text(s: str) -> None:
            if not s:
                return
            # Easy path — newline-terminated single line.
            s = str(s)
            buffer.append(s)
            if s.endswith("\n"):
                flush()

        def set_(**kwargs) -> None:
            # Flush whatever was buffered with the OLD state before
            # mutating, otherwise a `set(bold=True); text("X")` would
            # render X with whichever bold setting was current at flush.
            flush()
            if "align" in kwargs:
                state["align"] = kwargs["align"]
            if "bold" in kwargs:
                state["bold"] = bool(kwargs["bold"])
            if "double_height" in kwargs:
                state["double_height"] = bool(kwargs["double_height"])
            if "double_width" in kwargs:
                state["double_width"] = bool(kwargs["double_width"])

        original_cut = printer.cut

        def cut(*args, **kwargs):
            flush()
            if self._prints_whole_labels():
                # Етикеткові принтери не мають ножа; команда розрізу для них
                # у кращому разі нічого не значить, у гіршому — заклинить
                # механізм. Стрічка відривається руками.
                return None
            return original_cut(*args, **kwargs)

        def reset() -> None:
            """Викинути недописаний рядок і повернути стан до типового.

            Знайдено ревʼю: `buffer` і `state` живуть у замиканні, яке
            ставиться ОДИН раз на пристрій, тож пережовують усі джоби. Якщо
            джоб упав після `text("Разом")` і до `\n`, цей хвіст мовчки
            приклеювався до першого рядка НАСТУПНОГО чека. На TSPL це гірше,
            ніж було: між джобами немає розрізу, тож чужий уламок стає
            частиною того самого документа.
            """
            buffer.clear()
            state.update({
                "bold": False,
                "align": "left",
                "double_height": False,
                "double_width": False,
            })

        printer.text = text
        printer.set = set_
        printer.cut = cut
        printer._bh_flush_text = flush
        printer._bh_reset_render_state = reset
        printer._bh_bitmap_patched = True

    def _install_image_emitter(self) -> None:
        """Дати принтеру `_bh_emit_image` — віддавання готової картинки.

        Ставиться ЗАВЖДИ, окремо від bitmap-шима. Знайдено ревʼю: спершу воно
        жило всередині `_install_bitmap_patch()`, а той не викликається при
        `render_mode="native"`. Тобто в дозволеній конфігурації
        `protocol=tspl` + `render_mode=native` фіскальний QR знову пішов би
        сирим ESC/POS і зник — та сама вада, яку цей код і закриває. А
        `render_mode` і `protocol` ніде не звіряються між собою, та й стара
        авто-міграція вміє перемкнути протокол на TSPL, не чіпаючи режим.

        Як РЕНДЕРИТЬСЯ ТЕКСТ і якою МОВОЮ говорить пристрій — це різні осі, і
        віддавання картинки залежить лише від другої.
        """
        printer = self._printer
        if printer is None or getattr(printer, "_bh_image_emitter_installed", False):
            return

        def emit_image(img) -> None:
            """Віддати картинку тим самим шляхом, що й рядки тексту.

            BH-163. Не весь друк іде через `text()`: QR фіскального чека — це
            зображення, яке рендерять окремо й писали сирим
            `_raw(image_to_gs_v_0(...))`. На TSPL-залізі прошивка такий растр
            мовчки викидає, і чек виходив БЕЗ QR — хоч порожній рядок перед
            ним (він іде через `text()`) друкувався справно, тому втрату й не
            було видно.
            """
            # Зливаємо недописаний рядок: картинка мусить лягти на своє місце
            # в потоці, а не поперед того, що ще не встигло вийти. Шима може й
            # не бути — тоді зливати нічого.
            flush = getattr(printer, "_bh_flush_text", None)
            if callable(flush):
                flush()
            if self._prints_whole_labels():
                self._tspl_pages.append(img)
            else:
                printer._raw(image_to_gs_v_0(img))

        printer._bh_emit_image = emit_image
        if self._speaks_zebra():
            # The drawer pulse is ESC/POS; a Zebra has no drawer port.
            def _no_drawer(*_args, **_kwargs) -> None:
                logger.warning("[%s] cash drawer pulse skipped: label printer", self.name)

            printer.cashdraw = _no_drawer
        printer._bh_image_emitter_installed = True

    def _install_ua_text_patch(self) -> None:
        """Replace `printer.text` with one that emits raw UA-CP866 bytes.

        python-escpos' magic encoder doesn't know CP866-UA and would
        substitute '?' for every і/ї/є/ґ before sending. We swap the
        method once per device so every subsequent text() call inside a
        render goes through `encode_ua_cp866`.
        """
        printer = self._printer
        if getattr(printer, "_bh_ua_patched", False):
            return

        def text(s: str) -> None:
            printer._raw(encode_ua_cp866(str(s)))

        printer.text = text  # type: ignore[method-assign]
        printer._bh_ua_patched = True

    @staticmethod
    def _coerce_hex(value):
        if value is None:
            return None
        if isinstance(value, int):
            return value
        s = str(value).strip()
        return int(s, 16) if s.lower().startswith("0x") else int(s)

    async def _worker(self) -> None:
        while True:
            job, done, action = await self._queue.get()
            spooler = self._is_spooler()
            flush: Optional[asyncio.Future] = None
            self._job_in_flight = True
            try:
                # Знімок ручки: `connect()` може підмінити `self._printer`
                # посеред джоба, і дописати рештки чека в НОВУ ручку було б
                # гірше за помилку (BH-168).
                printer = self._printer
                if printer is None:
                    raise PrinterUnavailable(
                        f"{self.name}: printer handle is gone", code="unreachable",
                    )

                # Pre-flight status — bail out before sending bytes so a
                # paper-empty printer doesn't swallow an entire receipt
                # silently. The check is best-effort: cheap clones just
                # don't answer the status query and we proceed normally
                # (the operator hears the printer click and notices).
                # Skipped for the Windows spooler: it's write-only, real-time
                # status (DLE EOT) doesn't apply — the OS owns paper state.
                #
                # BH-168 — саме опитування теж іде в потік: це два запити до
                # заліза (`paper_status`, `is_online`), кожен із власним
                # шансом зависнути.
                if not spooler and self._speaks_zebra():
                    # A Zebra takes no ESC/POS: DLE EOT would reach it as junk
                    # bytes in front of the job. ZPL answers ~HS instead.
                    refusal = await self._io(self.zebra_status_refusal)
                    if refusal is not None:
                        raise refusal
                elif not spooler:
                    status = await self._io(self.check_status)
                    if status["supported"]:
                        if status["paper"] == "empty":
                            raise PrinterUnavailable(
                                f"{self.name}: paper is out", code="out_of_paper",
                            )
                        if not status["online"]:
                            # Most printers raise this when the cover is open
                            # or the head is parked; we can't tell the two
                            # apart from real-time status alone, but
                            # "cover_open" is the more actionable hint.
                            raise PrinterUnavailable(
                                f"{self.name}: not online (cover or head)",
                                code="cover_open",
                            )

                # Render mode selection:
                #   - "bitmap" (default): every text() call is rasterised
                #     through PIL and sent via printer.image(). Works on
                #     any ESC/POS printer with any Unicode input.
                #   - "native" + code_page == "ua_cp866": switch printer
                #     to table 17 and emit raw CP866-UA bytes (fast, but
                #     limited to printers with Ukrainian PC866 overlay).
                #   - "native" + other code_page: hand off to
                #     python-escpos magic.force_encoding().
                # Віддавання картинок не залежить від режиму рендеру тексту.
                self._install_image_emitter()
                mode = (self._config.get("render_mode") or "bitmap").lower()
                if mode != "bitmap" and self._prints_whole_labels():
                    # BH-163 — `native` на TSPL-залізі не працює й працювати не
                    # може: у цьому режимі текст іде нативними ESC/POS-байтами,
                    # яких TSPL-прошивка не розуміє. Живий прогін у цій парі
                    # дав чек, де приїхав САМ QR, без жодного рядка тексту.
                    #
                    # Комбінація дозволена моделлю й ніде не звіряється, тож
                    # мовчки лишити її означає лишити конфігурацію, у якій
                    # принтер друкує пів-чека. Беремо bitmap — єдиний режим,
                    # який на цьому залізі щось дає.
                    logger.warning(
                        "[%s] render_mode=%s does not work with %s; printing bitmap",
                        self.name, mode, self._protocol(),
                    )
                    mode = "bitmap"
                code_page = (self.code_page or "").lower()

                # BH-168 — джоб рендерить і складає байти в памʼять, заліза не
                # торкаючись. Це та сама послідовність тих самих кусків, що
                # йшла доти, лише зібрана наперед.
                with self._buffered(printer) as chunks:
                    if mode == "bitmap":
                        self._install_bitmap_patch()
                    elif code_page == "ua_cp866":
                        with suppress(Exception):
                            printer._raw(b"\x1bt\x11")  # ESC t 17 = CP866
                        self._install_ua_text_patch()
                    elif code_page:
                        with suppress(Exception):
                            printer.magic.force_encoding(self.code_page)
                    try:
                        await job(printer)
                        # Зібраний TSPL мусить лягти В ТОЙ САМИЙ документ, тобто
                        # до зливу — інакше він поїде окремим джобом або не
                        # поїде взагалі.
                        self._finalize_tspl()
                    except OSError as exc:
                        # BH-182 — nothing has been written to the printer yet:
                        # this is a render failure, not a lost connection. That
                        # holds only while every byte of a job goes through the
                        # patched `_raw` (see `_buffered`): a job that queried
                        # the device here (is_online, paper_status) would have a
                        # real connection loss filed as a render failure.
                        raise PrintRenderError(f"render failed: {exc}") from exc
                    finally:
                        self._reset_render_state()

                # І лише тепер — залізо, у робочому потоці. Доти цей запис
                # спиняв цикл подій, а разом із ним оплату карткою, власні
                # таймаути й `GET /busy`, яке питають інсталятори.
                flush = self._io(self._flush_blocking, printer, chunks, spooler)
                job_ref = await asyncio.shield(flush)
                # PET-1087 — the paper is out: the row says so, whether or not
                # anybody is still waiting for the answer.
                work_journal.record_printer(self.name, action, work_journal.STATUS_OK)
                if not done.done():
                    done.set_result(job_ref)
            except OSError as exc:
                # Socket-level failure → the physical connection is gone.
                # Clear the handle so health() reports "unavailable" and
                # the next print attempt triggers a fresh connect().
                logger.warning("[%s] socket error — marking disconnected: %s", self.name, exc)
                work_journal.record_printer(
                    self.name, action, work_journal.STATUS_FAILED, str(exc) or "socket error",
                )
                # BH-168 — `close()` теж робота з залізом: у потоці пристрою,
                # а не в циклі подій (доти саме тут він кликався з циклу).
                dead, self._printer = self._printer, None
                if dead is not None and self._executor is not None:
                    self._executor.submit(self._close_handle, dead)
                if not done.done():
                    done.set_exception(PrinterUnavailable(str(exc), code="unreachable"))
                # Воркер зараз вийде, і джоби, що ЩЕ СТОЯТЬ у черзі, не
                # виконає вже ніхто: кожен із них — HTTP-запит, який `await`-ить
                # свій `done`. Доти вони висли до таймауту клієнта без жодної
                # помилки; те саме вже полікували для скасування воркера, а цей
                # шлях лишився. З BH-164 ціна виросла: запит, що висить, тримає
                # менеджер «зайнятим», тобто оновитись стало б неможливо аж до
                # перезапуску — гірше за ваду, яку BH-164 і лікує.
                # Their own reason: these jobs did not print because the
                # connection died, not because anybody reconfigured a printer
                # (found by the second review round).
                self._fail_queued_jobs("the printer's connection was lost")
                return  # worker exits; registry.get_device() rebuilds on next print
            except asyncio.CancelledError:
                # Знайдено ревʼю. Воркер скасовують, коли пристрій викидають
                # із кеша — а це тепер трапляється на КОЖНІЙ перереєстрації,
                # не лише на видаленні. `CancelledError` — це BaseException,
                # тож повз `except OSError` і `except Exception` нижче він
                # летів мовчки, і `done` не отримував НІЧОГО: HTTP-запит, що
                # чекав на цей друк, висів до таймауту клієнта без жодної
                # помилки. Розбудити того, хто чекає, і лише тоді падати далі.
                # PET-1087 — the same reasoning as for the answer below: a
                # write already in the device thread cannot be cancelled and
                # will finish, so the row waits for it instead of claiming
                # that nothing was printed.
                if flush is not None:
                    # Done and sound means the paper is already out, even
                    # though the cancellation arrived before the row below.
                    self._record_when_flushed(flush, action)
                else:
                    work_journal.record_printer(
                        self.name, action, work_journal.STATUS_CANCELLED,
                        "the printer is being reconfigured",
                    )
                if not done.done():
                    if flush is not None and not flush.done():
                        # BH-168, знайдено ревʼю: запис у потоці пристрою
                        # скасувати неможливо — він доїде до кінця сам. Казати
                        # касиру «друк перервано», коли чек зараз вийде,
                        # неправда. Відповідь дасть сам запис.
                        _settle_from(flush, done)
                    else:
                        done.set_exception(
                            PrinterUnavailable(
                                f"{self.name}: друк перервано — принтер перенастроюють",
                                code="cancelled",
                            ),
                        )
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("[%s] print job failed", self.name)
                work_journal.record_printer(
                    self.name, action, work_journal.STATUS_FAILED,
                    str(exc) or type(exc).__name__,
                )
                if not done.done():
                    done.set_exception(exc)
            finally:
                if flush is not None and not flush.done():
                    # BH-168, друге коло ревʼю: воркер скасували, а запис у
                    # потоці пристрою ще йде. Зняти прапорець тут означало б,
                    # що `/busy` каже «вільно», поки принтер пише, — і
                    # інсталятор убив би процес посеред чека (BH-164).
                    # Прапорець гасить сам запис, коли скінчиться.
                    flush.add_done_callback(self._job_finished)
                else:
                    self._job_in_flight = False
                self._queue.task_done()
