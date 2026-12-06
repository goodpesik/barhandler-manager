"""FastAPI app factory.

Lifespan owns the PrinterRegistry: load `printers.json` at startup, close
all open device handles on shutdown. Printers are NOT connected eagerly —
connections happen on the first print to that ID.
"""

import asyncio
import functools
from contextlib import asynccontextmanager
from pathlib import Path
import logging
import re

from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security.api_key import APIKeyHeader

from src.config import APP_DIR
from src.constants import DEFAULT_API_KEY
from src.devices.registry import PrinterRegistry
from src.devices.station_text import DeviceListNotStored
from src.devices.terminal_registry import TerminalRegistry
from src.routes import (
    dashboard, devices, drawer, fiscal_it, health, offline, print_routes, station, system, terminal,
    version,
)
from src.services.local_host_guard import LocalHostOnly
from src.services.origin_guard import REFUSAL_DETAIL as ORIGIN_REFUSAL, OriginPolicy
from src.services.cutover import strict_checks_enforced
from src.services.fiscal_pairing import FiscalPairings
from src.services.busy import BusyTracker, guard_critical
from src.services.station_settings import StationSettings
from src.services.offline_offer import OfflineOffer, offer_product
from src.services import work_journal as work_journal_service
from src.services.charge_claim import ChargeClaims
from src.services.terminals import printec
from src.services.work_journal import WorkJournal
from src.services.update_check import (
    UpdateChecker, configured_channel as configured_update_channel, default_state_path as default_update_state_path,
)
from src.version import installed_version

# Firebase Hosting sites our admin apps are deployed to (dev and production of
# Petshandler, Fitshandler and BarHandler). The browser may call the manager
# from `<site>.web.app` and `<site>.firebaseapp.com` of these sites only.
OUR_FIREBASE_SITES = (
    "petshandler-dev",
    "petshandler-production",
    "fitstudiocrm",
    "fitstudiocrm-production",
    "bar-handler",
    "barhandler-production",
)

# Custom-domain hosts our admin apps are served from (all live in DNS and
# serve the admin app). Every client of a product works on the same host;
# there are no per-client subdomains, so only these exact hosts are listed.
OUR_PRODUCT_HOSTS = (
    "work.petshandler.com",
    "app.petshandler.com",
    "work.barhandler.com",
    "work.fitshandler.com",
    "app.fitshandler.com",
    "work.fitstudiocrm.com",
    "app.fitstudiocrm.com",
)

logger = logging.getLogger(__name__)

API_KEY_HEADER = APIKeyHeader(name="X-Api-Key", auto_error=False)


