"""System management endpoints — update + version info + uplink toggle.

POST /system/update  — spawns update.sh as a detached process and returns
                       immediately. The manager will restart itself within
                       a few seconds as the installer replaces the code.
                       Anything downloaded for it is verified against the
                       signed release manifest first.
GET  /system/update/installer — the verified Windows installer, as a download.
GET  /system/uplink  — current uplink config + live connection status.
POST /system/uplink  — write a new uplink block into config.yaml and
                       SIGTERM self so the service manager respawns with
                       the new state.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import os
import logging
import platform
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

router = APIRouter()

IS_WIN = os.name == "nt"
# A frozen build is the standalone Windows .exe (PyInstaller). It has no
# .barhandler-manager checkout and no update.sh/.ps1 — it updates by
# downloading the latest installer and running it (see _build_update_argv).
FROZEN = bool(getattr(sys, "frozen", False))

from src.config import APP_DIR
from src.version import installed_version
from src.services.busy import busy_refusal
from src.services import release_download, update_check
from src.release_verify import ReleaseRejected

logger = logging.getLogger(__name__)

# Встановлений мак-застосунок (.dmg/.pkg), а не скриптова інсталяція й не вінда.
IS_MAC_APP_INSTALL = bool(getattr(sys, "frozen", False)) and sys.platform == "darwin"

_INSTALL_DIR = Path.home() / ".barhandler-manager"
# The exe has no ~/.barhandler-manager; keep its update.log next to the exe
# (APP_DIR), which the installer leaves in place across upgrades.
_UPDATE_LOG = (APP_DIR if FROZEN else _INSTALL_DIR) / "update.log"
# Скільки чекати, перш ніж питати, чи дитина ще жива. Команда оновлення
# починається з двосекундної паузи, тож цього досить, щоб відрізнити
# «стартувала» від «померла одразу», і замало, щоб людина помітила.
_DEAD_CHILD_GRACE_SECONDS = 0.4

# Прапорці запуску вінди — ЧИСЛАМИ: у `subprocess` їх немає на posix, тож
# навіть згадка `subprocess.CREATE_NO_WINDOW` падає на маку (і в тестах теж).
WIN_CREATE_NO_WINDOW = 0x08000000
WIN_CREATE_NEW_PROCESS_GROUP = 0x00000200
WIN_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
WIN_DETACHED_PROCESS = 0x00000008


# BH-176: on Windows the PERSON runs the installer; the manager never starts
# it. Starting it ourselves broke every time (silent mode hid the SmartScreen
# dialog, BH-161; the child died with the manager, BH-174; the new process
# could not take the port). PET-1736: the manager downloads the installer,
# verifies it against the signed release manifest, and the dashboard saves it
# from INSTALLER_ROUTE. Only a file that passed verification is ever served.
WIN_INSTALLER_NAME = "device-handler-setup.exe"
INSTALLER_ROUTE = "/system/update/installer"
# Verified release files live in the manager's own data folder.
_UPDATE_CACHE = APP_DIR / "updates"
# One update or installer download at a time: both write the same cache, and
# the file one of them verified must not change before it is used.
_update_lock = asyncio.Lock()
_UPDATE_IN_PROGRESS = "Оновлення вже виконується. Дочекайтеся його завершення."
_UPDATE_NOT_VERIFIED = (
    "Оновлення не встановлено: не вдалося завантажити або перевірити нову версію. "
    "Спробуйте пізніше; якщо помилка повториться, зверніться до служби підтримки."
)


def install_facts() -> dict:
    """PET-1117 — what the dashboard needs to know about THIS installation.

    BH-150: whether it is the installed mac app — the uninstall button is shown
    only where it really removes something. BH-176: where the dashboard saves
    the verified Windows installer from (INSTALLER_ROUTE) — empty where the
    manager updates itself (mac, the script install).

    These used to be answered by a `GET /version` of this router, which is
    mounted under `/system` and so lived at `/system/version`, where nobody
    asked: the dashboard asks the public `GET /version` (routes/version.py),
    so on Windows it never got the address and the uninstall button never
    appeared anywhere. The public route now carries these fields itself.
    """
    return {
        "mac_app_install": IS_MAC_APP_INSTALL,
        "update_download_url": INSTALLER_ROUTE if (IS_WIN and FROZEN) else None,
    }


def _mac_host_arch() -> str:
    """«silicon» або «intel» — архітектура МАШИНИ, не процесу.

    Знайдено ревʼю: `platform.machine()` віддає архітектуру процесу. Intel-збірка
    під Rosetta на Apple Silicon репортує x86_64 — і кнопка «Оновити» назавжди
    підсовувала б Intel-пакет, тобто машина лишалась би на трансляції довіку й
    сама б із цього не вибралась (а таке буває: перенесли користувача з
    Intel-мака через Migration Assistant або поставили не той пакет).

    `sysctl.proc_translated` = 1 означає «цей процес іде під Rosetta», а отже
    сам хост — arm64. Ключ існує лише на маку й лише під трансляцією, тож
    відсутність або помилка = не транслюємось.
    """
    try:
        translated = subprocess.run(
            ["sysctl", "-n", "sysctl.proc_translated"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        translated = ""
    if translated == "1":
        return "silicon"
    return "silicon" if platform.machine() == "arm64" else "intel"


def _win_script_path() -> Path:
    """Куди кладемо тіло оновлення. У TEMP, а не поруч із exe: там пише будь-хто
    без прав адміністратора.

    Імʼя унікальне на кожен запуск: кнопку тиснуть по кілька разів підряд (у
    полі так і було — три спроби за хвилину), і спільний файл означав би, що
    новий запис лягає під ноги тому PowerShell, який ще його читає.
    """
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return Path(tempfile.gettempdir()) / f"device-handler-update-{stamp}.ps1"


def _win_launcher(body: str) -> str:
    """BH-174 — як саме запускати PowerShell на вінді, щоб він дожив і лишив слід.

    Доти ми передавали все тіло через `-Command` і чекали, що вивід сам потрапить
    у `update.log` через успадкований дескриптор. У полі не потрапляло НІЧОГО:
    у лозі стояли самі наші заголовки, без жодного рядка PowerShell — навіть без
    першого `Write-Host`, тобто процес помирав раніше, ніж щось написав. Причина
    в парі «`DETACHED_PROCESS` + консольний хост»: дитина лишається зовсім без
    консолі, а `powershell.exe` без неї просто гине, і подивитись на це нікому —
    на процес ніхто не чекає.

    Тому: тіло пишемо у файл, а запускаємо його через `cmd`, і перенаправлення
    в лог робить САМ `cmd` (`>> "лог" 2>&1`). Тоді вивід лягає в лог незалежно
    від того, що там успадкувалось, а вікно ховає `CREATE_NO_WINDOW` (див.
    `trigger_update`) — замість `DETACHED_PROCESS`, який консоль і забирав.
    """
    script = _win_script_path()
    # With a BOM: Windows PowerShell 5.1 reads a BOM-less script in the ANSI
    # code page, and the body holds paths that may be non-ASCII (user name).
    script.write_text(body, encoding="utf-8-sig")
    inner = (
        f'powershell -NoProfile -ExecutionPolicy Bypass -File "{script}"'
        f' >> "{_UPDATE_LOG}" 2>&1'
    )
    # РЯДКОМ, а не списком. Список Python серіалізує через `list2cmdline`, і та
    # екранує внутрішні лапки бекслешем (`\"`) — за конвенцією C-рантайму. Але
    # `cmd.exe` бекслеш як екранування НЕ розуміє: він побачив би шлях
    # `\C:\…\update.ps1\` і не відкрив би ні скрипта, ні лога. Саме так фікс
    # і зламався б непоміченим (знайшло ревʼю).
    #
    # Зовнішня пара лапок потрібна: `cmd /c` за своїм правилом знімає ПЕРШУ й
    # ОСТАННЮ лапку рядка, і далі команда читається з нормальними парними
    # лапками навколо шляхів — тобто пробіли в «Program Files» переживають.
    return f'cmd.exe /c "{inner}"' 


# PowerShell reads each of these as a single quote, not only the ASCII one.
_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def _ps_quote(path: Path) -> str:
    """A PowerShell single-quoted literal of `path`: every character
    PowerShell takes for a single quote is doubled, so a profile folder like
    O\u2019Neil cannot end the literal early."""
    text = str(path)
    for quote in _PS_SINGLE_QUOTES:
        text = text.replace(quote, quote * 2)
    return "'" + text + "'"


def _ps_run_verified(path: Path, expected_sha256: str, *args: str) -> str:
    """PowerShell that reads script `path` once, runs it only if the SHA-256
    of exactly those bytes is `expected_sha256` (from the verified manifest),
    and runs it from its UTF-8 text (a leading BOM dropped), the way the
    installer-written update.ps1 runs the verified install.ps1: run as a file
    without BOM, Windows PowerShell 5.1 would read it in the ANSI code page.
    A mismatch (the file changed after the manager checked it) exits 1 and
    runs nothing."""
    run = " ".join([
        "& ([scriptblock]::Create([System.Text.Encoding]::UTF8.GetString($bytes).TrimStart([char]0xFEFF)))",
        *args,
    ])
    return "; ".join([
        f"$bytes = [System.IO.File]::ReadAllBytes({_ps_quote(path)})",
        "$actual = [System.BitConverter]::ToString("
        "[System.Security.Cryptography.SHA256]::Create().ComputeHash($bytes)).Replace('-', '')",
        f"if ($actual -ne '{expected_sha256}') "
        "{ Write-Host 'update: the installer changed after verification - nothing was run'; exit 1 }",
        run,
    ])


def _update_payload_name() -> Optional[str]:
    """The release file this installation updates from, or None when an
    installed update helper (update.sh / update.ps1, written by the
    installer) does the whole job itself."""
    if IS_MAC_APP_INSTALL:
        # BH-150: the mac app updates with ITS package, never with the script
        # install; the architecture is the machine's, see _mac_host_arch().
        return f"device-handler-{_mac_host_arch()}.pkg"
    if IS_WIN:
        return None if (_INSTALL_DIR / "update.ps1").exists() else "install.ps1"
    return None if (_INSTALL_DIR / "update.sh").exists() else "install.sh"


def _build_update_argv(
    verified: Optional[Path] = None, expected_sha256: Optional[str] = None,
) -> tuple[list[str] | str, str]:
    """Return the (argv, human-readable description) for the update command
    on this OS.

    `verified` is the file _update_payload_name() named, already checked
    against the signed manifest (see _verified_release_file); without it only
    the installed helper script runs. Nothing downloaded is executed here
    unless it went through that check first. On Windows the generated command
    also re-hashes the bytes it runs against `expected_sha256` (the manifest
    hash), closing the gap between the last check here and the read there.

    The 2-second sleep gives the HTTP response time to reach the browser
    before the manager restarts out from under it.
    """
    if IS_WIN:
        if verified is None:
            inner = f"Start-Sleep -Seconds 2; & {_ps_quote(_INSTALL_DIR / 'update.ps1')}"
        else:
            if not expected_sha256:
                raise ValueError("a verified installer runs only with its manifest hash")
            inner = f"Start-Sleep -Seconds 2; {_ps_run_verified(verified, expected_sha256, '-Force')}"
        return _win_launcher(inner), inner

    if IS_MAC_APP_INSTALL:
        if verified is None:
            raise ValueError("the mac app updates only from a verified package")
        # `open` hands the package to the system installer: progress and the
        # administrator prompt the user agent cannot give itself.
        cmd = f"sleep 2 && open {shlex.quote(str(verified))}"
        return ["bash", "-c", cmd], cmd

    if verified is None:
        cmd = f"sleep 2 && bash {shlex.quote(str(_INSTALL_DIR / 'update.sh'))}"
    else:
        cmd = f"sleep 2 && bash {shlex.quote(str(verified))} --force"
    return ["bash", "-c", cmd], cmd


def _accepted_sequence(request: Any) -> int:
    """The last manifest sequence the update checker accepted (0 without one),
    so the install path never takes a manifest older than the banner's."""
    state = getattr(getattr(request, "app", None), "state", None)
    sequence = getattr(getattr(state, "update_checker", None), "last_sequence", 0)
    return sequence if isinstance(sequence, int) else 0


