#!/data/data/com.termux/files/usr/bin/env bash
# barhandler-manager installer for Android / Termux.
#
# Termux is a userland Linux on Android — `pkg` is its apt-equivalent.
# USB host access goes through `termux-usb` (requires the Termux:API
# add-on app from F-Droid). Service registration uses `termux-services`
# (sv-style supervision) instead of systemd.

set -euo pipefail

INSTALL_DIR="${HOME}/.barhandler-manager"
SERVICE_NAME="barhandler-manager"
FORCE=0

for arg in "${@:-}"; do
    case "$arg" in
        -f|--force|--upgrade) FORCE=1 ;;
    esac
done

say() { printf '\033[1;36m▸\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m⚠\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31m✗\033[0m %s\n' "$*" >&2; exit 1; }

# --- verified release download (filled in when the release is staged) --
# @@RELEASE_FETCH_SH@@

is_running() { curl -fsS --max-time 1 http://localhost:9999/health >/dev/null 2>&1; }

# «Процес менеджера живий?» — окремо від is_running, бо це РІЗНІ питання:
# /health не відповідає і поки процес тільки піднімається (на планшеті це
# 4+ секунди, а з холодним імпортом Pillow — до хвилини). Саме через змішування
# цих двох питань 13.09 інсталятор плодив другу копію (BH-151).
#
# pgrep може бути відсутній (procps не в базі Термукса) — тоді падаємо на `ps`,
# щоб перевірка не перетворилась тихо на «не працює».
manager_alive() {
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -f "$INSTALL_DIR/main.py" >/dev/null 2>&1
    else
        ps -A -o args= 2>/dev/null | grep -F "$INSTALL_DIR/main.py" | grep -qv grep
    fi
}
is_installed() { [ -x "$INSTALL_DIR/.venv/bin/python" ] && [ -f "$INSTALL_DIR/main.py" ]; }

# --- sanity check ----------------------------------------------------
if [ -z "${PREFIX:-}" ] || [ "$PREFIX" != "/data/data/com.termux/files/usr" ]; then
    die "this installer is Termux-only — use install.sh on regular Linux"
fi
say "platform: Android (Termux)"

# --- short-circuit if already installed ------------------------------
if is_installed && [ $FORCE -eq 0 ]; then
    if is_running; then
        say "Handler Device Manager is already installed and running at http://localhost:9999"
        say "    → re-run with --force to upgrade to the latest release"
        exit 0
    else
        say "installed but not running — starting it"
        # sv refuses with "unable to change to service directory" on a
        # fresh Termux session where runsv hasn't scanned yet; fall
        # straight to direct nohup spawn so the operator gets a
        # working manager, not a noise message.
        # `is_running` вище питає /health. Процес може бути ЖИВИЙ і просто ще
        # підніматись (на старому планшеті імпорт Pillow + zeroconf — до
        # хвилини), і тоді друга копія дає колізію на порті 9999: одна тримає,
        # другу runit піднімає по колу кожні 3 секунди. Саме це 13.09.2026
        # зривало платежі в барі — термінал показував суму й пікав, а сесію
        # обривало разом із копією, яку runit убивав.
        if manager_alive; then
            say "manager process is already running — waiting for it to answer"
        elif ! sv up "$SERVICE_NAME" 2>/dev/null; then
            warn "runit not ready — spawning manager directly"
            (
                cd "$INSTALL_DIR" && \
                nohup "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/main.py" \
                    > "$INSTALL_DIR/bhm.boot.log" 2>&1 &
                disown 2>/dev/null || true
            )
        fi
        # Wait up to 2 minutes for /health — Pillow import + zeroconf
        # spinup can take 30-60s on older Android hardware.
        WAIT=0
        printf '%s' "▸ waiting for server (0s)"
        while [ $WAIT -lt 120 ]; do
            if curl -fsS --max-time 2 http://localhost:9999/health >/dev/null 2>&1; then
                printf '\n'
                say "✓ running at http://localhost:9999 (took ${WAIT}s)"
                exit 0
            fi
            sleep 5
            WAIT=$((WAIT + 5))
            printf '\r▸ waiting for server (%ds)' "$WAIT"
        done
        printf '\n'
        warn "didn't answer within 120s — check $INSTALL_DIR/bhm.boot.log"
        exit 1
    fi
fi

# --- packages --------------------------------------------------------
# `pkg update` only refreshes the index; `pkg upgrade` actually pulls
# newer versions. Without the upgrade step, a freshly-flashed Termux
# install often ends up with libcurl built against an older libngtcp2
# than the one `pkg install` just pulled in, and the next curl call
# dies with:
#   CANNOT LINK EXECUTABLE ".../curl": cannot locate symbol
#   "ngtcp2_crypto_get_path_challenge_data2_cb" referenced by libcurl.so
# Upgrading first keeps the shared-library graph in sync.
say "updating Termux package index"
pkg update -y
say "upgrading existing Termux packages (keeps libcurl/libngtcp2 in sync)"
pkg upgrade -y
say "installing required Termux packages"
# Termux has no prebuilt Pillow wheel for android_arm64, so pip has to
# compile it from source. Pillow links against jpeg + png + zlib +
# freetype at build time — missing any of those gives:
#   RequiredDependencyException: jpeg
# (or png, zlib, freetype). We don't import Pillow ourselves, but
# python-escpos does (for image-based receipts / labels), so the install
# fails at pip step without these headers. Add them up front.
# procps — це `pgrep`/`pkill`. Термукс не завжди має їх у базі, а на них
# тримаються ДВІ речі: знесення старого процесу перед оновленням і перевірка
# «чи менеджер уже працює» перед запуском другої копії. Без них перевірка
# просто завжди «не працює» — тобто вертається баг 13.09 (BH-151), і мовчки.
pkg install -y \
    python rust binutils libusb termux-api termux-services procps \
    curl wget tar rsync \
    libjpeg-turbo libpng zlib freetype

# Termux occasionally still ships a curl that can't link even after an
# upgrade if the user interrupted a previous install. Reinstall the
# pair atomically so they're guaranteed to share an ABI.
# `curl --version` is enough: a curl that cannot link libcurl fails to start.
if ! curl --version >/dev/null 2>&1; then
    warn "curl can't link to libcurl — reinstalling libcurl + libngtcp2"
    pkg install -y --reinstall libcurl libngtcp2 curl || true
fi

# --- download release ------------------------------------------------
mkdir -p "$INSTALL_DIR"
# The release asset, not the branch archive: it is the published release.
# Its files sit at the archive root, so it is unpacked into its own folder.
# It is unpacked only after the verifier accepted the signed manifest and the
# archive's size and SHA-256 (see fetch_verified; curl with a wget fallback
# covers Termux's libcurl-ABI breakage).
TMP="$(mktemp -d)"
mkdir -p "$TMP/verify"
write_release_verifier "$TMP/verify"
RELEASE_VERIFY=(python -I "$TMP/verify/release_verify.py" --keys "$TMP/verify/release_keys.py")
RELEASE_FLOOR=""
if is_installed; then
    RELEASE_FLOOR="$(tr -d '[:space:]' < "$INSTALL_DIR/VERSION" 2>/dev/null || true)"
fi
fetch_verified barhandler-manager.tar.gz "$TMP" \
    || die "the release could not be verified (reason above) — nothing was installed or changed"
SRC_ROOT="$TMP/src"
mkdir -p "$SRC_ROOT"
tar -xzf "$TMP/barhandler-manager.tar.gz" -C "$SRC_ROOT"

# Preserve user config — but ONLY exclude from rsync when the file
# actually exists. On a fresh install $INSTALL_DIR has nothing, the
# blanket --exclude=config.yaml would drop the seed config from the
# release tarball, and main.py would crash with FileNotFoundError on
# config.yaml. Build the exclude list dynamically.
RSYNC_EXCLUDES=(--exclude='.venv')
for keep in config.yaml printers.json terminals.json; do
    if [ -f "$INSTALL_DIR/$keep" ]; then
        cp -a "$INSTALL_DIR/$keep" "$TMP/$keep.bak"
        RSYNC_EXCLUDES+=(--exclude="$keep")
    fi
done

rsync -a "${RSYNC_EXCLUDES[@]}" "$SRC_ROOT/" "$INSTALL_DIR/"

for keep in config.yaml printers.json terminals.json; do
    [ -f "$TMP/$keep.bak" ] && cp -a "$TMP/$keep.bak" "$INSTALL_DIR/$keep"
done
# The channel chosen with --channel (or the beta installer's own), written
# before the service starts so the manager reads it on boot.
save_release_channel

rm -rf "$TMP"

# --- venv + deps ------------------------------------------------------
# Termux bumps its default `python` (3.11 → 3.13 in mid-2026) every
# few months. A venv created against the old python keeps pointing at
# a binary that's been replaced; even when it still imports OK,
# subsequent `pip install` of pure-Python deps misses precompiled
# wheels and falls back to rust compilation. Easiest fix: recreate
# the venv when the system python's version no longer matches the
# venv's.
SYS_PY_VER="$(python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "?")"
VENV_PY_VER="?"
if [ -x "$INSTALL_DIR/.venv/bin/python" ]; then
    VENV_PY_VER="$("$INSTALL_DIR/.venv/bin/python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "?")"
