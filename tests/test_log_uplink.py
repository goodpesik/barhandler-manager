import asyncio
import logging

import pytest

from src.services.log_uplink import SocketIOLogHandler, MAX_LINE_BYTES


class FakeClient:
    def __init__(self, connected=True):
        self.connected = connected
        self.sent = []

    def emit(self, event, data, requeue=None):
        # requeue — шлях повернути запис у буфер, якщо відправка зірветься.
        # Заглушка його не викликає: тут відправка «вдається» одразу.
        self.sent.append((event, data))


def _record(msg="hello", level=logging.INFO, name="test"):
    return logging.LogRecord(
        name=name, level=level, pathname=__file__, lineno=1,
        msg=msg, args=(), exc_info=None,
    )


def test_emits_when_connected():
    client = FakeClient(connected=True)
    h = SocketIOLogHandler(client)
    h.emit(_record("hello"))
    assert len(client.sent) == 1
    assert client.sent[0][0] == "log"
    assert client.sent[0][1]["msg"] == "hello"
    assert client.sent[0][1]["level"] == "INFO"
    assert client.sent[0][1]["logger"] == "test"


def test_buffers_when_disconnected():
    client = FakeClient(connected=False)
    h = SocketIOLogHandler(client)
    h.emit(_record("first"))
    h.emit(_record("second"))
    assert len(h._buffer) == 2
    assert client.sent == []


def test_flushes_buffer_on_reconnect():
    client = FakeClient(connected=False)
    h = SocketIOLogHandler(client)
    h.emit(_record("buffered"))
    client.connected = True
    h.flush_buffer()
    assert client.sent[0][0] == "log"
    assert client.sent[0][1]["msg"] == "buffered"
    assert len(h._buffer) == 0


def test_drops_oldest_on_overflow():
    client = FakeClient(connected=False)
    h = SocketIOLogHandler(client, buffer_limit=3)
    for i in range(5):
        h.emit(_record(f"m{i}"))
    msgs = [r.msg for r in h._buffer]
    assert msgs == ["m2", "m3", "m4"]


def test_truncates_oversize_message():
    client = FakeClient(connected=True)
    h = SocketIOLogHandler(client)
    long = "x" * (MAX_LINE_BYTES + 100)
    h.emit(_record(long))
    sent_msg = client.sent[0][1]["msg"]
    assert sent_msg.endswith("... [truncated]")
    # 4096 bytes worth of x's + suffix
    assert len(sent_msg) <= MAX_LINE_BYTES + len("... [truncated]")


# --- BH-152: обрив зʼєднання не має лити трейсбеки в лог ---------------------
#
# У клієнта (Android) uplink перепідключався кожні 2–5 хвилин, і щоразу в лог
# ішло `BadNamespaceError: /managers is not a connected namespace` разом із
# `Task exception was never retrieved`. Причина: відправка йшла через
# `loop.create_task(sio.emit(...))` без нагляду, а перевірявся `connected`
# КЛІЄНТА, не готовність неймспейса.


class _NamespaceDropClient:
    """AsyncClient-заглушка: «підключений», але неймспейс уже відвалився."""

    def __init__(self, namespaces=None, fail=True):
        self.connected = True
        self.namespaces = namespaces if namespaces is not None else {}
        self._fail = fail
        self.sent = []

    async def emit(self, event, data, namespace=None):
        if self._fail:
            raise RuntimeError("/managers is not a connected namespace.")
        self.sent.append((event, data))

    async def disconnect(self):
        self.connected = False


def _client_with(sio):
    from src.services.log_uplink import LogUplinkClient
    c = LogUplinkClient.__new__(LogUplinkClient)
    c._sio = sio
    c._cfg = {"url": "https://example.invalid"}
    c._log = logging.getLogger("uplink-test")
    c._handler = None
    c._install_id = "i"
    c._install_secret = ""
    c._token_saver = None
    c._version = "0"
    c._tasks = set()
    c._diagnostics_cb = None
    return c


def test_connected_requires_the_namespace_not_just_the_transport():
    c = _client_with(_NamespaceDropClient(namespaces={}))
    assert c.connected is False, "неймспейс не піднятий — відправляти нікуди"

    c2 = _client_with(_NamespaceDropClient(namespaces={"/managers": "sid"}))
    assert c2.connected is True