def _update_channel(request: Any) -> str:
    """The release channel the update checker follows (stable or beta), so
    the update installs from the same channel the banner showed."""
    state = getattr(getattr(request, "app", None), "state", None)
    channel = getattr(getattr(state, "update_checker", None), "channel", None)
    if isinstance(channel, str):
        return channel
    config = getattr(state, "config", None)
    return update_check.configured_channel(config if isinstance(config, dict) else None)


def _note_install_started(request: Any, manifest: dict) -> None:
    """Tell the update checker which verified manifest is about to be
    installed, so the version it installs raises the rollback floor on its
    first start (see UpdateChecker.note_install_started)."""
    state = getattr(getattr(request, "app", None), "state", None)
    checker = getattr(state, "update_checker", None)
    if checker is not None:
        checker.note_install_started(manifest)


def _note_update_log(line: str) -> None:
    try:
        with _UPDATE_LOG.open("a") as fh:
            fh.write(f"{_dt.datetime.now().isoformat()} {line}\n")
    except OSError:
        pass


def _not_verified(name: str, e: ReleaseRejected) -> HTTPException:
    logger.warning("update refused: %s is not verified (%s)", name, e)
    _note_update_log(f"update: refused, {name} not verified - {e}")
    return HTTPException(
        status_code=502,
        detail={"code": "update_not_verified", "message": _UPDATE_NOT_VERIFIED},
    )


async def _decided_manifest(request: Any, name: str) -> dict:
    """The manifest fetched now that passed every acceptance rule for this
    installation: the release the update will install. Otherwise 502 (see
    _not_verified, `name` is what the refusal names)."""
    try:
        return await release_download.verified_manifest(
            installed_version(), min_sequence=_accepted_sequence(request),
            channel=_update_channel(request),
        )
    except ReleaseRejected as e:
        raise _not_verified(name, e) from None