fi
if [ -d "$INSTALL_DIR/.venv" ] && [ "$SYS_PY_VER" != "$VENV_PY_VER" ]; then
    warn "venv was built on Python $VENV_PY_VER but system has $SYS_PY_VER — recreating"
    rm -rf "$INSTALL_DIR/.venv"
fi
if [ ! -d "$INSTALL_DIR/.venv" ]; then
    say "creating virtualenv (Python $SYS_PY_VER)"
    python -m venv "$INSTALL_DIR/.venv"
fi

# pydantic-core / pyo3 / cryptography / uvloop all build native
# extensions when there's no wheel for the current android_arm64+CPython
# combo. maturin (the build backend for pydantic-core) refuses to
# proceed without ANDROID_API_LEVEL, killing the whole pip install
# midway and leaving uvicorn (and friends) unimported next boot.
# Termux's NDK target is 24 (Android 7); set it so cargo+maturin build.
# https://github.com/PyO3/maturin/issues/2225
export ANDROID_API_LEVEL=24
# uvloop's setup.py also reads this name in some versions:
export ANDROID_PLATFORM_VERSION=24

say "installing Python dependencies (this is the slow part on Android — Rust crates compile from source when wheels aren't published)"
"$INSTALL_DIR/.venv/bin/pip" install --upgrade pip >/dev/null
"$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements.txt"