def test_emit_during_a_drop_leaves_no_unretrieved_exception():
    """Виняток із відправки не має доходити до обробника циклу.

    Саме це й лило в лог `Task exception was never retrieved` з трейсбеком.
    Перша версія цього тесту була фікцією: вона перевіряла лише, що набір
    задач спорожнів — а `add_done_callback` спорожнює його й після падіння.
    Знайдено ревʼю, яке відтворило ваду й показало, що тест її не бачить.

    Тепер ставимо власний обробник винятків циклу — це той самий шлях, яким
    asyncio друкує ту помилку, — і вимагаємо, щоб він не спрацював.
    """
    import asyncio

    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=True)
    c = _client_with(sio)
    caught = []

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: caught.append(context)
        )
        c.emit("log", {"msg": "hello"})
        # Даємо задачі виконатись і збираємо її — саме на збиранні asyncio
        # і звітує про незатребуваний виняток.
        for _ in range(5):
            await asyncio.sleep(0)
        import gc
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert not caught, f"виняток дійшов до циклу: {caught}"


def test_failed_log_emit_goes_back_to_the_buffer():
    """Зірвана відправка логу мусить лишити запис у буфері.

    Знайдено ревʼю: найцінніший рядок — «uplink disconnected» — губився
    ЗАВЖДИ. Його пишуть у момент, коли неймспейс ще числиться живим, тож у
    буфер він не потрапляв, а відправка вже не вдавалась.
    """
    import asyncio

    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=True)
    c = _client_with(sio)
    h = SocketIOLogHandler(c)

    async def scenario():
        h.emit(_record("uplink disconnected", level=logging.WARNING))
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    assert len(h._buffer) == 1, "запис зник: ні відправлений, ні збережений"
    assert h._buffer[0]["msg"] == "uplink disconnected"


def test_buffer_drains_in_the_state_the_library_actually_gives_us():
    """`flush_buffer` мусить працювати в момент, коли його кличуть.

    Порядок у python-socketio: спершу наповнюється `namespaces` і кличеться
    наш обробник `connect` (а з нього — `flush_buffer`), і лише потім
    ставиться `connected = True` у клієнта. Тобто в цю мить прапорець
    клієнта ще `False`.

    Доти готовність визначалась саме по ньому — і буфер не зливався НІКОЛИ,
    на кожному реконекті. Записи лежали до межі 2000 і найстаріші тихо
    випадали (знайдено ревʼю, перевірено на живому сервері).
    """
    import asyncio

    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False)
    sio.connected = False  # саме той стан, що буває всередині on("connect")
    c = _client_with(sio)
    h = SocketIOLogHandler(c)
    h._buffer.append(_record("while offline"))

    assert c.connected is True, "готовність визначається неймспейсом, не прапорцем"

    async def scenario():
        # Саме в циклі: поза ним відправка тихо відкидається, і тест
        # проходив би від того, що буфер спорожнів, а не від доставки
        # (знайдено другим колом ревʼю).
        h.flush_buffer()
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    assert not h._buffer, "буфер не злився в тому стані, у якому його й зливають"
    assert sio.sent and sio.sent[0][1]["msg"] == "while offline", (
        "буфер спорожнів, але запис нікуди не пішов"
    )


def test_stop_really_cancels_emits_still_in_flight():
    """Перевіряємо СТАН задачі, а не те, що набір спорожнів.

    Перша версія перевіряла `not c._tasks` — а `stop()` чистить набір
    беззастережно, тож тест проходив і з прибраним `cancel()` (знайдено
    ревʼю).
    """
    import asyncio

    class _SlowClient(_NamespaceDropClient):
        async def emit(self, event, data, namespace=None):
            await asyncio.sleep(5)  # висить, поки не скасують

    sio = _SlowClient(namespaces={"/managers": "sid"}, fail=False)
    c = _client_with(sio)

    async def scenario():
        c.emit("log", {"msg": "x"})
        task = next(iter(c._tasks))
        await asyncio.sleep(0)
        await c.stop()
        assert task.cancelled(), "задачу не скасовано — лишилась висіти"
        assert not c._tasks

    asyncio.run(scenario())