async def _verified_release_file(request: Any, name: str) -> tuple[Path, dict, dict]:
    """Download (or reuse) release file `name` and return it with the verified
    manifest and the file's entry, only after a manifest fetched now passed
    every acceptance rule and the file matched it. Otherwise 502: nothing is
    run or offered, and the reason goes to the manager log and update.log.
    The caller checks the file against the entry again right before use."""
    manifest = await _decided_manifest(request, name)
    try:
        path = await release_download.verified_file(manifest, name, _UPDATE_CACHE)
    except ReleaseRejected as e:
        raise _not_verified(name, e) from None
    logger.info(
        "update file verified: %s of version %s (installed %s)", name, manifest["version"], installed_version(),
    )
    _note_install_started(request, manifest)
    return path, manifest, manifest["files"][name]


def _update_is_interactive() -> bool:
    """Чи оновлення чекає на ЛЮДИНУ, а не ставиться саме.

    Там, де ми ВІДКРИВАЄМО інсталятор (мак-застосунок із BH-150, вінда-збірка
    з BH-161), нічого не станеться доти, доки людина не пройде майстер і не
    дасть права. Скриптова інсталяція справді ставить усе сама.

    Це ознака для ТИХ, ХТО ВИКЛИКАЄ endpoint, а не текст для читання: і каса,
    і дашборд мусять вести себе по-різному в цих двох випадках, і розбирати
    для цього український рядок — те саме, що не мати ознаки взагалі.
    """
    return IS_MAC_APP_INSTALL or (IS_WIN and FROZEN)


def _update_started_message() -> str:
    """Що сказати людині, яка щойно натиснула «Оновити».

    Обіцяти «перезапуститься за ~30 секунд» там, де відкривається майстер, —
    неправда, і саме через таку неправду людина йде, а оновлення не
    відбувається.
    """
    if _update_is_interactive():
        return "Відкрився інсталятор — пройдіть його, і менеджер оновиться"
    return "Оновлення запущено — менеджер перезапуститься за ~30 секунд"


@router.post("/update")
async def trigger_update(request: Request) -> dict:
    """Spawn the platform updater fully detached from the manager so it
    survives the restart it triggers, and return immediately.

    Відмовляє з 409, поки менеджер посеред незворотної роботи — див.
    `busy_refusal`. Ця перевірка НЕ єдина: інсталятори питають те саме через
    `GET /busy` безпосередньо перед тим, як убивати процес, бо між натисканням
    кнопки й реальним `taskkill` може пройти скільки завгодно часу.

    Detachment differs per OS:
      * POSIX  — `start_new_session=True` (own session, survives the
        SIGTERM the installer sends the manager).
      * Windows — DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP, plus
        CREATE_BREAKAWAY_FROM_JOB so the updater leaves the Scheduled
        Task's job object. Without breakaway, stopping the manager task
        tree-kills this updater mid-flight. Some job configs forbid
        breakaway (CreateProcess fails); we retry without it in that case.

    stdout+stderr go to update.log (NOT DEVNULL) so a silent failure —
    an installer failing, launchctl/systemd refusing the reload, a missing
    dep — leaves the operator something to read instead of a frozen
    "Перезапуск…" button. Append-mode preserves earlier attempts.
    """
    busy = busy_refusal(request)
    if busy is not None:
        raise HTTPException(status_code=409, detail=busy)

    # BH-176: on Windows the manager starts nothing. It answers with the
    # address of the verified installer (see download_installer); the
    # dashboard saves it and the person runs it.
    if IS_WIN and FROZEN:
        return {
            "started": False,
            "interactive": True,
            "download_url": INSTALLER_ROUTE,
            "message": "Завантажте інсталятор і запустіть його — менеджер оновиться",
        }

    # A second press while an update (or an installer download) runs would
    # download into the same cache and start a second installer: refuse it.
    _refuse_while_updating("update")
    async with _update_lock:
        return await _start_update(request)


def _refuse_while_updating(what: str) -> None:
    """409 at once while another update or installer download holds
    _update_lock. No await stands between this check and the acquire."""
    if _update_lock.locked():
        logger.warning("%s refused: another update or installer download is running", what)
        raise HTTPException(
            status_code=409,
            detail={"code": "update_in_progress", "message": _UPDATE_IN_PROGRESS},
        )