# --- termux-services unit --------------------------------------------
SV_DIR="${PREFIX}/var/service/${SERVICE_NAME}"
mkdir -p "$SV_DIR/log"
cat > "$SV_DIR/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
cd ${INSTALL_DIR}
exec ${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/main.py
EOF
chmod +x "$SV_DIR/run"

cat > "$SV_DIR/log/run" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
exec svlogd -tt ${INSTALL_DIR}/log
EOF
chmod +x "$SV_DIR/log/run"
mkdir -p "$INSTALL_DIR/log"

# Stop any currently-running manager BEFORE starting a new one. On
# --force re-installs we've already swapped the code on disk, but the
# old Python process is still in memory holding the previous VERSION.
# Without this kill, `sv up` is a no-op (process already running) and
# the operator sees the old version forever.
sv down "$SERVICE_NAME" >/dev/null 2>&1 || true
pkill -f "$INSTALL_DIR/main.py" 2>/dev/null || true
# PET-971 — the offline service the manager runs (Node, its own name). -f:
# the kernel keeps only 15 characters of a process name, so -x never matches.
pkill -f device-handler-offline 2>/dev/null || true
# SIGTERM triggers uvicorn's graceful shutdown which can take 5+ seconds.
# Wait up to 10s for actual exit; SIGKILL fallback so the new process
# can bind port 9999.
for i in 1 2 3 4 5 6 7 8 9 10; do
    pgrep -f "$INSTALL_DIR/main.py" >/dev/null 2>&1 || break
    sleep 1
done
pkill -9 -f "$INSTALL_DIR/main.py" 2>/dev/null || true
pkill -9 -f device-handler-offline 2>/dev/null || true
sleep 1

# Enable + start. `sv` talks to `runsv` over named pipes inside
# $SV_DIR/supervise — but those pipes only exist once `runsvdir` (the
# scanner) has noticed the new service directory. On a fresh install
# that hasn't happened yet, and `sv up` prints the noisy:
#   fail: barhandler-manager: unable to change to service directory: ...
# Redirect ALL output (some sv versions write to fd 1 not fd 2) and
# tolerate the failure — we have a direct-spawn fallback below.
sv-enable "$SERVICE_NAME" >/dev/null 2>&1 || true
sv up "$SERVICE_NAME" >/dev/null 2>&1 || true

# Fallback: if runsv hasn't picked up the service yet (common on a
# fresh install — runsvdir starts at next shell login), spawn the
# Python directly via nohup so the manager is running RIGHT NOW. The
# user gets working software immediately; runit takes over on reboot.
#
# ЧОМУ ТУТ ДОВГЕ ОЧІКУВАННЯ, А НЕ `sleep 1`:
# 13.09.2026 у клієнта на планшеті працювали ДВІ копії менеджера. Одна
# тримала порт 9999, другу runit піднімав по колу кожні 3 секунди з
# `[Errno 98] address already in use`. Фронт при цьому то бачив менеджер,
# то ні, а платіж падав із «Manager terminal unavailable».
#
# Причина була саме тут: ми чекали ОДНУ секунду. Старт uvicorn на планшеті
# — 4+ секунди (видно в їхньому ж лозі), тож перевірка не встигала, і ми
# щоразу запускали другу копію поверх тієї, яку вже підняв runit.
#
# Тепер: чекаємо здоровʼя до 30 секунд, і перед запуском другої копії
# перевіряємо, чи процес узагалі є. Якщо є — не плодимо, хай доходить.
ANDROID_UP=0
for i in $(seq 1 30); do
    if curl -fsS --max-time 1 http://localhost:9999/health >/dev/null 2>&1; then
        ANDROID_UP=1
        break
    fi
    sleep 1
done

NEED_SPAWN=0
if [ "$ANDROID_UP" -eq 0 ]; then
    if manager_alive; then
        # Процес живий, просто ще піднімається. Друга копія тут зробила б рівно
        # ту колізію, через яку цей коментар і написаний.
        say "manager is starting up (supervised) — not spawning a second copy"
    else
        NEED_SPAWN=1
    fi
fi

if [ "$NEED_SPAWN" -eq 1 ]; then
    say "service supervisor not ready — spawning manager directly"
    # Run from $INSTALL_DIR so any code that reads config.yaml / VERSION
    # via cwd-relative paths still works (runit's `run` script also
    # does `cd ${INSTALL_DIR}` for the same reason).
    (
        cd "$INSTALL_DIR" && \
        nohup "$INSTALL_DIR/.venv/bin/python" "$INSTALL_DIR/main.py" \
            > "$INSTALL_DIR/bhm.boot.log" 2>&1 &
        disown 2>/dev/null || true
    )
fi

# Перевірка результату — ЗАВЖДИ, хай ми запускали копію самі чи лишили службі.
# Знайдено ревʼю: доти вона лежала всередині `if`, і гілка «процес живий» його
# проминала — скрипт друкував успіх і виходив 0, навіть якщо той процес назавжди
# завис і /health не відповів ні разу.
#
# Порівнюємо саме з VERSION, а не з будь-якою відповіддю: старий процес, який ще
# не добив SIGTERM, теж відповідає на /health і так може обдурити.
EXPECTED_VERSION="$(cat "$INSTALL_DIR/VERSION" 2>/dev/null | tr -d '[:space:]')"
VERSION_OK=0
WAIT=0
printf '%s' "▸ waiting for server (0s)"
while [ $WAIT -lt 120 ]; do
    RESP="$(curl -fsS --max-time 2 http://localhost:9999/health 2>/dev/null || true)"
    if [ -n "$EXPECTED_VERSION" ] && \
       echo "$RESP" | grep -q "\"version\":\"$EXPECTED_VERSION\""; then
        printf '\n'
        say "✓ v${EXPECTED_VERSION} running at http://localhost:9999 (took ${WAIT}s)"
        VERSION_OK=1
        break
    fi
    sleep 5
    WAIT=$((WAIT + 5))
    printf '\r▸ waiting for server (%ds)' "$WAIT"
done
# Дивимось на РЕЗУЛЬТАТ ПЕРЕВІРКИ ВЕРСІЇ, а не на «хтось відповідає на /health».
# Доти умова була `! is_running` — а стара копія, яка ще тримає порт, на /health
# відповідає. Тобто найгірший випадок (нова версія не піднялась, працює стара)
# не давав ані попередження: скрипт мовчки друкував успіх і виходив 0 (знайдено
# другим колом ревʼю). Це та сама пастка, про яку попереджає коментар вище.
if [ "$VERSION_OK" -eq 0 ]; then
    printf '\n'
    warn "v${EXPECTED_VERSION:-?} didn't answer within 120s — check $INSTALL_DIR/bhm.boot.log"
    warn "    tail -50 $INSTALL_DIR/bhm.boot.log"
    if is_running; then
        warn "    на порті 9999 щось відповідає — схоже, стара копія не завершилась"
    fi
fi

# --- helper scripts --------------------------------------------------
cat > "$INSTALL_DIR/start.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/env bash
if curl -fsS --max-time 1 http://localhost:9999/health >/dev/null 2>&1; then
    echo "✓ already running at http://localhost:9999"
    exit 0
fi
echo "▸ starting Handler Device Manager"
# /health не відповів — але процес може бути живий і ще підніматись. Друга
# копія дає колізію на порті 9999: одна тримає, другу runit піднімає по колу
# кожні 3 секунди, і платежі на терміналі зриваються (BH-151).
#
# Хелпер свій, бо це окремий файл: функції інсталятора тут недоступні. І з
# фолбеком на ps — без нього, коли в Термуксі немає procps, `pgrep` каже
# «не знайдено», перевірка тихо стає «не працює», і баг вертається (знайдено
# другим колом ревʼю: спершу тут стояв голий pgrep).
alive() {
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -f "$INSTALL_DIR/main.py" >/dev/null 2>&1
    else
        ps -A -o args= 2>/dev/null | grep -F "$INSTALL_DIR/main.py" | grep -qv grep
    fi
}
if alive; then
    echo "▸ manager process is already running — waiting for it to answer"
elif ! sv up $SERVICE_NAME 2>/dev/null; then
    echo "⚠ runit not ready — spawning manager directly"
    (
        cd $INSTALL_DIR && \\
        nohup $INSTALL_DIR/.venv/bin/python $INSTALL_DIR/main.py \\
            > $INSTALL_DIR/bhm.boot.log 2>&1 &
        disown 2>/dev/null || true
    )
fi
WAIT=0
printf '%s' "▸ waiting for server (0s)"
while [ \$WAIT -lt 120 ]; do
    if curl -fsS --max-time 2 http://localhost:9999/health >/dev/null 2>&1; then
        printf '\n'
        echo "✓ running at http://localhost:9999 (took \${WAIT}s)"
        exit 0
    fi
    sleep 5
    WAIT=\$((WAIT + 5))
    printf '\r▸ waiting for server (%ds)' "\$WAIT"
done
printf '\n'
echo "✗ didn't answer within 120s — check $INSTALL_DIR/bhm.boot.log"
echo "  tail -50 $INSTALL_DIR/bhm.boot.log"
exit 1
EOF
cat > "$INSTALL_DIR/stop.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/env bash
sv down $SERVICE_NAME && echo "▸ stopped"
EOF
cat > "$INSTALL_DIR/status.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/env bash
curl -fsS --max-time 1 http://localhost:9999/health 2>/dev/null \
    && echo && echo "✓ running" \
    || echo "✗ not reachable"
EOF
# update.sh: downloads the installer, verifies it with this install's own
# verifier, and only then runs it with --force (see write_update_helper).
# Termux prefix: the dashboard's Update button starts it with a stripped PATH.
write_update_helper "$INSTALL_DIR/update.sh" install-android.sh \
    '#!/data/data/com.termux/files/usr/bin/env bash' \
    "/data/data/com.termux/files/usr/bin:/data/data/com.termux/files/usr/bin/applets"

chmod +x "$INSTALL_DIR/start.sh" "$INSTALL_DIR/stop.sh" "$INSTALL_DIR/status.sh"

# --- USB note --------------------------------------------------------
cat <<EOF

╭──────────────────────────────────────────────────────────────╮
│  Installed under: ${INSTALL_DIR}
│  Logs:            ${INSTALL_DIR}/log/current
│                   ${INSTALL_DIR}/bhm.log (rotated app log)
│
│  Dashboard:       http://localhost:9999
│                   (open in any browser on the same device —
│                   shows printer / terminal status, live logs,
│                   "Check for updates" button)
│
│  Health check:    curl http://localhost:9999/health
│
│  USB hardware: Termux can talk to USB devices via the
│                'termux-usb' command (Termux:API app required).
│                When you plug a USB printer in for the first
│                time, Android pops up a permission dialog —
│                accept it and the manager will see the device.
│
│  Helpers (in install dir):
│   ${INSTALL_DIR}/start.sh
│   ${INSTALL_DIR}/stop.sh
│   ${INSTALL_DIR}/status.sh
│   ${INSTALL_DIR}/update.sh     ← fetches the latest release
│
│  Next steps:
│   1. Open Dashboard at http://localhost:9999 to verify it's up
│   2. In your POS web app: Settings → Integrations →
│      "Use device manager" → toggle ON
│   3. Click "Discover printers" / "Discover POS terminals"
╰──────────────────────────────────────────────────────────────╯
EOF