def test_stop_does_not_orphan_the_log_it_writes_itself():
    """`stop()` не має губити рядок, який сам і породжує.

    Знайдено другим колом ревʼю: `disconnect()` кличе наш обробник
    `on("disconnect")`, той пише «uplink disconnected», і поки handler ще на
    root-логері, цей рядок породжує НОВУ задачу відправки — після того, як
    ми вже зібрали попередні. Вона лишалась без нагляду, а її запис падав у
    буфер уже відчепленого handler-а. Тобто зникав саме той рядок, заради
    якого requeue і робився.
    """
    import asyncio

    class _DisconnectLogsClient(_NamespaceDropClient):
        def __init__(self, client_holder, **kw):
            super().__init__(**kw)
            self._holder = client_holder

        async def disconnect(self):
            # Так робить бібліотека: обробник disconnect кличеться, поки
            # неймспейс ще числиться живим.
            await self._holder[0]._on_disconnect()
            self.connected = False
            self.namespaces = {}

    holder = []
    sio = _DisconnectLogsClient(holder, namespaces={"/managers": "sid"}, fail=True)
    c = _client_with(sio)
    holder.append(c)
    h = c.attach_handler_to_root()
    root = logging.getLogger()

    async def scenario():
        await c.stop()
        # Після stop() не лишається ні задач у дорозі, ні handler-а на логері.
        assert not c._tasks, "лишилась відправка без нагляду"
        assert h not in root.handlers, "handler не відчеплено"

    try:
        asyncio.run(scenario())
    finally:
        if h in root.handlers:
            root.removeHandler(h)


# ---------------------------------------------------------------------------
# PET-928 — stopping must also stop the library's own retry loop.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stopping_aborts_a_reconnect_that_is_already_in_flight():
    """A socket mid-reconnect used to come back AFTER we said it was off.

    `AsyncClient.disconnect()` closes a live connection, but it does not touch
    `_reconnect_task`. On shop wi-fi the connection drops all the time, so the
    ordinary case is that the day runs out — or support switches diagnostics
    off — while the library is between retries. The retry then slept out its
    backoff and connected again, with our handlers still bound, while the
    config said «off» and nothing held a handle on that client any more.

    This drives the REAL socketio client, because the bug lives in the
    difference between two of its methods; a fake `_sio` cannot show it.
    """
    import socketio

    from src.services.log_uplink import LogUplinkClient

    client = LogUplinkClient({"url": "https://x", "tenant": "t", "reconnect_delay": 1})
    sio = client._sio
    sio.reconnection_delay = 0.05
    sio.reconnection_delay_max = 0.05
    sio.randomization_factor = 0

    attempts = []

    async def never_connects(*a, **kw):
        attempts.append(1)
        raise socketio.exceptions.ConnectionError("unreachable")

    sio.connect = never_connects

    # The state the library reaches on its own when the network drops.
    sio.eio.state = "connected"
    await sio._handle_eio_disconnect("transport error")
    assert sio._reconnect_task is not None, (
        "precondition failed: no retry loop was started, so this test would "
        "pass without proving anything"
    )

    await asyncio.wait_for(client.stop(), timeout=5)

    settled = len(attempts)
    await asyncio.sleep(0.3)  # several backoff windows at 0.05s
    assert len(attempts) == settled, "the socket came back after stop()"
    assert sio._reconnect_task is None or sio._reconnect_task.done()


@pytest.mark.asyncio
async def test_stopping_drops_the_diagnostics_channel():
    """Commands must not be answerable on a connection we have given up on."""
    from src.services.log_uplink import LogUplinkClient

    client = LogUplinkClient({"url": "https://x", "tenant": "t", "reconnect_delay": 1})

    async def cb(cmd_id, cmd, args):
        return {"cmd_id": cmd_id, "ok": True}

    client.set_diagnostics_callback(cb)
    await asyncio.wait_for(client.stop(), timeout=5)

    emitted = []

    async def fake_emit(event, payload):
        emitted.append(payload)

    client._safe_emit = fake_emit
    await client._on_diagnostic({"cmd_id": "c1", "cmd": "shell", "args": {}})
    assert emitted and emitted[0]["ok"] is False