async def _start_update(request: Request) -> dict:
    """The body of trigger_update, run under _update_lock."""
    # Guard: whatever will be run is downloaded and verified against the
    # signed manifest BEFORE any process starts; a failure answers 502.
    verified: Optional[Path] = None
    expected_sha256: Optional[str] = None
    payload = _update_payload_name()
    if payload is not None:
        verified, manifest, entry = await _verified_release_file(request, payload)
        # The download can take minutes: ask again right before the restart.
        busy = busy_refusal(request)
        if busy is not None:
            raise HTTPException(status_code=409, detail=busy)
        # Guard: the file is checked once more right before it is started.
        try:
            await release_download.recheck(verified, entry, payload)
        except ReleaseRejected as e:
            raise _not_verified(payload, e) from None
        expected_sha256 = entry["sha256"]
    else:
        # The installed helper fetches the release itself; it is pinned below
        # to the manifest decided here.
        manifest = await _decided_manifest(request, "release manifest")
        _note_install_started(request, manifest)
    target_version = manifest["version"]

    argv, desc = _build_update_argv(verified, expected_sha256=expected_sha256)

    try:
        _INSTALL_DIR.mkdir(parents=True, exist_ok=True)
        # Append header so the operator can tell separate attempts apart
        # in update.log when they bang the button multiple times.
        with _UPDATE_LOG.open("a") as fh:
            fh.write(
                f"\n=== update triggered {_dt.datetime.now().isoformat()} "
                f"(pid={os.getpid()}, version={installed_version()}) ===\n",
            )
            fh.write(f"cmd: {desc}\n")
            fh.flush()

        popen_kwargs: dict = dict(
            stdout=None,  # POSIX: нижче стає дескриптором лога
            stderr=subprocess.STDOUT,
            close_fds=True,
        )
        if IS_WIN:
            # BH-174 — БЕЗ `DETACHED_PROCESS`: він лишає дитину зовсім без
            # консолі, а `powershell.exe` без неї гине мовчки, не написавши
            # жодного рядка. `CREATE_NO_WINDOW` так само не показує вікна, але
            # консоль у процесу є.
            popen_kwargs["creationflags"] = (
                WIN_CREATE_NO_WINDOW
                | WIN_CREATE_NEW_PROCESS_GROUP
                | WIN_CREATE_BREAKAWAY_FROM_JOB
            )
            # Вивід у лог пише сам `cmd` (`>>` у команді): через успадкований
            # дескриптор він до лога не доходив.
            popen_kwargs["stdout"] = subprocess.DEVNULL
            popen_kwargs["stderr"] = subprocess.DEVNULL
        else:
            popen_kwargs["start_new_session"] = True
            # When the manager runs under launchd / systemd the inherited
            # PATH is the bare service-context one and doesn't include
            # Homebrew. install.sh prepends those prefixes itself now, but
            # set a sane PATH here too so anything that runs before
            # install.sh sources its own PATH still resolves brew/python3.
            popen_kwargs["env"] = {
                **os.environ,
                "PATH": (
                    "/opt/homebrew/bin:/opt/homebrew/sbin:"
                    "/usr/local/bin:/usr/local/sbin:"
                    + os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
                ),
            }

        # The installer and the update helpers refuse a signed manifest with
        # a lower sequence than the one this manager accepted last. This is
        # the current floor, not the target's sequence: a rollback needs a
        # sequence strictly above it. The target's sequence becomes the floor
        # when the installed version starts (promote_pending_install).
        popen_kwargs["env"] = {
            **popen_kwargs.get("env", os.environ),
            "BHM_MIN_SEQUENCE": str(_accepted_sequence(request)),
            # Pin: the installer and helpers take only these manifest bytes,
            # so a stale or replayed manifest served meanwhile is refused.
            "BHM_EXPECT_MANIFEST_SHA256": manifest[release_download.MANIFEST_SHA256],
            # The channel the decided manifest came from (a beta machine may
            # take a stable release): the installer and helpers read that
            # manifest, and the pin above only matches it. This does not
            # change the channel saved in config.yaml.
            "BHM_CHANNEL": manifest.get("channel") or _update_channel(request),
        }

        # BH-174 — на вінді дескриптор лога дитині НЕ віддаємо (вище стоїть
        # DEVNULL, а пише в лог сам `cmd`); цей рядок доти перекривав його
        # назад, скасовуючи те, що зробили трьома рядками вище.
        log_fh = _UPDATE_LOG.open("a")
        if not IS_WIN:
            popen_kwargs["stdout"] = log_fh
        proc: subprocess.Popen | None = None
        try:
            proc = subprocess.Popen(argv, **popen_kwargs)
        except OSError:
            # Breakaway can be refused by the job object — retry without
            # it rather than failing the whole update.
            if IS_WIN:
                popen_kwargs["creationflags"] = (
                    WIN_CREATE_NO_WINDOW | WIN_CREATE_NEW_PROCESS_GROUP
                )
                proc = subprocess.Popen(argv, **popen_kwargs)
            else:
                raise
        finally:
            # Popen dup'd the fd; close our handle so it doesn't leak.
            log_fh.close()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"не вдалось запустити оновлення: {exc}") from exc

    # BH-174 — «запущено» не має бути здогадом. Дитина, що вмирає одразу
    # (немає `powershell`, політика, відмова job-обʼєкта), виглядала точно так
    # само, як успішний старт: `Popen` не падає, а на процес ніхто не дивиться.
    # Тож даємо їй мить і питаємо код повернення: команда починається з
    # двосекундної паузи, тож жива дитина тут ще працює.
    await asyncio.sleep(_DEAD_CHILD_GRACE_SECONDS)
    rc = proc.poll() if proc is not None else None
    if rc is not None:
        try:
            with _UPDATE_LOG.open("a") as fh:
                fh.write(f"update: launcher exited immediately rc={rc}\n")
        except OSError:
            pass
        raise HTTPException(
            status_code=500,
            detail=f"оновлення не запустилось (код {rc}) — подивіться {_UPDATE_LOG}",
        )

    logger.info(
        "update started: installed %s, target %s", installed_version(),
        target_version or "the installed update helper",
    )
    message = _update_started_message()
    return {
        "status": "updating",
        "message": message,
        # `interactive: true` = відкрився майстер, і поки людина його не
        # пройде, версія не зміниться. Каса й дашборд читають саме це поле:
        # інакше кожен із них мусив би вгадувати стан за текстом повідомлення.
        "interactive": _update_is_interactive(),
        "log": str(_UPDATE_LOG),
    }


def _stream_and_close(handle):
    try:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            yield chunk
    finally:
        handle.close()


class _ClosingStreamingResponse(StreamingResponse):
    """Closes the served file as soon as the response ends, also when the
    client disconnects or the request is cancelled. Left to garbage
    collection, the open handle would block Windows from replacing the cached
    installer on the next download."""

    def __init__(self, handle, **kwargs):
        super().__init__(_stream_and_close(handle), **kwargs)
        self._handle = handle

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._handle.close()


@router.get("/update/installer")
async def download_installer(request: Request) -> StreamingResponse:
    """PET-1736: the Windows installer, served only after it matched a
    manifest that was downloaded and verified for this very request (a cached
    copy is checked again each time, a changed one is downloaded anew).
    Elsewhere the manager updates itself, so there is nothing to offer."""
    if not (IS_WIN and FROZEN):
        logger.warning("installer download refused: only the Windows app updates through a download")
        raise HTTPException(
            status_code=404,
            detail={
                "code": "installer_not_available",
                "message": "Інсталятор для завантаження доступний лише у Windows-версії менеджера.",
            },
        )
    # Same answer as /system/update while another download or update runs:
    # refused at once instead of a request that hangs until the lock frees.
    _refuse_while_updating("installer download")
    async with _update_lock:
        path, manifest, entry = await _verified_release_file(request, WIN_INSTALLER_NAME)
        version = manifest["version"]
        # Served from the very handle that was hashed: a file swapped under
        # the name afterwards does not change what the person gets.
        try:
            handle = await release_download.open_verified(path, entry, WIN_INSTALLER_NAME)
        except ReleaseRejected as e:
            raise _not_verified(WIN_INSTALLER_NAME, e) from None
    logger.info("verified installer of version %s offered for download", version)
    return _ClosingStreamingResponse(
        handle,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{WIN_INSTALLER_NAME}"',
            "Content-Length": str(entry["size"]),
        },
    )


# BH-150 — видалення мак-збірки.
#
# Власник просив, щоб установка поводилась як установка: інсталятор на
# повторному запуску каже «вже встановлено», а зняти менеджер можна кнопкою —
# не через термінал і не перетягуванням у корзину, після якого лишаються
# агент автозапуску й тека даних.
_MAC_APP = Path("/Applications/Device Handler.app")
# Назва бандла до BH-150. Видалення мусить знати обидві: у полі є інсталяції,
# поставлені під старою назвою, і лишити їх означає лишити робочий агент, який
# «повернe» менеджер при наступному вході.
_MAC_APP_LEGACY = Path("/Applications/BarhandlerManager.app")
_MAC_AGENT_LABEL = "com.goodpesik.barhandler-manager"
_MAC_AGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{_MAC_AGENT_LABEL}.plist"
_UNINSTALL_LOG = APP_DIR / "uninstall.log"

