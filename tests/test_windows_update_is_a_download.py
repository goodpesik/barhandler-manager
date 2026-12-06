"""BH-176 — на вінді оновлення качає БРАУЗЕР, а не менеджер.

Ми тричі намагалися зробити це самі: завантажити інсталятор і запустити його
зі свого процесу. Щоразу ламалось по-новому — беззвучний режим і невидимий
діалог SmartScreen (BH-161), дитина, що вмирала разом із нами (BH-174), і
нарешті новий процес, який не міг зайняти порт, бо старий ще тримав його: у
дашборді лишалась стара версія, а кнопка пропонувала оновитись по колу.

Той самий файл, завантажений людиною з браузера й запущений руками, ставиться
без жодної з цих пригод — це й перевірив власник. Тож правило просте: на
замороженій вінда-збірці ми НІЧОГО не запускаємо, а віддаємо адресу файла.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.routes import system as system_routes
from tests._release_signing import serve_release


def _request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))


def _as_windows_exe(monkeypatch):
    monkeypatch.setattr(system_routes, "IS_WIN", True)
    monkeypatch.setattr(system_routes, "FROZEN", True)
    monkeypatch.setattr(system_routes, "IS_MAC_APP_INSTALL", False)


def test_the_manager_starts_nothing_on_windows(monkeypatch):
    """Головне: жодного процесу. Саме запуск інсталятора з-під менеджера й був
    джерелом усіх трьох попередніх поломок."""
    _as_windows_exe(monkeypatch)

    def _boom(*a, **kw):  # pragma: no cover — має не викликатись
        raise AssertionError("менеджер знову намагається запустити інсталятор")

    monkeypatch.setattr(system_routes.subprocess, "Popen", _boom)

    result = asyncio.run(system_routes.trigger_update(_request()))
    assert result["started"] is False
    assert result["download_url"] == system_routes.INSTALLER_ROUTE


def test_the_dashboard_is_told_where_to_download(monkeypatch, client):
    """PET-1117 — through HTTP, at the address the dashboard really asks.

    This check used to call the handler function directly, so it never saw that
    the handler was mounted at /system/version while the page asks /version:
    on Windows the address never reached the page."""
    _as_windows_exe(monkeypatch)
    payload = client.get("/version").json()
    assert payload["update_download_url"] == system_routes.INSTALLER_ROUTE
    # The public route still answers the version itself.
    assert "version" in payload


def test_other_systems_are_not_sent_to_a_download(monkeypatch, client):
    """Мак і скриптова інсталяція оновлюються самі — там адреси немає, інакше
    дашборд запропонував би людині вінда-інсталятор."""
    monkeypatch.setattr(system_routes, "IS_WIN", False)
    monkeypatch.setattr(system_routes, "FROZEN", True)
    payload = client.get("/version").json()
    assert payload["update_download_url"] is None


def test_the_mac_app_is_told_it_can_be_uninstalled(monkeypatch, client):
    """PET-1117 / BH-150 — the uninstall button is shown by `mac_app_install`
    of the same public /version; it never came, so the button never showed."""
    monkeypatch.setattr(system_routes, "IS_MAC_APP_INSTALL", True)
    assert client.get("/version").json()["mac_app_install"] is True
    monkeypatch.setattr(system_routes, "IS_MAC_APP_INSTALL", False)
    assert client.get("/version").json()["mac_app_install"] is False


def test_the_dashboard_asks_the_manager_before_it_downloads(client):
    """PET-1117 — the page goes through POST /system/update first, where a card
    payment in flight refuses the update (BH-164), and takes the installer's
    address from THAT answer. Reading it from /version let the page skip the
    refusal on Windows."""
    page = client.get("/").text
    start = page.index("async function doUpdate()")
    body = page[start:page.index("async function watchUpdate", start)]
    assert body.index('api("POST", "/system/update", true)') < body.index("res.download_url")
    assert "update_download_url" not in body


def test_a_payment_in_flight_still_blocks_the_button(monkeypatch):
    """BH-164 лишається: поки йде оплата карткою, людині не віддаємо навіть
    посилання — інсталятор вона відкриє за хвилину й знесе менеджер посеред
    обміну з терміналом."""
    _as_windows_exe(monkeypatch)
    monkeypatch.setattr(
        system_routes, "busy_refusal", lambda *a, **kw: {"message": "зайнято"}
    )
    with pytest.raises(Exception) as err:
        asyncio.run(system_routes.trigger_update(_request()))
    assert getattr(err.value, "status_code", None) == 409


# ─────────────────────────────────────────────────────────────────────────────
# PET-1736 — the installer the dashboard saves comes from the manager, and only
# after it matched a signed manifest verified for that very request.
# ─────────────────────────────────────────────────────────────────────────────

_INSTALLER = b"MZ verified installer bytes"


def _installer_route(monkeypatch, tmp_path):
    _as_windows_exe(monkeypatch)
    monkeypatch.setattr(system_routes, "_UPDATE_CACHE", tmp_path / "updates")
    monkeypatch.setattr(system_routes, "_UPDATE_LOG", tmp_path / "update.log")
    monkeypatch.setattr(system_routes, "installed_version", lambda *a: "2.3.0")
    return lambda: asyncio.run(system_routes.download_installer(_request()))


def _body(response) -> bytes:
    async def read():
        return b"".join([chunk async for chunk in response.body_iterator])
    return asyncio.run(read())


def test_an_installer_that_does_not_match_the_manifest_is_never_served(monkeypatch, tmp_path):
    get = _installer_route(monkeypatch, tmp_path)
    serve_release(
        monkeypatch, {system_routes.WIN_INSTALLER_NAME: _INSTALLER},
        served={system_routes.WIN_INSTALLER_NAME: b"MZ tampered bytes!!!!!!!!!!"},
    )

    with pytest.raises(HTTPException) as err:
        get()

    assert err.value.status_code == 502
    assert list((tmp_path / "updates").iterdir()) == [], "an unverified file stayed in the cache"


def test_a_changed_cached_installer_is_checked_again_and_replaced(monkeypatch, tmp_path):
    get = _installer_route(monkeypatch, tmp_path)
    cached = tmp_path / "updates" / system_routes.WIN_INSTALLER_NAME
    cached.parent.mkdir()
    cached.write_bytes(b"MZ swapped on disk after the last check")
    downloaded = serve_release(monkeypatch, {system_routes.WIN_INSTALLER_NAME: _INSTALLER})

    response = get()

    assert downloaded == [system_routes.WIN_INSTALLER_NAME]
    assert cached.read_bytes() == _INSTALLER
    assert _body(response) == _INSTALLER


def test_a_download_larger_than_the_manifest_size_is_cut_off(tmp_path):
    from src.release_verify import ReleaseRejected
    from src.services.release_download import write_capped

    async def chunks():
        for _ in range(3):
            yield b"x" * 10

    dest = tmp_path / "device-handler-setup.exe.part"
    with dest.open("wb") as out:
        asyncio.run(write_capped(chunks(), out, 30))
    assert dest.stat().st_size == 30
    with dest.open("wb") as out, pytest.raises(ReleaseRejected):
        asyncio.run(write_capped(chunks(), out, 29))


def _manifest_for(name: str, body: bytes) -> dict:
    import hashlib
    entry = {"path": f"releases/3.0.0/{name}", "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    return {"version": "3.0.0", "files": {name: entry}}


def test_a_second_download_cannot_touch_the_bytes_the_first_one_verified(monkeypatch, tmp_path):
    """Two downloads of the same file at once: the second one starts between
    the first one's check and its rename, and is served tampered bytes. The
    first must still store exactly the bytes it checked."""
    from src.release_verify import ReleaseRejected
    from src.services import release_download

    name = system_routes.WIN_INSTALLER_NAME
    manifest = _manifest_for(name, _INSTALLER)
    folder = tmp_path / "updates"
    bodies = iter([_INSTALLER, b"MZ tampered bytes!!!!!!!!!!"])

    async def download(_url, out, _max_bytes):
        out.write(next(bodies))

    real_verify = release_download._verify_written
    second: list = []

    async def verify_then_race(out, entry, label):
        await real_verify(out, entry, label)
        if not second:
            second.append("started")
            with pytest.raises(ReleaseRejected):
                await release_download.verified_file(manifest, name, folder)

    monkeypatch.setattr(release_download, "download", download)
    monkeypatch.setattr(release_download, "_verify_written", verify_then_race)

    target = asyncio.run(release_download.verified_file(manifest, name, folder))

    assert second == ["started"]
    assert target.read_bytes() == _INSTALLER
    assert sorted(p.name for p in folder.iterdir()) == [name], "a part file was left behind"


def test_a_cached_file_that_is_a_link_is_never_used(monkeypatch, tmp_path):
    """A link planted under the cached name would let whoever owns its target
    swap the file after the check; it is replaced by a real downloaded file."""
    from src.services import release_download

    name = system_routes.WIN_INSTALLER_NAME
    elsewhere = tmp_path / "elsewhere.exe"
    elsewhere.write_bytes(_INSTALLER)
    folder = tmp_path / "updates"
    folder.mkdir()
    (folder / name).symlink_to(elsewhere)
    downloaded = serve_release(monkeypatch, {name: _INSTALLER})

    target = asyncio.run(release_download.verified_file(_manifest_for(name, _INSTALLER), name, folder))

    assert downloaded == [name]
    assert not target.is_symlink() and target.read_bytes() == _INSTALLER
    assert elsewhere.read_bytes() == _INSTALLER


def test_a_cancelled_download_leaves_no_part_file_and_old_ones_are_swept(monkeypatch, tmp_path):
    """Every part file has a unique name, so one left behind is never reused:
    a cancelled download removes its own, and part files of downloads that
    died with the process are swept once they are older than any download."""
    import os
    import time
    from src.services import release_download

    name = system_routes.WIN_INSTALLER_NAME
    folder = tmp_path / "updates"
    folder.mkdir()
    stale = folder / f"{name}.dead.part"
    stale.write_bytes(b"left by a killed process")
    old = time.time() - 2 * release_download._STALE_PART_SECONDS
    os.utime(stale, (old, old))
    running = folder / f"{name}.running.part"
    running.write_bytes(b"another download in progress")

    async def cancelled_download(_url, out, _max_bytes):
        out.write(b"MZ half")
        raise asyncio.CancelledError

    monkeypatch.setattr(release_download, "download", cancelled_download)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(release_download.verified_file(_manifest_for(name, _INSTALLER), name, folder))

    assert sorted(p.name for p in folder.iterdir()) == [running.name]


def test_the_installer_handle_is_closed_when_the_client_disconnects(monkeypatch, tmp_path):
    get = _installer_route(monkeypatch, tmp_path)
    serve_release(monkeypatch, {system_routes.WIN_INSTALLER_NAME: _INSTALLER})
    response = get()
    handle = response._handle

    async def receive():
        await asyncio.get_running_loop().create_future()  # no message until cancelled

    async def send(message):
        if message["type"] == "http.response.body":
            raise OSError("client went away")

    # A loop that keeps running, like the server's: asyncio.run would close
    # the stream on exit and hide a handle left open.
    loop = asyncio.new_event_loop()
    try:
        with pytest.raises(Exception):
            loop.run_until_complete(
                response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send))
        # `response` still holds the stream: only an explicit close frees the file.
        assert handle.closed
    finally:
        handle.close()
        loop.close()


def test_an_installer_download_is_refused_at_once_while_an_update_runs(monkeypatch, tmp_path):
    get = _installer_route(monkeypatch, tmp_path)
    serve_release(monkeypatch, {system_routes.WIN_INSTALLER_NAME: _INSTALLER})

    async def while_locked():
        async with system_routes._update_lock:
            # A bound, not a sleep: a request that waits for the lock never ends.
            await asyncio.wait_for(system_routes.download_installer(_request()), timeout=5)

    with pytest.raises(HTTPException) as err:
        asyncio.run(while_locked())

    assert err.value.status_code == 409
    assert err.value.detail["code"] == "update_in_progress"


def test_a_verified_release_is_recorded_as_the_pending_install(monkeypatch, tmp_path):
    """The update checker learns which verified manifest is about to be
    installed, so that version raises the rollback floor on its first start;
    an unverified file records nothing."""
    from src.services.update_check import UpdateChecker

    _installer_route(monkeypatch, tmp_path)
    state = tmp_path / "update_state.json"
    request = _request()
    request.app.state.update_checker = UpdateChecker(current_version="2.3.0", state_path=state)

    serve_release(
        monkeypatch, {system_routes.WIN_INSTALLER_NAME: _INSTALLER},
        served={system_routes.WIN_INSTALLER_NAME: b"MZ tampered bytes!!!!!!!!!!"},
    )
    with pytest.raises(HTTPException):
        asyncio.run(system_routes._verified_release_file(request, system_routes.WIN_INSTALLER_NAME))
    assert not (tmp_path / "update_pending.json").exists()

    serve_release(monkeypatch, {system_routes.WIN_INSTALLER_NAME: _INSTALLER})
    _, manifest, _ = asyncio.run(system_routes._verified_release_file(request, system_routes.WIN_INSTALLER_NAME))
    assert UpdateChecker(current_version="3.0.0", state_path=state).last_sequence == 100

    # The pin handed to the installer is the hash of the manifest bytes served.
    import hashlib
    from src.services import release_download, update_check
    served, _sig = asyncio.run(update_check.fetch_signed_manifest("", ""))
    assert manifest[release_download.MANIFEST_SHA256] == hashlib.sha256(served).hexdigest()