@pytest.mark.asyncio
async def test_a_drop_arriving_after_stop_does_not_start_a_new_retry_loop():
    """The library's read loop can report the drop after we have torn down.

    Aborting the retry loop that exists is not enough if a late disconnect
    event is still free to start a fresh one — the door would reopen by a
    different route than the one just closed.
    """
    from src.services.log_uplink import LogUplinkClient

    client = LogUplinkClient({"url": "https://x", "tenant": "t", "reconnect_delay": 1})
    sio = client._sio
    await asyncio.wait_for(client.stop(), timeout=5)

    sio.eio.state = "connected"  # what a live socket looks like when it drops
    await sio._handle_eio_disconnect("transport error")

    assert sio._reconnect_task is None, "a late drop started the retry loop again"


@pytest.mark.asyncio
async def test_stopping_survives_a_retry_cancelled_in_the_middle_of_connecting():
    """The retry can be cancelled while it is CONNECTING, not while it sleeps.

    That is the ordinary case, because a connect attempt does real work — DNS,
    TCP, TLS, the handshake — and takes time. The task then ends up *cancelled*
    rather than gracefully aborted, and re-awaiting a cancelled task raises
    `CancelledError`. It is a BaseException, so it escapes an `except
    Exception` and leaves `stop()` by the front door: the day watcher re-raises
    cancellation by design and would die for good, and the config would still
    say the diagnostics are on.
    """
    from src.services.log_uplink import LogUplinkClient

    client = LogUplinkClient({"url": "https://x", "tenant": "t", "reconnect_delay": 1})
    sio = client._sio
    sio.reconnection_delay = 0.01
    sio.reconnection_delay_max = 0.01
    sio.randomization_factor = 0

    inside_connect = asyncio.Event()

    async def connect_that_hangs(*a, **kw):
        inside_connect.set()
        await asyncio.Event().wait()  # suspended here when the cancel lands

    sio.connect = connect_that_hangs

    sio.eio.state = "connected"
    await sio._handle_eio_disconnect("transport error")
    await asyncio.wait_for(inside_connect.wait(), timeout=2)
    assert sio._reconnect_task is not None, "precondition: the retry must be mid-connect"

    # The assertion IS that this returns instead of raising.
    await asyncio.wait_for(client.stop(), timeout=5)

    assert sio._reconnect_task is None, "a cancelled task left behind for shutdown() to re-await"
    # And stopping twice must stay harmless — the watcher and the dashboard can
    # both reach this.
    await asyncio.wait_for(client.stop(), timeout=5)


@pytest.mark.asyncio
async def test_stopping_closes_a_transport_left_half_connected():
    """Engine.io up, socket.io handshake never finished.

    `shutdown()` checks `connected` (socket.io level) and the retry task, and
    this state is neither — so nothing closed the transport, and it could still
    complete its handshake and re-announce an install we had just switched off.
    """
    from src.services.log_uplink import LogUplinkClient

    client = LogUplinkClient({"url": "https://x", "tenant": "t", "reconnect_delay": 1})
    sio = client._sio
    closed = []

    async def fake_eio_disconnect(*a, **kw):
        closed.append(kw.get("abort", False))
        sio.eio.state = "disconnected"

    sio.eio.disconnect = fake_eio_disconnect
    sio.eio.state = "connected"
    sio.connected = False  # the handshake never completed

    await asyncio.wait_for(client.stop(), timeout=5)

    assert closed, "the half-open transport was left running"


# ---------------------------------------------------------------------------
# PET-1157 — a line logged OFF the loop's thread used to disappear.
#
# The scan of the network is the one thing the remote diagnostics were made
# for, and it is the one thing that cannot run on the loop: it is a blocking
# TCP sweep of a /24 and goes through `asyncio.to_thread`. Every line it wrote
# was in the machine's own bhm.log and in none of ours: the uplink was
# connected, so the handler did not buffer it, and the client swallowed the
# `RuntimeError` from `asyncio.get_running_loop()` without a word.
# ---------------------------------------------------------------------------


def _connected_client(sent):
    """A client that looks connected and records what it is asked to send."""
    from src.services.log_uplink import LogUplinkClient

    client = LogUplinkClient({"url": "https://x", "tenant": "t", "reconnect_delay": 1})
    # `connected` asks the namespace, not the socket's own flag.
    client._sio.namespaces = {"/managers": "sid-1"}

    async def fake_emit(event, data, namespace=None):
        sent.append((event, data))

    client._sio.emit = fake_emit
    return client