def _build_uninstall_script(purge_data: bool) -> str:
    """Команда видалення. Порядок кроків тут — не косметика.

    Спершу знімаємо агент і лише потім зносимо застосунок: `KeepAlive: true`
    підняв би його заново, якби файл зник раніше за plist, і ми отримали б
    процес без застосунку, який launchd безкінечно перезапускає.

    Теку даних зносимо ЛИШЕ на явну згоду: там конфіг і зареєстровані
    принтери, тобто робота, яку людина робила руками.
    """
    steps = [
        "sleep 2",
        f'launchctl bootout "gui/$(id -u)/{_MAC_AGENT_LABEL}" 2>/dev/null || true',
        f'rm -f "{_MAC_AGENT_PLIST}"',
        # Агент міг бути покладений трьома способами, і знімати треба всі:
        #   • у домівці — старий шлях і .dmg-установка;
        #   • у /Library/LaunchAgents — headless-установка пакетом (там нікого
        #     не було залогінено, тож агент поклали для всіх);
        #   • через SMAppService — агент із бандла; він зникає разом із
        #     застосунком, але system-плист треба прибрати руками.
        # rm у /Library потребує прав, яких у агента немає — тому `|| true`:
        # не змогли, то й не змогли, решта видалення має доробитись.
        f'rm -f "/Library/LaunchAgents/{_MAC_AGENT_LABEL}.plist" 2>/dev/null || true',
        f'rm -rf "{_MAC_APP}"',
        f'rm -rf "{_MAC_APP_LEGACY}"',
    ]
    if purge_data:
        steps.append(f'rm -rf "{APP_DIR}"')
    # Себе вбиваємо останнім: доти скрипт має доробити все інше. -f саме по
    # шляху бінарника в бандлі — щоб не влучити в скриптову інсталяцію, якщо
    # людина тримає обидві.
    # Обидві назви бандла: нова й та, під якою стоять інсталяції до BH-150.
    steps.append(
        'pkill -f "Device Handler.app/Contents/MacOS/bhm" 2>/dev/null || true; '
        'pkill -f "BarhandlerManager.app/Contents/MacOS/bhm" 2>/dev/null || true; '
        # PET-971 — the offline service the manager runs.
        'pkill -f device-handler-offline 2>/dev/null || true',
    )
    return " && ".join(steps[:-1]) + "; " + steps[-1]


@router.post("/uninstall")
async def trigger_uninstall(request: Request, purge_data: bool = False) -> dict:
    """Знести мак-збірку: агент автозапуску, застосунок і (за згодою) дані.

    Тільки для встановленої мак-збірки. Скриптову інсталяцію знімає її власний
    stop.sh/uninstall у ~/.barhandler-manager, а на вінді це робить Inno, тож
    підміняти їх звідси — шлях до половинчасто знесених інсталяцій.
    """
    if not IS_MAC_APP_INSTALL:
        raise HTTPException(
            status_code=400,
            detail="кнопка видалення працює лише для застосунку macOS з Applications",
        )

    # Знайдено ревʼю. Ключ API у нас статичний і лежить у відкритому репо, а
    # cors_origin_regex пускає будь-який сайт на *.web.app — Firebase Hosting
    # безкоштовний, тож «будь-який» тут буквальне. Досі найгірше, що можна було
    # зробити таким запитом, — надрукувати чек; тепер тут незворотне видалення,
    # тому окрема умова: якщо запит прийшов із чужої сторінки, відмовляємо.
    # Дашборд ходить із localhost або взагалі без Origin (curl), інструменти
    # діагностики — так само.
    origin = request.headers.get("origin")
    if origin and not re.match(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$", origin):
        raise HTTPException(
            status_code=403,
            detail="видалення можна запустити лише зі сторінки менеджера",
        )

    # BH-164, знайдено другим колом ревʼю: видалення робить той самий `pkill`,
    # що й оновлення, і так само незворотне — а перевірки зайнятості тут не було
    # взагалі. Кнопка видалення живе в дашборді й доступна посеред зміни: зняти
    # менеджер посеред оплати карткою означає списану картку, про яку каса не
    # дізнається ніколи. Ціна помилки тут навіть вища за оновлення, бо після
    # видалення менеджер не повернеться сам.
    busy = busy_refusal(request)
    if busy is not None:
        raise HTTPException(status_code=409, detail=busy)

    cmd = _build_uninstall_script(purge_data)
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with _UNINSTALL_LOG.open("a") as fh:
            fh.write(
                f"\n=== uninstall triggered {_dt.datetime.now().isoformat()} "
                f"(pid={os.getpid()}, purge_data={purge_data}) ===\n",
            )
            fh.write(f"cmd: {cmd}\n")
            fh.flush()
        log_fh = _UNINSTALL_LOG.open("a")
        try:
            # start_new_session — інакше скрипт помре разом із процесом, який
            # він же й убиває. Той самий прийом, що й в оновленні.
            subprocess.Popen(
                ["bash", "-c", cmd],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
            )
        finally:
            log_fh.close()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"не вдалось запустити видалення: {exc}") from exc

    return {
        "status": "uninstalling",
        "purge_data": purge_data,
        "message": (
            "Менеджер знімається — за кілька секунд він зникне з Applications"
            + (" разом із налаштуваннями" if purge_data else ", налаштування лишаються")
        ),
        "log": str(_UNINSTALL_LOG),
    }


# bhm.log is written next to the running app (APP_DIR) — the .exe's folder
# when frozen, the install root otherwise (which equals ~/.barhandler-manager
# for the Python install). boot/update logs are Python-install artifacts.
_LOG_SOURCES = {
    "bhm": APP_DIR / "bhm.log",
    "boot": _INSTALL_DIR / "bhm.boot.log",
    "update": _UPDATE_LOG,
}


@router.get("/logs")
async def read_log(source: str = "bhm", tail: int = 300) -> dict:
    """Return the last N lines of one of the manager's three log files.
    Dashboard surfaces these in a tabbed panel so the operator doesn't
    have to SSH in for routine diagnosis.

    - `bhm`    rotating app log (Python logger output: SSI flow, charges,
               errors)
    - `boot`   bhm.boot.log — stdout/stderr from the nohup-spawned
               process (uvicorn output, startup tracebacks, port-bind
               errors)
    - `update` ~/.barhandler-manager/update.log — what happened during
               the last dashboard-triggered update
    """
    path = _LOG_SOURCES.get(source)
    if path is None:
        raise HTTPException(
            status_code=400,
            detail=f"unknown log source '{source}' — pick one of {list(_LOG_SOURCES)}",
        )
    if not path.exists():
        return {"source": source, "path": str(path), "lines": [], "exists": False}
    tail = max(1, min(tail, 2000))
    try:
        text = path.read_text(errors="replace")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"can't read {path}: {exc}") from exc
    lines = text.splitlines()[-tail:]
    return {"source": source, "path": str(path), "lines": lines, "exists": True}


