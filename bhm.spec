# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build of barhandler-manager as ONE headless Windows exe.

Built on a `windows-latest` GitHub runner — see:
  - .github/workflows/build-exe-dev.yml  (manual test channel → `nightly` prerelease)
  - .github/workflows/publish.yml        (release channel → attached to the vX.Y.Z release)

`console=False` → no console window (behaves like the current `pythonw.exe`
headless run). No COLLECT step → single-file exe.

NOTE (expected CI iteration): the tricky bits are (a) libusb for pyusb on
Windows — we pip-install `libusb-package` in the workflow and `collect_all`
its DLL here, but the frozen backend may still need a small find-path shim;
(b) any uvicorn/engineio dynamic import PyInstaller under-collects. Network
printers/terminals work regardless; USB-in-frozen-exe is the thing most
likely to need a follow-up. Iterate via the manual `build-exe-dev` channel.
"""

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []

# Packages PyInstaller tends to under-collect (dynamic imports / data files):
#   uvicorn        — loop/protocol autoloaders
#   zeroconf       — mDNS discovery
#   escpos         — capabilities.json data file
#   engineio/socketio — the uplink client's async drivers
#   certifi        — CA bundle main.py points SSL at
#   libusb_package — ships the libusb-1.0 DLL pyusb's backend needs on Windows
#   ServiceManagement — pyobjc-шар, через який реєструється агент автозапуску
#       з бандла (BH-150). Лише на маку; на інших платформах collect_all просто
#       не знайде пакет і тихо пропустить.
for pkg in ("uvicorn", "zeroconf", "escpos", "engineio", "socketio",
            "certifi", "libusb_package", "ServiceManagement"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

# Noto fonts + assets. bitmap_render.py resolves `src/assets/fonts` relative
# to `src/`, so preserve that exact layout inside the bundle.
datas += [("src/assets", "src/assets")]

# Ship the VERSION file at the bundle root. server.py / system.py read it via
# `Path(__file__).resolve().parent.parent[/.parent] / "VERSION"`, which under a
# PyInstaller onefile build resolves to _MEIPASS — so without this the exe
# reports version "0.0.0" (the missing-file fallback). CI writes the real
# version into VERSION before building.
datas += [("VERSION", ".")]

# BH-158 — scripts/usb_probe.py теж їде в бандл. Віддалена діагностика й
# кнопка «USB-сканування» шукають його поруч із кодом (тобто в `_MEIPASS`),
# і без цього рядка в замороженій збірці USB-перевірка не працювала ніколи.
datas += [("scripts/usb_probe.py", "scripts")]

hiddenimports += [
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "engineio.async_drivers.aiohttp",
    # pywin32 — escpos.printer.Win32Raw imports win32print lazily; PyInstaller
    # can't see that, so pull the modules in explicitly (its hooks then bundle
    # pywintypes/pythoncom DLLs). No-op on the Windows build if unused.
    "win32print",
    "win32api",
    "win32con",
    "pywintypes",
    # EnumJobs returns the job's submit time as a pywintypes datetime, which
    # imports win32timezone at runtime; without it the spooler jobs cannot be
    # read in the frozen build.
    "win32timezone",
    # pyserial — serial/COM transport for USB terminals; list_ports has a
    # per-OS backend PyInstaller doesn't auto-detect.
    "serial",
    "serial.tools.list_ports",
    "serial.tools.list_ports_windows",
]

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "emulator"],  # emulator is a dev tool, not shipped
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="bhm",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,   # default %TEMP%; can be pinned to the install dir later
    console=False,         # headless — no console window
)

# macOS: wrap the single headless binary in a .app so it double-clicks and
# drags to /Applications. LSUIElement=True makes it a background agent (no
# Dock icon, no menu bar) — it's a server, not a window. Data lives in
# ~/.barhandler-manager (see src/config._app_dir), not inside the bundle,
# because /Applications isn't user-writable. CI signs the .app with a
# Developer ID, notarizes it and wraps it in a signed .pkg installer —
# scripts/mac_sign_and_package.sh plus scripts/mac_build_pkg.sh, called from
# the macos jobs in both workflows (BH-148, BH-150). The .dmg flavour is
# gone: dragging the bundle told nobody whether anything had happened.
import sys as _sys

if _sys.platform == "darwin":
    try:
        _ver = open("VERSION").read().strip() or "0.0.0"
    except Exception:
        _ver = "0.0.0"
    # macOS wants a numeric bundle version: a pre-release (2.3.0-beta.1) ships
    # as 2.3.0 here; the full version stays in the bundled VERSION file.
    _ver = _ver.split("-", 1)[0]
    app = BUNDLE(
        exe,
        # Імʼя ФАЙЛУ бандла, а не лише CFBundleName: Finder і тека Applications
        # показують саме його. Доти там стояло «BarhandlerManager» — назва, яку
        # людина в чужій студії прочитати не може (BH-150, знайдено власником
        # на живій установці).
        name="Device Handler.app",
        # BH-150 — без іконки macOS малює типову «виконуваний файл», і в
        # Applications застосунок виглядає як щось випадкове.
        icon="installers/device-handler.icns",
        bundle_identifier="com.goodpesik.barhandler-manager",
        info_plist={
            # Видима назва — «Device Handler», а не «Barhandler Manager»:
            # менеджер спільний для всіх продуктів (bar, fit, pets), і назва
            # одного з них на ньому збивала з пантелику. Технічні
            # ідентифікатори (bundle id, ім'я .app, лейбл LaunchAgent) НЕ
            # чіпаємо — на них тримається сумісність уже встановлених копій.
            "CFBundleName": "Device Handler",
            "CFBundleDisplayName": "Device Handler",
            "CFBundleShortVersionString": _ver,
            "CFBundleVersion": _ver,
            "LSUIElement": True,          # background agent — no Dock icon
            "NSHighResolutionCapable": True,
        },
    )