@pytest.mark.asyncio
async def test_a_line_logged_from_a_worker_thread_reaches_the_server():
    sent = []
    client = _connected_client(sent)
    client._loop = asyncio.get_running_loop()  # what `start()` remembers
    h = SocketIOLogHandler(client)

    await asyncio.to_thread(h.emit, _record("terminal discovery: scanning 1 subnet(s)"))
    await asyncio.sleep(0.05)  # the send is handed to the loop, not awaited

    assert [d["msg"] for _, d in sent] == ["terminal discovery: scanning 1 subnet(s)"]
    assert list(h._buffer) == [], "the line went through, nothing to keep"


@pytest.mark.asyncio
async def test_a_business_event_from_a_worker_thread_reaches_the_server():
    # `discovery_run` is emitted by the scan itself, from inside the thread.
    sent = []
    client = _connected_client(sent)
    client._loop = asyncio.get_running_loop()

    await asyncio.to_thread(client.emit_event, "discovery_run", hosts_scanned=254)
    await asyncio.sleep(0.05)

    assert [e for e, _ in sent] == ["event"]
    assert sent[0][1]["type"] == "discovery_run"
    assert sent[0][1]["hosts_scanned"] == 254


def test_a_line_with_no_loop_to_go_through_is_kept_instead_of_lost():
    """No loop at all — the uplink is not started yet, or already stopping.

    This is the case that used to lose the line in silence, and the one that
    must now end in the buffer: the uplink counts as connected, so the
    disconnected branch does not catch it.
    """
    sent = []
    client = _connected_client(sent)
    client._loop = None
    h = SocketIOLogHandler(client)

    h.emit(_record("terminal discovery: nothing answered"))

    assert sent == [], "there was no loop — nothing could have been sent"
    assert len(h._buffer) == 1
    assert h._buffer[0]["msg"] == "terminal discovery: nothing answered"
    assert h._deferred == 1


@pytest.mark.asyncio
async def test_what_waited_for_a_loop_is_sent_and_said_out_loud():
    """The kept line goes on the next flush, and the gap leaves a trace.

    Without the trace the next hole of this kind is again found only because
    somebody goes looking for it — this one took reading two logs side by side.
    """
    sent = []
    client = _connected_client(sent)
    client._loop = None
    h = SocketIOLogHandler(client)
    # From a worker thread, with no loop remembered yet: that is the state
    # a scan starting before the uplink is up runs into.
    await asyncio.to_thread(h.emit, _record("terminal discovery: TCP-open hosts"))
    assert h._deferred == 1
    assert sent == []

    client._loop = asyncio.get_running_loop()
    h.flush_buffer()
    await asyncio.sleep(0.05)

    msgs = [d["msg"] for _, d in sent]
    assert "terminal discovery: TCP-open hosts" in msgs
    said = [m for m in msgs if "had no event loop" in m]
    assert len(said) == 1, f"expected one line about the gap, got {msgs}"
    assert "1 log line(s)" in said[0]
    assert h._deferred == 0, "said once, not on every flush"


@pytest.mark.asyncio
async def test_starting_remembers_the_loop_the_threads_will_need():
    """The one line the whole fix stands on.

    Found by the review: every other test here sets `_loop` by hand, so
    deleting this from `start()` would leave them all green and put the defect
    straight back on a live install.
    """
    sent = []
    client = _connected_client(sent)
    assert client._loop is None

    async def no_connect(*a, **kw):
        return None

    client._sio.connect = no_connect
    await client.start("install-1", "1.0.8")

    assert client._loop is asyncio.get_running_loop()
    # And with only that, a line from a thread arrives.
    h = SocketIOLogHandler(client)
    await asyncio.to_thread(h.emit, _record("from the sweep"))
    await asyncio.sleep(0.05)
    assert [d["msg"] for _, d in sent] == ["from the sweep"]


@pytest.mark.asyncio
async def test_an_event_that_cannot_be_handed_over_says_so(caplog):
    """An event has no buffer of its own, so the only thing left is a word.

    Before, `discovery_run` from inside the scan thread disappeared exactly
    like the log lines did.
    """
    sent = []
    client = _connected_client(sent)
    client._loop = None

    with caplog.at_level(logging.WARNING, logger="uplink"):
        await asyncio.to_thread(client.emit_event, "discovery_run", hosts_scanned=254)

    assert sent == []
    assert any("discovery_run" in r.message for r in caplog.records), caplog.text