@router.post("/usb-probe")
async def usb_probe() -> dict:
    """Run the standalone USB diagnostic and return its output.

    Tells the operator whether libusb sees the printer at all and
    whether it reports the standard USB Printer Class (0x07) we
    filter on. Replaces the curl-and-paste workflow for "manager
    can't find my printer" tickets.

    BH-158 — тіло винесене в `src.services.diagnostics`: та сама перевірка
    доступна і кнопкою в дашборді, і віддаленою командою з сервера логів, і
    це має бути ОДИН код. Доти тут була своя копія, яка шукала скрипт та
    інтерпретатор у `~/.barhandler-manager/.venv` — тобто в мак-застосунку
    й у вінді не працювала ніколи.
    """
    from src.services.diagnostics import run_diagnostic

    result = await run_diagnostic("usb_probe", {})
    if not result.get("ok") and not result.get("output"):
        raise HTTPException(
            status_code=500, detail=result.get("error", "usb probe failed"),
        )
    return {
        "exit_code": 0 if result.get("ok") else 1,
        "stdout": result.get("output", ""),
        "stderr": result.get("error", "") or "",
    }


_DEFAULT_UPLINK_URL = "https://manager.barhandler.com"
_ORIGIN_HOST_RE = re.compile(r"^https?://([a-zA-Z0-9.\-]{1,253})(:\d+)?$")
# base64url of an HMAC-SHA256, no padding: 43 characters. Empty clears it.
_UPLINK_TOKEN_PATTERN = r"^[A-Za-z0-9_-]{0,128}$"


def _extract_tenant_from_origin(origin: str) -> Optional[str]:
    """`https://biergarten-lviv.barhandler.com` → `biergarten-lviv.barhandler.com`.
    Returns None for anything that doesn't look like a clean HTTPS origin."""
    m = _ORIGIN_HOST_RE.match(origin)
    return m.group(1) if m else None


class UplinkPayload(BaseModel):
    """POST /system/uplink body — just a toggle now. Tenant is auto-detected
    from the most recent PWA Origin seen by the manager (see server.py's
    `last_tenant_origin`); URL is hardcoded to manager.barhandler.com.
    Operator can override via direct config.yaml edit if they need a
    custom host.

    `uplink_token` is the per-install token the product server issued for
    this install_id and tenant_id. Omitted → the saved one stays, unless the
    tenant changed (a token signed for another tenant can never verify, so it
    is dropped)."""
    enabled: bool
    uplink_token: Optional[str] = Field(default=None, pattern=_UPLINK_TOKEN_PATTERN)


class UplinkTokenPayload(BaseModel):
    """POST /system/uplink/token body — replaces only the saved token."""
    uplink_token: str = Field(pattern=_UPLINK_TOKEN_PATTERN)


# BH-158 — РОБОЧІ дані, а не спакований ресурс: лише APP_DIR. Відносний до
# `__file__` шлях у мак-застосунку вказував у `_MEIPASS`, тож запис падав і
# перемикач uplink віддавав 500. Для скриптової інсталяції APP_DIR — це той
# самий корінь, що й раніше, тож поведінка не змінилась.
_CONFIG_PATH = APP_DIR / "config.yaml"

# Match an `uplink:` block (active or commented out) and consume all
# subsequent lines that belong to it: indented under `uplink:` (lines
# starting with whitespace), commented out (`#` lines), or blank. Stop at
# the next top-level non-comment key.
#
# Conservatively limited to the END of the file because `uplink:` is the
# last block by convention — the comment block immediately above
# `uplink:` (the documentation) is preserved by the leading anchor.
_UPLINK_BLOCK_RE = re.compile(
    r'(^|\n)(# Remote log uplink[^\n]*\n(?:#[^\n]*\n)*)?'
    r'(^|\n)(# )?uplink:[ \t]*\n'
    r'(?:(?:[ \t][^\n]*|#[^\n]*|[ \t]*)\n)*',
    re.MULTILINE,
)


def _render_uplink_block(
    enabled: bool,
    tenant: str,
    tenant_id: str = "",
    tenant_name: str = "",
    url: str = _DEFAULT_UPLINK_URL,
    enabled_at: str = "",
    uplink_token: str = "",
) -> str:
    # tenant_name may contain quotes/Cyrillic — YAML double-quoted scalar
    # only needs backslash + double-quote escaped.
    safe_name = tenant_name.replace("\\", "\\\\").replace('"', '\\"')
    return (
        "# Remote log uplink — managed by the dashboard. Toggle via\n"
        "# POST /system/uplink. Editing this block by hand is fine, but the\n"
        "# UI overwrites the entire block on each save, so any comments you\n"
        "# add INSIDE the block will be lost on the next toggle.\n"
        "# Identity: install_id.txt is the stable key; tenant_id (appid) and\n"
        "# tenant_name are the auto-detected label of whoever is logged in.\n"
        "uplink:\n"
        f"  enabled: {'true' if enabled else 'false'}\n"
        f"  url: \"{url}\"\n"
        f"  tenant: \"{tenant}\"\n"
        f"  tenant_id: \"{tenant_id}\"\n"
        f"  tenant_name: \"{safe_name}\"\n"
        # PET-928 — when it was switched on. Remote diagnostics let support
        # read logs and run commands on someone's machine, so it is not meant
        # to stay on: this is what the day-long life is counted from, and it
        # has to survive a restart or the clock would start again every boot.
        f"  enabled_at: \"{enabled_at}\"\n"
        # Issued by the product server for this install and tenant; the
        # logs server checks it in the handshake. Base64url, nothing to escape.
        f"  uplink_token: \"{uplink_token}\"\n"
        "  reconnect_delay: 2\n"
    )


def _replace_uplink_in_config(
    text: str,
    enabled: bool,
    tenant: str,
    tenant_id: str = "",
    tenant_name: str = "",
    url: str = _DEFAULT_UPLINK_URL,
    enabled_at: str = "",
    uplink_token: str = "",
) -> str:
    new_block = _render_uplink_block(
        enabled, tenant, tenant_id, tenant_name, url, enabled_at, uplink_token,
    )
    m = _UPLINK_BLOCK_RE.search(text)
    if m:
        # Preserve a blank line before the new block if there was one.
        prefix = text[:m.start()].rstrip() + "\n\n"
        suffix = text[m.end():]
        return prefix + new_block + ("" if not suffix.strip() else suffix)
    # No existing block — append.
    base = text.rstrip() + "\n\n"
    return base + new_block