def create_app(config: dict) -> FastAPI:
    # The handshake key is the embedded constant — `config.yaml` may
    # override it for shops running multiple isolated POS apps on one
    # host, but the default ships with every install.
    api_key = config["server"].get("api_key") or DEFAULT_API_KEY
    registry_path = Path(config["server"].get("registry_path", "printers.json"))
    registry = PrinterRegistry(path=registry_path)
    terminal_registry_path = Path(
        config["server"].get("terminal_registry_path", "terminals.json"),
    )
    terminal_registry = TerminalRegistry(path=terminal_registry_path)
    # PET-1087 — what the devices of this station did, and the device settings
    # the app leaves here. Both live beside the registries, for the same
    # reason: they belong to the machine, not to the browser that drives it.
    journal = WorkJournal(
        path=Path(config["server"].get("journal_path", APP_DIR / "work-journal.jsonl")),
    )
    # PET-1304 — the keys of the card operations this station has started, so
    # a repeat is recognised after a restart as well as during one. Beside the
    # registries and the journal, for the same reason: it belongs to the
    # machine that drives the terminal.
    charge_claims = ChargeClaims(
        path=Path(config["server"].get("charge_claims_path", APP_DIR / "charge-claims.json")),
    )
    station_settings = StationSettings(
        path=Path(config["server"].get("station_settings_path", APP_DIR / "app-settings.json")),
    )
    # Whether the client app offers offline mode (it is off on Petshandler's
    # production for now); the dashboard shows the mode only when it does.
    offline_offer = OfflineOffer(
        path=Path(config["server"].get("offline_offer_path", APP_DIR / "offline-offer.json")),
    )
    # FC-798 — each product's app says it for its own till (X-Offline-Product);
    # Petshandler's word stays in the file it always had.
    from src.services.offline_service import DEFAULT_PRODUCT, PRODUCTS

    offline_offers = {
        product: offline_offer if product == DEFAULT_PRODUCT
        else OfflineOffer(path=offline_offer.path.with_name(f"offline-offer-{product}.json"))
        for product in PRODUCTS
    }

    async def _printer_connect_watcher() -> None:
        """Connect-ONLY watcher — the safe inverse of the old heartbeat. Every
        15 s it OPENS any registered printer that isn't currently connected
        (get_device builds / reconnects the handle). It NEVER disconnects, so
        it can't kill a working printer the way the status-probe heartbeat did:
        a connected handle is left untouched; a printer that's off stays
        disconnected until it's powered on, then the next tick opens it (the
        dashboard flips to 'connected' on its own, no print needed). Runs once
        immediately so a printer is ready right after startup."""
        while True:
            for reg in registry.all_registrations():
                try:
                    await registry.get_device(reg.descriptor.id)
                except Exception:
                    pass
            await asyncio.sleep(15)

    # Read the installed VERSION once at startup — this is what the
    # operator's `update.sh` writes after a release. Don't re-read on
    # every request; if the file changes mid-flight the process is about
    # to restart anyway.
    current_version = installed_version()
    # Expose so health/version routes can fall back when the checker
    # hasn't started yet.
    config["version"] = current_version

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.config = config
        app.state.registry = registry
        app.state.terminal_registry = terminal_registry
        # BH-164 — що зараз не доведено до кінця. `/system/update` питає це
        # перед тим, як запустити інсталятор, який уб'є процес.
        app.state.busy = BusyTracker()
        registry.load()
        terminal_registry.load()
        app.state.work_journal = journal
        app.state.charge_claims = charge_claims
        app.state.station_settings = station_settings
        app.state.offline_offer = offline_offer
        app.state.offline_offers = offline_offers
        journal.load()
        # Read before the first charge can arrive: an operation that was in
        # flight when the process last stopped is read back as unresolved, and
        # a repeat of its key is refused rather than charged again.
        charge_claims.load()
        # The terminal's own ids of Printec operations, so a payment cut off
        # by a restart can still be looked up on the terminal afterwards.
        printec.use_recovery_file(
            Path(config["server"].get("printec_recovery_path", APP_DIR / "printec-recovery.json")),
        )
        station_settings.load()
        for offer in offline_offers.values():
            offer.load()
        # The device layer records through the module singleton, so it does not
        # have to be handed the journal down every call path.
        work_journal_service.set_active(journal)
        connect_watcher = asyncio.create_task(
            _printer_connect_watcher(), name="printer-connect",
        )

        # BH-182 — the frozen build runs from the system temp folder, which
        # the OS cleans of files untouched for days; keep ours fresh.
        from src.services.extract_keeper import extraction_dir, keep_extraction_alive

        extract_root = extraction_dir()
        extract_keeper = (
            asyncio.create_task(keep_extraction_alive(extract_root), name="extract-keeper")
            if extract_root
            else None
        )

        update_checker = UpdateChecker(
            current_version=current_version, state_path=default_update_state_path(),
            channel=configured_update_channel(config),
        )
        logger.info("update check: release channel %s", update_checker.channel)
        app.state.update_checker = update_checker
        update_task = asyncio.create_task(
            update_checker.run_forever(), name="update-check",
        )

        # Optional uplink — streams logs + business events to the central
        # barhandler-manager-logs server. Fully opt-in via config.yaml.
        uplink = None
        uplink_cfg = config.get("uplink", {})

        # PET-928 — remote diagnostics live one day, counted from when they
        # were switched on rather than from this boot: a restart must not hand
        # the session another day. Decided BEFORE the client is built, because
        # a socket that has been told to connect cannot reliably be told to
        # stop again — `disconnect()` on a client that has not connected yet
        # does nothing, and the scheduled `start()` goes on to connect anyway,
        # leaving a live session nobody has a handle on.
        from src.services.uplink_life import expire_if_due, watch

        if uplink_cfg.get("enabled") and await expire_if_due(app.state, config):
            uplink_cfg = config.get("uplink", {})

        if uplink_cfg.get("enabled"):
            from src.services.log_uplink import (
                LogUplinkClient, get_or_create_install_id, get_or_create_install_secret, set_active,
            )
            from src.routes.system import renewed_token_saver
            # BH-158 — робочі дані живуть в APP_DIR. Відносний до `__file__`
            # шлях у замороженій збірці вказує в `_MEIPASS`, який стирають на
            # кожному запуску: install_id народжувався б новий щоразу, і
            # сервер логів бачив би нову інсталяцію після кожного рестарту.
            install_id_path = APP_DIR / "install_id.txt"
            install_id = get_or_create_install_id(install_id_path)
            version = installed_version()
            uplink = LogUplinkClient(uplink_cfg)
            uplink.attach_handler_to_root()
            from src.services.diagnostics import make_callback
            uplink.set_diagnostics_callback(make_callback(config, app.state))
            # PET-1731 — the logs server renews the token over the socket.
            uplink.set_token_saver(renewed_token_saver(app.state))
            install_secret = get_or_create_install_secret(APP_DIR / "install_secret.txt")
            set_active(uplink)
            app.state.uplink = uplink
            asyncio.create_task(uplink.start(install_id, version, install_secret))

        uplink_watch = asyncio.create_task(watch(app.state, config))

        # PET-971 — the offline services. Only a build that ships a product's
        # runtime runs its service; everywhere else there is nothing to start.
        # FC-798 — one supervisor per product (Petshandler, FitStudioCRM),
        # each on its own port and data folder.
        from src.services.offline_service import OfflineService, node_path, runtime_dir
        from src.services.offline_state import current_config

        offline_services: dict = {}
        offline_tasks: list = []
        for product in PRODUCTS:
            if not node_path(runtime_dir(product)).exists():
                continue
            service = OfflineService(functools.partial(current_config, product), product=product)
            offline_services[product] = service
            name = "offline-service" if product == DEFAULT_PRODUCT else f"offline-service-{product}"
            offline_tasks.append(asyncio.create_task(service.run_forever(), name=name))
        app.state.offline_services = offline_services
        if DEFAULT_PRODUCT in offline_services:
            app.state.offline_service = offline_services[DEFAULT_PRODUCT]

        yield
        for service in offline_services.values():
            await service.stop()
        for task in offline_tasks:
            task.cancel()
        # Their outcomes are read here, at shutdown, not lost to the GC.
        for outcome in await asyncio.gather(*offline_tasks, return_exceptions=True):
            if isinstance(outcome, Exception):
                logger.warning("offline service task ended with %r", outcome)
        uplink_watch.cancel()
        if extract_keeper is not None:
            extract_keeper.cancel()

        if uplink is not None:
            await uplink.stop()
        await update_checker.stop()
        update_task.cancel()
        connect_watcher.cancel()
        work_journal_service.set_active(None)
        await registry.disconnect_all()

    app = FastAPI(title="Handler Device Manager", version=installed_version(default="unknown"), lifespan=lifespan)

    # CORS — the browser drives this service directly from the
    # BarHandler/FitStudio web apps (and from any future local web UI).
    # Only the pages listed here may read the answers; the X-Api-Key check
    # below refuses every acting request that does not carry the key.
    cors_origins = config["server"].get("cors_origins") or [
        "http://localhost:4115",      # bar-handler-app dev server
        "http://localhost:4200",      # generic Angular default
        "http://localhost:8080",
    ]
    # Default regex covers:
    #  - the Firebase Hosting sites our admin apps are deployed to, by exact
    #    name (default `.web.app` and `.firebaseapp.com` URLs). Any other
    #    Firebase site is refused: anyone can publish one there for free, and
    #    the API key below ships in public code, so it cannot be the only gate.
    #  - the exact admin hosts of our products (OUR_PRODUCT_HOSTS); any other
    #    subdomain of our domains is refused
    #  - localhost / 127.0.0.1 on any port via http or https (dev servers, the
    #    offline till, Capacitor Android wrappers on `https://localhost`)
    #  - capacitor://localhost (Capacitor 4+ native bridge)
    # Operators can still override with their own cors_origin_regex in
    # config.yaml.
    firebase_sites = "|".join(re.escape(site) for site in OUR_FIREBASE_SITES)
    product_hosts = "|".join(re.escape(host) for host in OUR_PRODUCT_HOSTS)
    # Our products' admin pages alone: the pages that may pair a browser for
    # fiscal signing (PET-1728). Not operator-configurable, unlike the list.
    product_pages = (
        rf"https://({firebase_sites})\.(web\.app|firebaseapp\.com)"
        rf"|https://({product_hosts})"
    )
    cors_origin_regex = config["server"].get("cors_origin_regex") or (
        r"^("
        r"https?://localhost(:\d+)?"
        # PET-996 — the offline till is served from 127.0.0.1:9898 (it
        # listens on IPv4 loopback only), and it prints through this
        # manager; without this its preflight got 400 and nothing printed.
        r"|https?://127\.0\.0\.1(:\d+)?"
        r"|capacitor://localhost"
        rf"|{product_pages}"
        r")$"
    )
    # NB: `allow_credentials=True` + `allow_headers=["*"]` is invalid
    # per the CORS spec — wildcard `Access-Control-Allow-Headers` is
    # only permitted when credentials are NOT in play. Starlette
    # silently rejects preflights from some clients (observed on
    # Android Chrome inside an emulator) when this combo is set,
    # surfacing as "HTTP status of preflight request didn't indicate
    # success" with no explicit error.
    #
    # We use X-Api-Key (a custom header, not a cookie) for auth, so
    # credentials=True buys nothing — the browser doesn't carry our
    # auth bit via cookies anyway. Setting it to False lets the
    # wildcard headers + wildcard methods stay legal under the spec
    # and Starlette stops being picky.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_origin_regex=cors_origin_regex,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # CORS rejections are otherwise silent — uvicorn logs a `400 Bad
    # Request` for the preflight but doesn't say WHY, leaving the
    # operator to guess "is this CORS, auth, or a real bug?" Log each
    # cross-origin OPTIONS with its outcome so the dashboard's bhm.log
    # tab shows exactly which Origin got rejected and what's allowed.
    import logging as _logging
    import re as _re
    _cors_logger = _logging.getLogger("src.cors")
    # The same list decides the CORS answer below and the server-side
    # refusal of every acting route (verify_origin), so the two never differ.
    origin_policy = OriginPolicy(cors_origins, cors_origin_regex)
    # PET-1728 — the browsers paired for signing fiscal documents, and which
    # pages may ask for a pairing (a page on this machine only when the
    # install allows it, for local development).
    app.state.fiscal_pairings = FiscalPairings(
        path=Path(config["server"].get("fiscal_pairings_path", APP_DIR / "fiscal-pairings.json")),
    )
    app.state.pairing_pages = re.compile(product_pages)
    app.state.allow_local_pairing = config["server"].get("allow_local_pairing") is True
    # Refuse or only log a guarded call without a pairing: the switch shared
    # by every check old app builds cannot pass (on from release 3.0.0).
    app.state.strict_checks = strict_checks_enforced(config)
    _cors_logger.info(
        "CORS allowed_origins=%s allowed_regex=%r",
        cors_origins, cors_origin_regex,
    )

    from starlette.responses import Response as _StarletteResponse

    import time as _time

    # Tracks the most recent Origin from a remote (non-localhost) caller
    # so the uplink toggle can pick up the tenant subdomain without
    # asking the operator to type it. localhost / 127.x / capacitor are
    # ignored because they're the operator's own browser hitting the
    # dashboard, not a tenant PWA.
    app.state.last_tenant_origin = ""
    # Who is logged in on this machine, straight from the PWA. `appid` is
    # the stable tenant key; the name is a display label. These replace
    # the old subdomain-derived identity now that every tenant is served
    # from the apex domain (so Origin no longer distinguishes tenants).
    app.state.last_tenant_id = ""
    app.state.last_tenant_name = ""
    _LOCALHOST_ORIGIN_RE = _re.compile(
        r"^(https?://(localhost|127\.0\.0\.1|0\.0\.0\.0)(:\d+)?|capacitor://.*)$",
        _re.IGNORECASE,
    )

    def _decode_tenant_name(raw: str) -> str:
        """PWA base64-encodes the name so Cyrillic survives HTTP headers.
        Fall back to the raw value for plain-ASCII names sent verbatim."""
        raw = (raw or "").strip()
        if not raw:
            return ""
        try:
            import base64 as _b64
            return _b64.b64decode(raw).decode("utf-8")
        except Exception:
            return raw

    @app.middleware("http")
    async def _request_uplink(request, call_next):
        """Emit each HTTP request as a business event so the central
        logs server gets per-tenant access audit. Wraps after
        cors_and_pna so we capture the real response (after CORS short-
        circuit decisions). Fire-and-forget — never affects the
        response.

        Also remembers the most recent non-localhost Origin so the
        uplink modal can auto-detect tenant.
        """
        started = _time.perf_counter()
        response = await call_next(request)
        origin = request.headers.get("origin", "")
        if origin and not _LOCALHOST_ORIGIN_RE.match(origin):
            app.state.last_tenant_origin = origin
        # Whether the app offers offline mode: decides the dashboard's button.
        # Only from a caller holding the manager's key, as the device routes
        # require: `/health` itself needs none, and the pages of other products
        # or a stray caller must not switch the button on or off.
        if request.headers.get("x-api-key") == api_key:
            try:
                offer = offline_offers.get(offer_product(request.headers))
                if offer is not None:
                    offer.note(request.headers)
            except Exception:
                pass
        # Preferred identity — explicit tenant headers from the PWA.
        tenant_id = (request.headers.get("x-tenant-id") or "").strip()
        if tenant_id:
            app.state.last_tenant_id = tenant_id
            app.state.last_tenant_name = _decode_tenant_name(
                request.headers.get("x-tenant-name", ""),
            )
        try:
            from src.services.log_uplink import emit_event
            emit_event(
                "request_seen",
                origin=origin,
                tenant_id=tenant_id or None,
                method=request.method,
                path=request.url.path,
                status=response.status_code,
                duration_ms=int((_time.perf_counter() - started) * 1000),
            )
        except Exception:
            pass
        return response

    @app.middleware("http")
    async def cors_and_pna(request, call_next):
        origin = request.headers.get("origin")
        is_preflight = request.method == "OPTIONS" and origin is not None
        is_pna_preflight = (
            is_preflight
            and request.headers.get("access-control-request-private-network") == "true"
        )
        allowed = origin_policy.listed(origin)

        # Private Network Access (PNA, Chrome 117+) — fetches from a
        # "public" origin to a "private" target (anything in 127/8)
        # need an extra preflight signal: `Access-Control-Request-
        # Private-Network: true` from the browser, and we MUST echo
        # `Access-Control-Allow-Private-Network: true` back. Starlette's
        # CORSMiddleware knows about PNA but refuses it by default
        # (returns 400 "Disallowed CORS private-network"), and exposes
        # no flag to opt in. So we short-circuit the PNA preflight
        # ourselves before CORSMiddleware sees it.
        if is_pna_preflight and allowed:
            requested_method = request.headers.get(
                "access-control-request-method", "GET",
            )
            requested_headers = request.headers.get(
                "access-control-request-headers", "*",
            )
            _cors_logger.info(
                "PNA preflight from origin=%s path=%s — allowing",
                origin, request.url.path,
            )
            return _StarletteResponse(
                status_code=200,
                headers={
                    "access-control-allow-origin": origin,
                    "access-control-allow-methods": requested_method,
                    "access-control-allow-headers": requested_headers,
                    "access-control-allow-private-network": "true",
                    "access-control-max-age": "600",
                    "vary": "Origin",
                },
            )

        if is_preflight and not allowed:
            _cors_logger.warning(
                "preflight REJECTED origin=%s path=%s "
                "(not in allow_origins and doesn't match regex)",
                origin, request.url.path,
            )

        return await call_next(request)

    # Every router the app includes, with its prefix. Newer FastAPI hands the
    # route object the router declared to the request scope, with a
    # router-relative path ("/{printer_id}"); older FastAPI copies it with the
    # full path. The full template is looked up when a request is refused, so
    # a route added to a router after it was included is found too. Filled in
    # by every app.include_router call below, which goes through this recorder.
    included_routers: list[tuple[object, str]] = []
    include_router = app.include_router

    def recording_include_router(router, prefix: str = "", **kwargs) -> None:
        included_routers.append((router, prefix))
        include_router(router, prefix=prefix, **kwargs)

    app.include_router = recording_include_router

    def route_template(route) -> str:
        if route is None:
            return "unmatched route"
        for router, prefix in included_routers:
            if any(declared is route for declared in router.routes):
                return prefix + getattr(route, "path", "")
        return getattr(route, "path", None) or "unmatched route"

    async def verify_key(key: str = Security(API_KEY_HEADER)):
        if key != api_key:
            raise HTTPException(status_code=401, detail="Invalid API key")

    async def verify_origin(request: Request) -> None:
        # CORS is enforced by the browser; this refuses on the server, before
        # the route runs, a page that is not on the list. It covers the
        # offline register routes too, which the manager forwards to the
        # offline service: that service refuses a foreign Origin itself, and
        # the forwarded call carries none, so the check has to stand here.
        origin = request.headers.get("origin")
        if origin_policy.allows(origin, request.headers.get("host")):
            return
        origin_policy.log_refusal(origin, request.method, route_template(request.scope.get("route")))
        raise HTTPException(status_code=403, detail=ORIGIN_REFUSAL)

    # Every acting route: a page on the list (or no page at all), then the key.
    acting = [Depends(verify_origin), Depends(verify_key)]

    @app.exception_handler(RequestValidationError)
    async def body_refused(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Runs before the API key is checked, so it logs nothing the caller
        # wrote: the route's path template (no ids, no query) and how many
        # errors the body had. The 422 answer itself names the fields.
        route = route_template(request.scope.get("route"))
        logger.warning(
            "request refused %s %s: %d invalid field(s)", request.method, route, len(exc.errors()),
        )
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(DeviceListNotStored)
    async def device_list_not_stored(_request: Request, _exc: DeviceListNotStored) -> JSONResponse:
        # Every route that registers, removes or renames a printer or a
        # terminal ends up here when the change could not be stored (the
        # registry has logged why). One place, so a new route cannot answer
        # a bare 500 the app has no words for.
        return JSONResponse(
            status_code=500,
            content={"detail": {
                "code": "device_list_not_saved",
                "message": (
                    "Не вдалося зберегти список пристроїв на цьому комп'ютері. "
                    "Перезапустіть Девайс менеджер; якщо помилка повториться, "
                    "зверніться до служби підтримки."
                ),
            }},
        )

    app.include_router(health.router)
    app.include_router(version.router)
    app.include_router(dashboard.router)
    app.include_router(devices.router, prefix="/devices", dependencies=acting)
    app.include_router(print_routes.router, prefix="/print", dependencies=[*acting, Depends(guard_critical("/print"))])
    app.include_router(fiscal_it.router, prefix="/fiscal/it", dependencies=[*acting, Depends(guard_critical("/fiscal/it"))])
    app.include_router(drawer.router, prefix="/drawer", dependencies=[*acting, Depends(guard_critical("/drawer"))])
    app.include_router(terminal.router, prefix="/terminal", dependencies=[*acting, Depends(guard_critical("/terminal"))])
    app.include_router(system.router, prefix="/system", dependencies=acting)
    # PET-972 — Petshandler offline mode: activation, state, switching off.
    app.include_router(offline.router, prefix="/offline", dependencies=acting)
    # PET-1087 — this station: its identifier, its work journal, the device
    # settings the app keeps here.
    app.include_router(station.router, prefix="/station", dependencies=acting)

    # Added last, so it is the outermost layer: a request whose Host header
    # does not name this machine (DNS rebinding) is refused before CORS, the
    # key check or any route sees it, WebSocket upgrades included.
    app.add_middleware(LocalHostOnly)

    return app