# The logs server verifies a per-install token in the handshake. The product
# server issues it; the manager keeps it in config.yaml and only passes it on.


@pytest.mark.asyncio
async def test_handshake_carries_the_saved_token_and_omits_it_when_none():
    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False)
    c = _client_with(sio)
    c._cfg["uplink_token"] = "tok-1"
    await c._on_connect()
    assert sio.sent[0][0] == "handshake"
    assert sio.sent[0][1]["uplink_token"] == "tok-1"
    assert "uplink_secret" not in sio.sent[0][1]

    c._cfg["uplink_token"] = ""
    sio.sent.clear()
    await c._on_connect()
    assert "uplink_token" not in sio.sent[0][1]


@pytest.mark.asyncio
async def test_a_new_token_is_sent_at_once_on_a_live_connection_only():
    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False)
    c = _client_with(sio)
    await c.update_token("tok-2")
    assert [e for e, _ in sio.sent] == ["handshake"]
    assert sio.sent[0][1]["uplink_token"] == "tok-2"

    sio.namespaces = {}
    sio.sent.clear()
    await c.update_token("tok-3")
    assert sio.sent == []
    assert c._cfg["uplink_token"] == "tok-3"


# PET-1731 — the install secret binds the install_id to this machine on the
# logs server, and the logs server renews the (now expiring) token over the
# socket.


@pytest.mark.asyncio
async def test_handshake_carries_the_install_secret_only_when_there_is_one():
    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False)
    c = _client_with(sio)
    c._install_secret = "s" * 43
    await c._on_connect()
    assert sio.sent[0][1]["install_secret"] == "s" * 43

    c._install_secret = ""
    sio.sent.clear()
    await c._on_connect()
    assert "install_secret" not in sio.sent[0][1]


@pytest.mark.asyncio
async def test_a_renewed_token_replaces_the_old_one_and_is_saved():
    c = _client_with(_NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False))
    c._cfg["uplink_token"] = "old"
    saved = []
    c._token_saver = saved.append
    await c._on_uplink_token({"uplink_token": "v2-0a1b2c3d-1800000000-" + "m" * 43, "expires_at": "2027-01-04T00:00:00.000Z"})
    assert c._cfg["uplink_token"] == "v2-0a1b2c3d-1800000000-" + "m" * 43
    assert saved == [c._cfg["uplink_token"]]


@pytest.mark.asyncio
async def test_a_token_renewed_after_expiry_is_sent_back_in_a_new_handshake():
    sio = _NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False)
    c = _client_with(sio)
    c._cfg["uplink_token"] = "expired"
    await c._on_uplink_token({"uplink_token": "fresh", "expires_at": "2027-01-04T00:00:00.000Z"})
    assert sio.sent == []
    await c._on_uplink_token({"uplink_token": "fresh-2", "rehandshake": True})
    assert [(e, d["uplink_token"]) for e, d in sio.sent] == [("handshake", "fresh-2")]


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{"uplink_token": 'a"b\nuplink: x'}, {"uplink_token": ""}, {"uplink_token": 5}, "v2-x", None])
async def test_a_malformed_renewed_token_is_ignored(data):
    c = _client_with(_NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False))
    c._cfg["uplink_token"] = "old"
    saved = []
    c._token_saver = saved.append
    await c._on_uplink_token(data)
    assert c._cfg["uplink_token"] == "old"
    assert saved == []


@pytest.mark.asyncio
async def test_a_renewed_token_that_cannot_be_saved_is_still_used(caplog):
    c = _client_with(_NamespaceDropClient(namespaces={"/managers": "sid"}, fail=False))

    def failing(_token):
        raise OSError("read-only")

    c._token_saver = failing
    await c._on_uplink_token({"uplink_token": "new"})
    assert c._cfg["uplink_token"] == "new"
    assert any("saving it failed" in r.message for r in caplog.records)


def test_the_install_secret_is_born_once_and_kept(tmp_path):
    from src.services.log_uplink import get_or_create_install_secret

    path = tmp_path / "install_secret.txt"
    first = get_or_create_install_secret(path)
    assert len(first) == 43
    assert get_or_create_install_secret(path) == first
    path.write_text("short", encoding="utf-8")
    replaced = get_or_create_install_secret(path)
    assert replaced != "short" and len(replaced) == 43