def _rewrite_uplink_block(
    enabled: bool,
    tenant: str,
    tenant_id: str = "",
    tenant_name: str = "",
    url: str = _DEFAULT_UPLINK_URL,
    enabled_at: str = "",
    uplink_token: str = "",
) -> None:
    """Put a new uplink block into config.yaml, in one step.

    THE ONE PLACE config.yaml IS REWRITTEN. Both callers — the dashboard
    endpoint below and `persist_uplink_state` for the callers with no
    request behind them — go through here, because there is one decision
    to get right and it should not be made twice.

    Only the uplink block changes; the rest of the file is carried over
    as it was read, comments and all. The whole file still goes back to
    disk, though, and that is the risk this handles: writing over it in
    place truncates it first, so a power cut or a kill in the middle
    left a half-written config.yaml behind — and that file carries the
    server port, the API key the app authenticates with and the uplink
    tenant, so the manager came up on defaults and the shop dropped off
    the dashboard. The temporary file is in the same folder, so the
    rename stays on one filesystem and is therefore atomic. Same shape
    as the terminal and printer registries, `station_settings` and
    `offline_offer`.

    The bytes are forced to the disk before the rename, because the
    rename being atomic only says that the file is either the old one
    or the new one — not that the new one has reached the platter. A
    power cut right after can otherwise leave NTFS holding the new name
    over a zero-length file, which is the very loss the temporary file
    is here to prevent.

    UTF-8 on this half because `load_config` reads UTF-8 on the other:
    agreeing with each other is the whole requirement. Given the
    station's own code page instead, a Cyrillic shop label comes back as
    mojibake on a Ukrainian Windows and raises on a Western one, and a
    config.yaml that will not parse reads as a manager with no config at
    all — that is the bug review found in the terminal registry.
    Nothing is escaped on the way out: the block is rendered as text,
    not dumped by yaml, so the label is written as the letters it is.

    Raises on an OSError so the caller can decide what that is worth —
    for a shutdown it is worth a log line, not a refusal.
    """
    _rewrite_config(lambda text: _replace_uplink_in_config(
        text, enabled, tenant,
        tenant_id=tenant_id, tenant_name=tenant_name, url=url,
        enabled_at=enabled_at, uplink_token=uplink_token,
    ))


def _rewrite_config(change) -> None:
    """Read config.yaml, apply `change` to its text, write it back atomically
    (temporary file, fsync, rename). Every config.yaml writer goes through
    here — see `_rewrite_uplink_block` for why each step is there."""
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = (
        _CONFIG_PATH.read_text(encoding="utf-8")
        if _CONFIG_PATH.exists()
        else "server:\n  port: 9999\n"
    )
    new_text = change(text)
    tmp = _CONFIG_PATH.with_suffix(_CONFIG_PATH.suffix + ".tmp")
    # No `newline=` on purpose: this keeps the line endings the ones the
    # file has always had on each platform, so an operator editing the
    # file by hand sees nothing new. The reader translates either way.
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(new_text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, _CONFIG_PATH)


def persist_uplink_state(uplink: dict) -> None:
    """Write the uplink block to config.yaml from an already-updated dict.

    PET-928 — for the callers that have no request behind them: the day
    running out, an order from the server.
    """
    _rewrite_uplink_block(
        bool(uplink.get("enabled")),
        str(uplink.get("tenant", "")),
        tenant_id=str(uplink.get("tenant_id", "")),
        tenant_name=str(uplink.get("tenant_name", "")),
        url=str(uplink.get("url") or _DEFAULT_UPLINK_URL),
        enabled_at=str(uplink.get("enabled_at", "")),
        uplink_token=str(uplink.get("uplink_token", "")),
    )


@router.get("/uplink")
async def get_uplink(request: Request) -> dict:
    from src.services.log_uplink import get_or_create_install_id

    state = request.app.state
    cfg = getattr(state, "config", {})
    uplink_cfg = cfg.get("uplink", {})
    client = getattr(state, "uplink", None)
    # `last_tenant_origin` is populated by the request middleware in
    # src/server.py whenever a non-localhost Origin hits the manager.
    last_origin = getattr(state, "last_tenant_origin", "")
    detected_tenant = _extract_tenant_from_origin(last_origin) if last_origin else None
    return {
        "enabled": bool(uplink_cfg.get("enabled", False)),
        "url": uplink_cfg.get("url", ""),
        "tenant": uplink_cfg.get("tenant", ""),
        "tenant_id": uplink_cfg.get("tenant_id", ""),
        "tenant_name": uplink_cfg.get("tenant_name", ""),
        "connected": bool(client and client.connected),
        # What the product admin needs to ask its server for a token. The
        # token itself is never returned.
        "install_id": get_or_create_install_id(APP_DIR / "install_id.txt"),
        "has_uplink_token": bool(uplink_cfg.get("uplink_token")),
        "detected_tenant": detected_tenant,
        # Live identity from the most recent PWA ping — lets the dashboard
        # show who it will register as before the operator hits enable.
        "detected_tenant_id": getattr(state, "last_tenant_id", "") or None,
        "detected_tenant_name": getattr(state, "last_tenant_name", "") or None,
    }


@router.post("/uplink")
async def set_uplink(payload: UplinkPayload, request: Request) -> dict:
    """Toggle uplink on/off at runtime — no manager restart.

    Enabling: tenant is auto-detected from the most recent PWA Origin
    header. The config block is updated so the connection persists
    across restarts, and a `LogUplinkClient` is spun up RIGHT NOW —
    handler attached to root logger, socket.io connecting in the
    background.

    Disabling: stop the existing client (disconnect socket, detach log
    handler), clear the active singleton, write `enabled: false` to
    the config so a fresh boot doesn't reconnect.

    Both paths return synchronously — no SIGTERM, no respawn.
    """
    state = request.app.state
    cfg = getattr(state, "config", {})
    saved = cfg.get("uplink", {})

    if payload.enabled:
        # Preferred identity: explicit tenant headers captured from the
        # PWA (appid + display name). Fall back to a previously-saved
        # label, then to the legacy origin-derived subdomain. install_id
        # is the real key, so we never hard-fail on a missing label — it
        # fills in as soon as the app pings the manager once.
        tenant_id = getattr(state, "last_tenant_id", "") or saved.get("tenant_id", "")
        tenant_name = getattr(state, "last_tenant_name", "") or saved.get("tenant_name", "")
        last_origin = getattr(state, "last_tenant_origin", "")
        tenant = (
            (_extract_tenant_from_origin(last_origin) or "") if last_origin else ""
        ) or saved.get("tenant", "")
    else:
        tenant_id = saved.get("tenant_id", "")
        tenant_name = saved.get("tenant_name", "")
        tenant = saved.get("tenant", "")
    uplink_token = _token_to_keep(payload.uplink_token, tenant_id, saved)

    # PET-928 — the countdown starts now; switching off clears it.
    from datetime import datetime, timezone
    enabled_at = (
        datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        if payload.enabled
        else ""
    )

    # Persist to config.yaml so the next boot reflects this state. The file
    # may not be there at all: load_config() falls back to defaults held in
    # memory when it could not create one. That is no reason to fail the
    # toggle — the uplink block is written into an empty text, and the file
    # comes into being here.
    try:
        _rewrite_uplink_block(
            payload.enabled, tenant,
            tenant_id=tenant_id, tenant_name=tenant_name,
            enabled_at=enabled_at, uplink_token=uplink_token,
        )
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"can't write {_CONFIG_PATH}: {exc}",
        ) from exc

    # Update the in-memory config so subsequent /system/uplink GETs
    # reflect the new state without a restart.
    cfg.setdefault("uplink", {})
    cfg["uplink"]["enabled"] = payload.enabled
    cfg["uplink"]["tenant"] = tenant
    cfg["uplink"]["tenant_id"] = tenant_id
    cfg["uplink"]["tenant_name"] = tenant_name
    cfg["uplink"]["url"] = _DEFAULT_UPLINK_URL
    cfg["uplink"]["enabled_at"] = enabled_at
    cfg["uplink"]["uplink_token"] = uplink_token

    # Runtime toggle — start or stop the LogUplinkClient in place.
    from src.services.log_uplink import (
        LogUplinkClient, get_or_create_install_id, get_or_create_install_secret, set_active,
    )
    from src.services.diagnostics import make_callback

    existing = getattr(state, "uplink", None)

    if payload.enabled:
        # If a client is already there, just update its tenant (and
        # restart its socket so the handshake re-runs with the right
        # tenant), otherwise spin up a fresh one.
        if existing is not None:
            await existing.stop()
            existing.detach_handler_from_root()
        install_id_path = APP_DIR / "install_id.txt"
        install_id = get_or_create_install_id(install_id_path)
        version = installed_version()
        client = LogUplinkClient({
            "url": _DEFAULT_UPLINK_URL,
            "tenant": tenant,
            "tenant_id": tenant_id,
            "tenant_name": tenant_name,
            "uplink_token": uplink_token,
            "reconnect_delay": 2,
        })
        client.attach_handler_to_root()
        client.set_diagnostics_callback(make_callback(cfg, state))
        client.set_token_saver(renewed_token_saver(state))
        install_secret = get_or_create_install_secret(APP_DIR / "install_secret.txt")
        set_active(client)
        state.uplink = client
        asyncio.create_task(client.start(install_id, version, install_secret))
    else:
        # One door, one way to close it. This used to stop the client here by
        # hand, which made the dashboard switch a fourth shutdown path beside
        # the countdown, the boot check and the order from the server — four
        # copies of the same steps, free to drift apart. `shut_down` is
        # tolerant of «already off» and clears the singleton only while it
        # still points at the client it stopped.
        from src.services.uplink_life import shut_down

        await shut_down(state, cfg, "dashboard switch")

    return {
        "status": "saved",
        "message": (
            "uplink увімкнено" if payload.enabled else "uplink вимкнено"
        ),
        "uplink": {
            "enabled": payload.enabled,
            "tenant": tenant,
            "tenant_id": tenant_id,
            "tenant_name": tenant_name,
            "url": _DEFAULT_UPLINK_URL,
        },
    }


