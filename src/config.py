import sys
import yaml
from pathlib import Path


def _app_dir() -> Path:
    """Base directory for config + persistent data (printers.json,
    terminals.json, logs).

    Source run: the install root (parent of `src/`), so the manager works
    no matter where it's spawned from (launchctl / systemd / nohup).

    Frozen (PyInstaller onefile exe): `__file__` lives inside the temp
    `_MEIPASS` extraction dir, which is WIPED on every run — so config and
    data must live next to the .exe instead, or they'd vanish each restart
    (and there'd be no config.yaml on first run → FileNotFoundError).

    Windows: the directory that contains the .exe (its install dir under
    %LocalAppData%, which is user-writable).

    macOS (.app): the executable lives inside `Device Handler.app/
    Contents/MacOS/` — typically under /Applications, which ISN'T user-
    writable. So the mac build keeps its data in `~/.barhandler-manager`,
    the SAME place the curl|bash installer uses — the two installs share
    config/printers/terminals, and either can drive the machine.
    """
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            return Path.home() / ".barhandler-manager"
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_DIR = _app_dir()
# ПРАВИЛО ШЛЯХІВ (BH-158). Дві різні речі, і плутати їх не можна:
#
#   * РЕСУРС, спакований у збірку й доступний ТІЛЬКИ на читання — VERSION,
#     src/assets/fonts, scripts/. Його адресують відносно `__file__`: у
#     замороженій збірці це `_MEIPASS`, куди PyInstaller і розпаковує datas.
#   * РОБОЧІ ДАНІ, які треба пережити перезапуск — config.yaml, install_id.txt,
#     printers.json, terminals.json, bhm.log. Їх адресують ЛИШЕ через APP_DIR.
#
# Відносний до `__file__` шлях до робочих даних у замороженій збірці вказує в
# `_MEIPASS` — тимчасову теку, яку стирають на кожному запуску. Запис туди або
# падає (теки вже немає), або мовчки зникає при наступному старті. Саме так
# POST /system/uplink віддавав 500 у мак-застосунку, а install_id.txt
# народжувався новий на кожен рестарт.
# On a frozen mac .app APP_DIR is ~/.barhandler-manager, which may not exist
# on first launch (no prior curl|bash install) — create it so the config /
# registry writes below don't fail. Best-effort: a read-only location just
# falls through to in-memory defaults in load_config().
try:
    APP_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
# Backwards-compatible alias — some call sites imported this name.
_INSTALL_ROOT = APP_DIR

# Minimal default written on first run when no config.yaml exists yet
# (fresh frozen-exe install). Everything else has sane runtime defaults.
_DEFAULT_CONFIG = "server:\n  port: 9999\n"


def load_config(path: str = "config.yaml") -> dict:
    # Treat plain filenames as relative-to-APP_DIR, but honour absolute /
    # cwd-relative paths the caller provides explicitly (tests, alt configs).
    p = Path(path)
    if not p.is_absolute() and not p.exists():
        p = APP_DIR / p

    if not p.exists():
        # Fresh install (esp. the frozen exe on first launch): write a
        # minimal, operator-editable default next to the exe instead of
        # crashing. If the location is read-only (e.g. running from inside
        # _MEIPASS), fall back to in-memory defaults.
        try:
            p.write_text(_DEFAULT_CONFIG, encoding="utf-8")
        except OSError:
            return _finalize({})

    try:
        with open(p, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        cfg = {}
    return _finalize(cfg)


def _finalize(cfg: dict) -> dict:
    # `server.port` is indexed unconditionally in main.py — guarantee it.
    server = cfg.get("server") or {}
    server.setdefault("port", 9999)
    # For the frozen exe, default the data files next to the .exe so they
    # persist across restarts (source runs keep the historical cwd-relative
    # "printers.json"/"terminals.json" behaviour untouched).
    if getattr(sys, "frozen", False):
        server.setdefault("registry_path", str(APP_DIR / "printers.json"))
        server.setdefault("terminal_registry_path", str(APP_DIR / "terminals.json"))
    cfg["server"] = server

    # Uplink (remote log + diagnostics server) — config block is ALWAYS
    # populated with sane defaults so the dashboard can toggle the
    # connection at runtime without rewriting the file.
    #
    # Install identity on the logs server is keyed by the stable local
    # `install_id` UUID. The tenant fields below are the human-readable
    # label of WHO is logged in on this machine, auto-detected from the
    # PWA's X-Tenant-Id (appid) / X-Tenant-Name headers when the operator
    # clicks "Підключити". `tenant` is the legacy subdomain field, kept
    # for backward compatibility with older logs-server builds.
    uplink_cfg = (cfg.get("uplink") or {})
    cfg["uplink"] = {
        "enabled": bool(uplink_cfg.get("enabled", False)),
        "url": str(uplink_cfg.get("url") or "https://manager.barhandler.com"),
        "tenant": str(uplink_cfg.get("tenant", "")),
        "tenant_id": str(uplink_cfg.get("tenant_id", "")),
        "tenant_name": str(uplink_cfg.get("tenant_name", "")),
        "reconnect_delay": int(uplink_cfg.get("reconnect_delay", 2)),
        # PET-928 — when remote diagnostics were switched on, ISO-8601 UTC.
        # Empty while off. Read at boot so a restart does not hand the session
        # another full day.
        "enabled_at": str(uplink_cfg.get("enabled_at", "")),
        # Per-install token the product server issued for this install_id and
        # tenant_id. Sent in the uplink handshake; the logs server verifies it.
        "uplink_token": str(uplink_cfg.get("uplink_token", "")),
    }
    # PET-1718 — macOS only: hold off system sleep on mains power while the
    # manager runs. Off unless the operator switched it on in the dashboard.
    cfg["mac_keep_awake"] = cfg.get("mac_keep_awake") is True
    # install_id alone is enough to reach the install from the logs
    # server, so an enabled uplink no longer HARD-requires a tenant label
    # (it fills in as soon as the PWA pings the manager). We keep a soft
    # invariant only for fully-legacy configs that still rely on `tenant`.
    return cfg