_KEEP_AWAKE_LINE_RE = re.compile(r"^mac_keep_awake:[^\n]*$", re.MULTILINE)


def replace_keep_awake_in_config(text: str, enabled: bool) -> str:
    """Set the top-level `mac_keep_awake` line; added at the top when absent
    (after `uplink:` it would sit inside the block the uplink rewrite owns)."""
    line = f"mac_keep_awake: {'true' if enabled else 'false'}"
    if _KEEP_AWAKE_LINE_RE.search(text):
        return _KEEP_AWAKE_LINE_RE.sub(line, text, count=1)
    header = "# macOS: keep the Mac on mains power awake (dashboard setting)\n"
    return header + line + "\n\n" + text


class KeepAwakePayload(BaseModel):
    enabled: bool


@router.get("/keep-awake")
async def get_keep_awake(request: Request) -> dict:
    from src.services import mac_keep_awake

    cfg = getattr(request.app.state, "config", {})
    return {
        "supported": mac_keep_awake.is_supported(),
        "enabled": cfg.get("mac_keep_awake") is True,
        "active": getattr(request.app.state, "keep_awake", None) is not None,
    }


@router.post("/keep-awake")
async def set_keep_awake(payload: KeepAwakePayload, request: Request) -> dict:
    """Turn «keep the Mac awake on mains power» on or off: saved to
    config.yaml for the next start and applied now, no restart."""
    from src.services import mac_keep_awake

    if not mac_keep_awake.is_supported():
        raise HTTPException(
            status_code=409,
            detail={"code": "keep_awake_unsupported", "message": "only macOS has this setting"},
        )
    try:
        _rewrite_config(lambda text: replace_keep_awake_in_config(text, payload.enabled))
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"can't write {_CONFIG_PATH}: {exc}",
        ) from exc
    state = request.app.state
    cfg = getattr(state, "config", None)
    if isinstance(cfg, dict):
        cfg["mac_keep_awake"] = payload.enabled
    state.keep_awake = mac_keep_awake.apply(getattr(state, "keep_awake", None), payload.enabled)
    return {"enabled": payload.enabled, "active": state.keep_awake is not None}


def _token_to_keep(presented: Optional[str], tenant_id: str, saved: dict) -> str:
    """The token to store after a toggle: the one sent with it, else the saved
    one while the tenant is unchanged. A token is signed for one install and
    one tenant, so a saved token of another tenant could never verify.
    A tenant that was not known yet (empty saved id) is not a change: a token
    saved before the tenant was first detected stays."""
    if presented is not None:
        return presented
    saved_tenant_id = saved.get("tenant_id", "")
    if not saved_tenant_id or tenant_id == saved_tenant_id:
        return str(saved.get("uplink_token", ""))
    return ""


def _save_uplink_token(state: Any, token: str) -> None:
    """Store a new uplink token in the live config and in config.yaml;
    nothing else in the block changes. A failed write leaves both as they
    were and raises the OSError."""
    cfg = getattr(state, "config", {})
    uplink = cfg.setdefault("uplink", {})
    previous = uplink.get("uplink_token", "")
    uplink["uplink_token"] = token
    try:
        persist_uplink_state(uplink)
    except OSError:
        uplink["uplink_token"] = previous
        raise


def renewed_token_saver(state: Any) -> Callable[[str], None]:
    """PET-1731 — the saver a LogUplinkClient uses for a token the logs
    server renewed (tokens expire after 30 days and are renewed before that)."""
    return lambda token: _save_uplink_token(state, token)


@router.post("/uplink/token")
async def set_uplink_token(payload: UplinkTokenPayload, request: Request) -> dict:
    """Replace only the saved uplink token; nothing else in the block changes.

    A running uplink client sends the handshake again on its live socket, so
    the logs server re-checks the connection without a reconnect.
    """
    state = request.app.state
    try:
        _save_uplink_token(state, payload.uplink_token)
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"can't write {_CONFIG_PATH}: {exc}",
        ) from exc
    import logging

    logging.getLogger("uplink").info(
        "uplink: token %s", "saved" if payload.uplink_token else "cleared",
    )
    client = getattr(state, "uplink", None)
    if client is not None:
        await client.update_token(payload.uplink_token)
    return {"status": "saved", "has_uplink_token": bool(payload.uplink_token)}


@router.get("/update-log")
async def read_update_log(tail: int = 200) -> dict:
    """Return the last N lines of update.log so the dashboard can show
    what happened to the last update attempt without making the operator
    SSH into the box. Cap at 1000 lines so a stuck loop can't fill the
    response."""
    if not _UPDATE_LOG.exists():
        return {"lines": [], "exists": False}
    tail = max(1, min(tail, 1000))
    # Read whole file (we cap log rotation elsewhere) and slice — simple
    # and avoids reverse-streaming complexity for a UI log.
    try:
        text = _UPDATE_LOG.read_text(errors="replace")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"can't read update log: {exc}") from exc
    lines = text.splitlines()[-tail:]
    return {"lines": lines, "exists": True}
