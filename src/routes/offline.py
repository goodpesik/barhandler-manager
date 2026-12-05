"""PET-972 — offline mode: activation, state, switching off.

The online app (signed in as the shop's staff) takes a device token from the
server and hands it here; this machine then keeps the offline service running
for that shop. All calls need the manager's API key, like the device routes;
none of them returns a secret.

FC-798 — every call is for one product's till: `?product=` (or `product` in
the body), Petshandler when not said, so the Petshandler app and dashboard
calls work as before. FitStudioCRM's till runs beside it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from src.services import fiscal_pairing, offline_secrets, offline_state
from src.services.origin_guard import own_page, pairing_page
from src.services.offline_service import DEFAULT_PRODUCT, PRODUCTS, OfflineService, safe_fiscal_path

log = logging.getLogger(__name__)
router = APIRouter()

#: What a call to these routes may weigh on the wire. Everything they take is
#: a small JSON object: an activation, a snapshot of device settings, a
#: register form. An uploaded key container is larger and has a cap of its own
#: (offline_state.FISCAL_KEY_MAX_REQUEST_BYTES).
MAX_BODY_BYTES = 1024 * 1024

#: The answer to a body over a route's cap. The request is refused while it is
#: still arriving, so the caller is told the size and not the content.
_TOO_LARGE = {"code": "body_too_large", "message": "Запит завеликий."}


class _BodyTooLarge(Exception):
    """The body went over the route's cap; the rest of it was never read."""


async def _capped_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """The request body, refused BEFORE the whole of it is held in memory.

    A cap checked after the body has been read is not a cap on memory: by then
    the whole body is in memory, and a copy of it again as soon as a field is
    taken out of it. A declared length over the cap is refused without reading
    anything at all, and a body that declares none (or declares less than it
    sends) is refused as soon as more than the cap has arrived — the rest is
    never pulled off the socket.
    """
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise _BodyTooLarge(f"{int(declared)} bytes declared, the cap is {limit}")
    chunks: list[bytes] = []
    read = 0
    async for chunk in request.stream():
        read += len(chunk)
        if read > limit:
            raise _BodyTooLarge(f"over the cap of {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def _capped_json(request: Request, limit: int = MAX_BODY_BYTES) -> Optional[dict]:
    """The body as a JSON object, capped as above; None when it is not one."""
    try:
        payload = json.loads(await _capped_body(request, limit))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _refuse_too_large(request: Request, reason: str, detail: dict = _TOO_LARGE) -> HTTPException:
    """The refusal of an oversized body, with its size named in the log."""
    log.warning("offline: refused %s %s: %s", request.method, request.url.path, reason)
    return HTTPException(status_code=413, detail=detail)


def _product(request: Request, payload: Optional[dict] = None) -> str:
    """Which product's till the call is for; an unknown one is refused."""
    product = request.query_params.get("product") or (payload or {}).get("product") or DEFAULT_PRODUCT
    if product not in PRODUCTS:
        log.warning("offline: refused a call for unknown product %r", product)
        raise HTTPException(
            status_code=400,
            detail={"code": "offline_unknown_product", "message": "Офлайн-режим для цього продукту не підтримується."},
        )
    return product


#: What counts as «switch this till off anyway» on the query string or in the
#: body. A word that has to be typed on purpose: anything else, including an
#: absent one, is an ordinary switch-off that the guard answers as before.
_FORCE_WORDS = frozenset({"1", "true", "yes"})


def _forced(request: Request, payload: Optional[dict] = None) -> bool:
    """Whether the caller asked for the switch-off to go through regardless.

    FC-844 — the deliberate way out of a till the guard can refuse for good:
    every refusal it gives is cleared by going back online, and going back
    online needs the service that switching off would remove, so a service
    that will not start leaves no way out at all. The flag is explicit on
    purpose — the guard never decides by itself that enough time has passed.
    """
    raw = request.query_params.get("force")
    if raw is None:
        raw = (payload or {}).get("force")
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in _FORCE_WORDS


def _service(request: Request, product: str = DEFAULT_PRODUCT) -> Optional[OfflineService]:
    services = getattr(request.app.state, "offline_services", None)
    if services is not None:
        return services.get(product)
    return getattr(request.app.state, "offline_service", None) if product == DEFAULT_PRODUCT else None


def _offered(request: Request, product: str = DEFAULT_PRODUCT) -> bool:
    offers = getattr(request.app.state, "offline_offers", None)
    if offers is not None:
        offer = offers.get(product)
    else:
        offer = getattr(request.app.state, "offline_offer", None) if product == DEFAULT_PRODUCT else None
    return bool(offer is not None and offer.offered())


@router.get("/status")
async def status(request: Request) -> dict:
    product = _product(request)
    svc = _service(request, product)
    result: dict = {
        # A build without the Node runtime cannot run offline mode at all.
        "available": svc is not None,
        # Whether the client app offers offline mode at all (off on
        # Petshandler's production for now). The dashboard shows the mode
        # only when it does, or when it is already on here.
        "offered": _offered(request, product),
        **offline_state.public_status(product),
    }
    if svc is not None:
        st = svc.state
        result["service"] = {
            "running": st.running,
            "version": st.version,
            "restarts": st.restarts,
            "lastError": st.last_error,
            # How the service stands beyond «running»: `idle`, `starting`,
            # `running` or `failed`. An app that has only `running` cannot
            # tell a till coming up from a till that will not come up, and
            # calls both broken.
            "startup": st.startup,
            # PET-1055 — where the offline till is served, so neither the
            # dashboard nor Petshandler has to know the number by heart.
            "port": svc.port,
            **st.extra,
        }
    return result


@router.post("/sync")
async def sync_now(request: Request) -> dict:
    """
    PET-1057 — «Синхронізувати» in Petshandler: send what the till did
    offline now, instead of waiting for the service's own schedule.

    Answers with what the sync did and the state after it, so the card can
    show the new «as of» and how much is still queued.
    """
    product = _product(request)
    svc = _service(request, product)
    if svc is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "offline_unavailable",
                "message": "Ця версія Девайс менеджера не підтримує офлайн-режим. Оновіть менеджер.",
            },
        )
    if not svc.state.running:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "offline_not_running",
                "message": "Офлайн-сервіс не запущено на цьому компʼютері.",
            },
        )
    ran = await svc.sync_now()
    if ran is None:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "offline_sync_failed",
                "message": "Не вдалося синхронізувати. Спробуйте ще раз.",
            },
        )
    st = svc.state
    outcome = (
        " (it did not go through)"
        if ran.get("failed")
        else " (the server does not accept this device)"
        if ran.get("needsPairing")
        else ""
    )
    if product == "petshandler":
        # Petshandler keeps its original line: logs are searched by it.
        log.info("offline sync now: %s%s, %s still queued", ran.get("ran"), outcome, st.extra.get("queued"))
    else:
        log.info(
            "offline sync now (%s): %s%s, %s still queued",
            product, ran.get("ran"), outcome, st.extra.get("queued"),
        )
    return {
        "ran": ran.get("ran"),
        # PET-1057 — «it did nothing», «it did not go through» and «this
        # device is not accepted» must not reach the shop as one answer.
        "failed": bool(ran.get("failed")),
        # It may have become so during this very sync, after the check that
        # let the request in.
        "needsPairing": bool(ran.get("needsPairing") or st.extra.get("needsPairing")),
        "dataAsOf": st.extra.get("dataAsOf", ran.get("dataAsOf")),
        "queued": st.extra.get("queued", ran.get("queued")),
        # FC-845 — the operations alone, which is what the answer is shown as.
        # The sync's own answer counts operations too, so it is the fallback.
        "queuedOperations": st.extra.get("queuedOperations", ran.get("queued")),
    }


@router.post("/activate")
async def activate(request: Request) -> dict:
    try:
        payload = await _capped_json(request)
    except _BodyTooLarge as e:
        raise _refuse_too_large(request, str(e))
    # The product is checked by the activation itself; only a known one picks
    # its supervisor here (an unknown one finds none and is refused below).
    wanted = str((payload or {}).get("product") or DEFAULT_PRODUCT)
    if _service(request, wanted) is None and wanted in PRODUCTS:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "offline_unavailable",
                "message": "Ця версія Девайс менеджера не підтримує офлайн-режим. Оновіть менеджер.",
            },
        )
    if payload is None:
        raise HTTPException(status_code=400, detail={"code": "bad_request", "message": "Некоректний запит."})
    if wanted in PRODUCTS and not offline_state.active_appid(wanted):
        # PET-1728 — a pairing left behind by a switch-off that could not save
        # its removal must not come back with the new activation: switching on
        # starts with no browser paired. Done before anything is activated, so
        # a removal that cannot be saved leaves offline mode off.
        try:
            request.app.state.fiscal_pairings.forget_product(wanted)
        except fiscal_pairing.PairingRefused as e:
            log.warning("offline activation (%s) stopped: old browser pairings could not be removed", wanted)
            raise HTTPException(status_code=e.status, detail=e.detail)
    try:
        public = await asyncio.to_thread(offline_state.activate, payload)
    except offline_state.ActivationError as e:
        log.warning("offline activation refused: %s", e)
        raise HTTPException(status_code=400, detail={"code": "activation_refused", "message": str(e)})
    except offline_secrets.SecretsUnreadable as e:
        # The key of the local copy may be in that file: nothing was changed.
        log.error("offline activation stopped, the secrets file is unreadable: %s", e)
        raise HTTPException(
            status_code=500,
            detail={
                "code": "secrets_unreadable",
                "message": "Не вдалося прочитати збережений ключ офлайн-режиму. Нічого не змінено — спробуйте ще раз.",
            },
        )
    except OSError as e:
        log.error("offline activation failed: %s", e)
        raise HTTPException(
            status_code=500,
            detail={"code": "activation_failed", "message": "Не вдалося зберегти дані активації."},
        )
    svc = _service(request, wanted)
    if svc is not None:
        # The supervisor starts the till for this activation now, and says it
        # is starting until it is up, so the app that has just switched the
        # mode on shows a start under way instead of a till that is not there.
        svc.activation_changed()
    return {"ok": True, **public}


@router.post("/deactivate")
async def deactivate(request: Request) -> dict:
    try:
        payload = await _capped_json(request)
    except _BodyTooLarge as e:
        raise _refuse_too_large(request, str(e))
    product = _product(request, payload)
    # FC-844 — `force` is read before anything else is asked, but it changes
    # nothing about WHAT is read: the counts are gathered either way, because
    # they are what the forced switch-off writes down before the copy goes.
    forced = _forced(request, payload)
    svc = _service(request, product)
    appid = offline_state.active_appid(product)
    if not appid:
        return {"ok": True}
    # The till this computer runs, as the activation named it; taken while the
    # activation is still there, so a forced switch-off can say which register
    # it switched off and not just that one was.
    register = offline_state.public_status(product)
    # What the service says right now, not what it said a minute ago.
    health = await svc.refresh() if svc is not None else None
    queued = health.get("queued") if health else None
    if not isinstance(queued, int):
        # Not running (it never starts without its secrets) or not answering:
        # the queue is read from the local copy, so switching off does not
        # depend on the service it would switch off.
        on_disk_queue = await asyncio.to_thread(offline_state.queue_on_disk, appid, product=product)
        queued = on_disk_queue.count
        log.info("offline switch-off: the service did not answer, queue on disk: %s", queued)
        if on_disk_queue.unreadable:
            # The copy cannot say what it still has to send, and no restart
            # will make it say: the till would stay switched on for good. Same
            # split as the fiscal state below — switching off goes on, and the
            # log carries what could not be read.
            log.warning(
                "offline switch-off (%s shop %s): the queue of the local copy could not be read "
                "(%s); nothing names an operation as unsent, switching off goes on",
                product, appid, on_disk_queue.unreadable,
            )
    pending = health.get("fiscalPending") if health else None
    fiscal_documents = 0
    if isinstance(pending, int) and not isinstance(pending, bool):
        fiscal_pending = pending
        fiscal_sessions = len(health.get("fiscalSessions") or [])
    else:
        # Not asked, or a service that does not say (an older build): the
        # counts the service keeps in the clear. A count is never taken for
        # «nothing owed» when it is not there — document rows without one are
        # owed, and a copy that says nothing at all comes back unjudged.
        on_disk = await asyncio.to_thread(offline_state.fiscal_owed_on_disk, appid, product)
        fiscal_pending, fiscal_sessions = on_disk.pending, on_disk.sessions
        # Document rows and no count of unsent ones beside them: owed, for
        # every product alike — the rows themselves are what would be lost.
        fiscal_documents = on_disk.documents
        if on_disk.unjudged:
            # The copy cannot say what it owes, and no restart will make it
            # say: the till would stay switched on for good. The switch-off
            # goes on, and the log carries what could not be read, so a shop
            # that comes back asking about a fiscal number can be answered.
            log.warning(
                "offline switch-off (%s shop %s): the fiscal state of the local copy "
                "could not be judged (%s); nothing names a document as owed, switching off goes on",
                product, appid, on_disk.unjudged,
            )
    try:
        offline_state.check_can_deactivate(
            queued if isinstance(queued, int) else None,
            fiscal_pending,
            fiscal_sessions,
            fiscal_documents,
            forced=forced,
        )
    except offline_state.ActivationError as e:
        # Everything the refusal stands on, in one line: whoever is called
        # about a till that will not switch off can see WHICH count holds it
        # and that the count of unsent documents (meta `fiscalPending`) is
        # missing on a copy from a build that keeps none — the state in which
        # the document rows alone decide, and the only way out is a forced
        # switch-off asked for on purpose.
        log.warning(
            "offline switch-off (%s shop %s, device %s) refused: %s "
            "[queue %s, unsent fiscal documents %s, open fiscal sessions %s, "
            "fiscal document rows on disk %s, count of unsent documents on disk %s]; "
            "a till whose service will not start clears none of these by going online — "
            "switching it off then needs force=1 on this call",
            product, appid, register.get("deviceId"), e,
            queued, fiscal_pending, fiscal_sessions, fiscal_documents,
            "absent" if fiscal_pending is None else "present",
        )
        raise HTTPException(status_code=409, detail={"code": "offline_queue_not_empty", "message": str(e)})
    if forced:
        # Said BEFORE the irreversible part, so a switch-off that dies halfway
        # through still leaves a record of what was given up, and said with
        # the counts rather than as a bare «forced off»: this is the line a
        # shop asking about a fiscal number will be answered from.
        log.warning(
            "offline switch-off (%s shop %s, device %s) FORCED: the guard is overridden "
            "on an explicit request and the local copy goes with "
            "[queue %s, unsent fiscal documents %s, open fiscal sessions %s, "
            "fiscal document rows on disk %s]",
            product, appid, register.get("deviceId"),
            queued, fiscal_pending, fiscal_sessions, fiscal_documents,
        )
    # Secrets first: without them the supervisor cannot start the service
    # again in between. If they cannot be removed, nothing else is touched.
    try:
        appid = await asyncio.to_thread(offline_state.forget, product)
    except OSError as e:
        log.error("offline switch-off: secrets could not be removed: %s", e)
        raise HTTPException(
            status_code=500,
            detail={"code": "deactivation_failed", "message": "Не вдалося вимкнути офлайн-режим. Спробуйте ще раз."},
        )
    # PET-1728 — the browsers paired to sign for this till go with it: a shop
    # that switches offline mode on again approves its browsers again.
    try:
        request.app.state.fiscal_pairings.forget_product(product)
    except fiscal_pairing.PairingRefused:
        # The till's secrets are already gone, so switching off goes on; the
        # pairings stay listed on the manager page, where they can be revoked.
        log.warning("offline switch-off (%s): its browser pairings could not be removed", product)
    try:
        if svc is not None:
            await svc.stop_service()
    except Exception as e:  # noqa: BLE001 — the data goes regardless, see below
        log.error("offline switch-off: the service did not stop cleanly: %s", e)
    finally:
        # The data key is gone with the secrets: the local copy can no longer
        # be read, so it is removed even if the service misbehaved.
        if appid:
            await asyncio.to_thread(offline_state.remove_data, appid, product)
    if forced:
        log.warning(
            "offline switch-off (%s shop %s, device %s) FORCED and done: "
            "%s fiscal document rows and %s queued operations went with the local copy",
            product, register.get("appid"), register.get("deviceId"),
            fiscal_documents, queued,
        )
        return {"ok": True, "forced": True}
    return {"ok": True}


@router.post("/local-settings")
async def save_local_settings(request: Request) -> dict:
    """PET-973 — the online app leaves its device settings for the offline build."""
    try:
        payload = await _capped_json(request)
    except _BodyTooLarge as e:
        raise _refuse_too_large(request, str(e))
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail={"code": "bad_request", "message": "Некоректний запит."})
    product = _product(request, payload)
    try:
        return await asyncio.to_thread(
            offline_state.save_local_settings, str(payload.get("appid") or ""), payload.get("items"), product,
        )
    except offline_state.ActivationError as e:
        # Not activated, or for another shop: the app simply has nothing to leave.
        raise HTTPException(status_code=409, detail={"code": "offline_not_active", "message": str(e)})


@router.post("/fiscal-key")
async def save_fiscal_key(request: Request) -> dict:
    """PET-1088 — the shop uploads the key container of an offline register.

    The offline service signs with a file on this machine, so the person picks
    it in the browser instead of typing a path. It is kept in the manager's own
    folder (it outlives the offline data, which goes when offline mode is
    switched off), and the answer carries the path the register settings keep.

    FC-844 — for the till named by `?product=` (or `product` in the body),
    Petshandler when not said: the file is kept in that product's own folder.

    The cap on a container is a cap on this request too, so a body far bigger
    than any container is refused while it is still arriving instead of being
    buffered, copied and only then measured.
    """
    try:
        payload = await _capped_json(request, offline_state.FISCAL_KEY_MAX_REQUEST_BYTES)
    except _BodyTooLarge as e:
        raise _refuse_too_large(
            request,
            str(e),
            {"code": "fiscal_key_too_large", "message": "Файл завеликий для ключа."},
        )
    if not isinstance(payload, dict):
        log.warning("offline fiscal key refused: the body is not an object")
        raise HTTPException(status_code=400, detail={"code": "bad_request", "message": "Некоректний запит."})
    product = _product(request, payload)
    _require_registers(product)
    try:
        return await asyncio.to_thread(
            offline_state.save_fiscal_key,
            str(payload.get("appid") or ""),
            str(payload.get("fileName") or ""),
            str(payload.get("contentBase64") or ""),
            product,
        )
    except offline_state.ActivationError as e:
        log.warning("offline fiscal key refused: %s", e)
        raise HTTPException(status_code=400, detail={"code": "fiscal_key_refused", "message": str(e)})
    except OSError as e:
        log.error("offline fiscal key could not be kept: %s", e)
        raise HTTPException(
            status_code=500,
            detail={"code": "fiscal_key_failed", "message": "Не вдалося зберегти файл ключа."},
        )


@router.get("/local-settings")
async def load_local_settings(request: Request) -> dict:
    """PET-973 — the offline build takes them when it starts."""
    body = await asyncio.to_thread(offline_state.load_local_settings, _product(request))
    if body is None:
        raise HTTPException(status_code=404, detail={"code": "no_local_settings", "message": "Немає збережених налаштувань."})
    return body


#: A register's id as it appears in a path: the service gave it out. It starts
#: with a letter or a digit, so `.` and `..` are not ids — an id of dots alone
#: turned `/registers/../grant` into the grant route and `/registers/..` into
#: the route that removes a register.
_REGISTER_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"

#: A submission's id in a path, the same shape as a register's.
_SUBMISSION_ID = _REGISTER_ID

#: What a register route needs beyond the key and an allowed page.
#: OPEN: nothing more — reading, and setting a register up before any pairing.
#: PAIRED (PET-1728): a pairing of this browser approved on the manager's own
#: page — every route that signs with the shop's key (КЕП) or removes
#: something that cannot be taken back.
OPEN, PAIRED = "open", "paired"

#: THE REGISTER ROUTES OF THE OFFLINE SERVICE (below /api/offline-fiscal),
#: NAMED ONE BY ONE WITH THE METHODS EACH ONE TAKES AND WHAT EACH METHOD NEEDS.
#:
#: An allow-list, not «any path that looks harmless»: what is behind these
#: routes sets up a cash register and hands documents to the tax service, and
#: a pass-through that forwards whatever it is given forwards the next route
#: the service grows — including one that was never meant to be reachable from
#: a browser over the internet. A route added to a service and not named here
#: is refused with its path in the log, which is what tells us to add it.
#:
#: The list covers both tills: Petshandler's registration and shift routes and
#: FitStudioCRM's `PATCH` on a register (FC-844 — the verb its admin's own api
#: client speaks). A method a till does not have simply never arrives.
_FISCAL_ROUTES: tuple[tuple[str, dict[str, str]], ...] = (
    # The registers of this computer and what state each one is in.
    ("", {"GET": OPEN}),
    # What the tax service has registered for the owner of a key: the
    # service signs its request to the tax service with that key.
    ("/lookup", {"POST": PAIRED}),
    # Add a register; save or remove one by its id.
    ("/registers", {"POST": OPEN}),
    (rf"/registers/{_REGISTER_ID}", {"PUT": OPEN, "PATCH": OPEN, "DELETE": PAIRED}),
    # The cashier's key: opened and kept here, then checked against the
    # tax service's own list (the check signs its request with the key).
    ("/cashier-key/prepare", {"POST": OPEN}),
    (rf"/registers/{_REGISTER_ID}/cashier-key/check", {"POST": PAIRED}),
    # The right to work offline, and which machine the РРО is held for.
    (rf"/registers/{_REGISTER_ID}/grant", {"POST": PAIRED}),
    (rf"/registers/{_REGISTER_ID}/device", {"POST": PAIRED}),
    # Closing an offline session: hand its documents over, or drop a test
    # session the tax service refuses for good.
    (rf"/registers/{_REGISTER_ID}/return-online", {"POST": PAIRED}),
    (rf"/registers/{_REGISTER_ID}/discard-test-session", {"POST": PAIRED}),
    # The shift of a register (Petshandler).
    (rf"/registers/{_REGISTER_ID}/shift", {"POST": PAIRED}),
    (rf"/registers/{_REGISTER_ID}/shift/close", {"POST": PAIRED}),
    # Registering a РРО with the tax service (Petshandler).
    (rf"/registers/{_REGISTER_ID}/registration", {"GET": OPEN, "PUT": OPEN}),
    (rf"/registers/{_REGISTER_ID}/registration/payer", {"POST": PAIRED}),
    (rf"/registers/{_REGISTER_ID}/registration/submit", {"POST": PAIRED}),
    (rf"/registers/{_REGISTER_ID}/registration/receipt", {"POST": PAIRED}),
    (rf"/registers/{_REGISTER_ID}/registration/refresh", {"POST": PAIRED}),
    # Forget a submission the cabinet never answered: it is what keeps the
    # same document from being sent twice (Petshandler).
    (rf"/registers/{_REGISTER_ID}/registration/submissions/{_SUBMISSION_ID}", {"DELETE": PAIRED}),
)

#: The same list compiled once; `fullmatch` everywhere, so a path with
#: anything appended to it is a different path.
_FISCAL_ALLOWED: tuple[tuple["re.Pattern[str]", dict[str, str]], ...] = tuple(
    (re.compile(pattern), methods) for pattern, methods in _FISCAL_ROUTES
)


def _fiscal_route_need(method: str, path: str) -> Optional[str]:
    """What this register route needs (OPEN or PAIRED); None when it is not one.

    The same guard that stands where the path is pasted into the service's URL
    runs here first, so a path that would have to be normalised is refused
    with a 400 instead of reaching the pass-through at all.
    """
    try:
        safe_fiscal_path(path)
    except ValueError:
        return None
    for pattern, methods in _FISCAL_ALLOWED:
        if method in methods and pattern.fullmatch(path):
            return methods[method]
    return None


#: Calls the log-only mode let through without a pairing, already logged once
#: (route template, origin, reason); capped like the origin refusals.
_WOULD_REFUSE_LOGGED: set[tuple[str, str, str]] = set()
_WOULD_REFUSE_LIMIT = 256


def _route_template(method: str, path: str) -> str:
    """The route as the list names it, with no ids: what the log may show."""
    for pattern, methods in _FISCAL_ROUTES:
        if method in methods and re.fullmatch(pattern, path):
            return f"{method} /fiscal{pattern.replace(_REGISTER_ID, '{id}')}"
    return f"{method} /fiscal"


def _require_pairing(request: Request, product: str, path: str) -> None:
    """Refuse a signing or destructive call from a browser that is not paired.

    Runs before the body is read and before anything is forwarded. With the
    strict checks off (until release 3.0.0) it logs once what it would refuse
    and lets the call through: app builds released before pairing send no
    pairing at all.
    """
    origin = request.headers.get("origin")
    verdict = request.app.state.fiscal_pairings.check(
        request.headers.get(fiscal_pairing.HEADER), product, origin,
    )
    if verdict.refusal is None:
        return
    route = _route_template(request.method, path)
    shown_origin = (origin or "<none>")[:100]
    if request.app.state.strict_checks:
        log.warning(
            "offline fiscal: refused %s (%s) from %s: %s (pairing %s)",
            route, product, shown_origin, verdict.reason, verdict.pairing_id or "-",
        )
        raise HTTPException(status_code=403, detail=verdict.refusal)
    key = (route, shown_origin, verdict.reason)
    if key not in _WOULD_REFUSE_LOGGED and len(_WOULD_REFUSE_LOGGED) < _WOULD_REFUSE_LIMIT:
        _WOULD_REFUSE_LOGGED.add(key)
        log.warning(
            "offline fiscal: would refuse %s (%s) from %s: %s (pairing %s); forwarded, "
            "the strict checks are off — logged once per route, page and reason",
            route, product, shown_origin, verdict.reason, verdict.pairing_id or "-",
        )


def _require_registers(product: str) -> None:
    """Refuse a product whose offline till keeps no registers of its own.

    Such a till fiscalises through its server after the sync (PRODUCTS[…]
    .fiscal), so there is nothing here to pass a register route on to.
    """
    if not PRODUCTS[product].fiscal:
        log.warning("offline fiscal: refused, the %s till keeps no registers of its own", product)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "offline_no_registers",
                "message": "Офлайн-каса цього продукту не має власних РРО на цьому компʼютері.",
            },
        )


@router.api_route("/fiscal{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def fiscal(path: str, request: Request) -> Response:
    """The offline registers of this computer, set up from the online app.

    The registers belong to the offline service here (their key is on this
    disk), and the service lets no other web page in. The online app reaches
    them through this route, with the manager's key, so a shop sets its
    register up while it still has internet, before it ever has to go offline.
    The bodies are passed through and never logged: they carry the key's
    password.

    FC-844 — for the till named by `?product=`, Petshandler when not said:
    the FitStudioCRM card reaches its own service on its own port.
    """
    product = _product(request)
    _require_registers(product)
    svc = _service(request, product)
    if svc is None:
        log.warning("offline fiscal: refused, this build runs no %s offline till", product)
        raise HTTPException(status_code=503, detail={"code": "offline_unavailable", "message": "Ця збірка не підтримує офлайн-режим."})
    if not offline_state.active_appid(product):
        log.warning("offline fiscal: refused, %s offline mode is not on here", product)
        raise HTTPException(status_code=409, detail={"code": "offline_not_active", "message": "Офлайн-режим на цьому компʼютері не увімкнено."})
    need = _fiscal_route_need(request.method, path)
    if need is None:
        log.warning("offline fiscal: refused %s %r — not a register route", request.method, path)
        raise HTTPException(status_code=400, detail={"code": "bad_request", "message": "Некоректний запит."})
    if need == PAIRED:
        _require_pairing(request, product, path)
    if request.method in ("POST", "PUT", "PATCH"):
        try:
            body = await _capped_body(request)
        except _BodyTooLarge as e:
            raise _refuse_too_large(request, str(e))
    else:
        body = None
    try:
        status, answer = await svc.fiscal(request.method, path, body)
    except Exception as e:  # noqa: BLE001 — refused, timeout: the service is not there
        log.warning(
            "offline fiscal %s %s (%s): the service did not answer: %s",
            request.method, path, product, e,
        )
        raise HTTPException(
            status_code=503,
            detail={"code": "offline_service_down", "message": "Офлайн-сервіс не відповідає. Спробуйте за хвилину."},
        )
    log.info("offline fiscal %s %s (%s): %s", request.method, path or "/", product, status)
    return Response(content=answer, status_code=status, media_type="application/json")


# ---- PET-1728: pairing a browser for fiscal signing -------------------------


async def _own_page_only(request: Request) -> None:
    """Refuse everything but the manager's own page (approve, refuse, revoke).

    The broad page list does not apply here: a listed page asks for a pairing,
    and only the page served by this manager may grant one.
    """
    if own_page(
        request.headers.get("origin"),
        request.headers.get("host"),
        request.headers.get("sec-fetch-site"),
        request.method,
    ):
        return
    log.warning(
        "offline pairing: refused %s %s — not the manager's own page (Origin %r, Sec-Fetch-Site %r)",
        request.method, request.url.path,
        (request.headers.get("origin") or "<none>")[:100], request.headers.get("sec-fetch-site"),
    )
    raise HTTPException(status_code=403, detail={
        "code": "own_page_only",
        "message": "Цю дію можна виконати лише на сторінці Девайс менеджера на цьому компʼютері.",
    })


def _pairings(request: Request) -> fiscal_pairing.FiscalPairings:
    return request.app.state.fiscal_pairings


@router.post("/pairing")
async def request_pairing(request: Request) -> dict:
    """A product page asks to pair this browser; the person approves the code here.

    Body: `{label, verifier}` — the verifier is the SHA-256 (hex) of a secret
    the browser made and keeps; the secret itself never comes here.
    """
    try:
        payload = await _capped_json(request)
    except _BodyTooLarge as e:
        raise _refuse_too_large(request, str(e))
    if not isinstance(payload, dict):
        log.warning("offline pairing refused: the body is not an object")
        raise HTTPException(status_code=400, detail={"code": "bad_request", "message": "Некоректний запит."})
    product = _product(request, payload)
    _require_registers(product)
    origin = request.headers.get("origin")
    if not pairing_page(origin, request.app.state.pairing_pages, request.app.state.allow_local_pairing):
        log.warning("offline pairing refused: %r is not a product page", (origin or "<none>")[:100])
        raise HTTPException(status_code=403, detail={
            "code": "fiscal_pairing_origin_not_allowed",
            "message": "Підтвердження доступу можна запросити лише зі сторінки застосунку.",
        })
    try:
        pending = _pairings(request).request(product, origin, payload.get("label"), payload.get("verifier"))
    except fiscal_pairing.PairingRefused as e:
        log.warning("offline pairing refused for %s from %s: %s", product, origin, e.detail["code"])
        raise HTTPException(status_code=e.status, detail=e.detail)
    return {"id": pending.id, "code": pending.code, "expiresIn": fiscal_pairing.PENDING_TTL_S}


@router.get("/pairing/{request_id}")
async def pairing_state(request_id: str, request: Request) -> dict:
    """pending / approved / refused / expired — for the page that asked only."""
    state = _pairings(request).request_state(request_id, request.headers.get("origin") or "")
    if state is None:
        raise HTTPException(status_code=404, detail={
            "code": "fiscal_pairing_request_gone",
            "message": "Запит не знайдено або його час вичерпано.",
        })
    return {"status": state}


@router.api_route("/pairing-requests", methods=["GET", "POST"], dependencies=[Depends(_own_page_only)])
async def pairing_requests(request: Request) -> dict:
    return {"requests": _pairings(request).waiting()}


@router.post("/pairing/{request_id}/approve", dependencies=[Depends(_own_page_only)])
async def approve_pairing(request_id: str, request: Request) -> dict:
    try:
        return {"pairing": _pairings(request).approve(request_id).public()}
    except fiscal_pairing.PairingRefused as e:
        log.warning("offline pairing: approve of %s refused: %s", request_id[:64], e.detail["code"])
        raise HTTPException(status_code=e.status, detail=e.detail)


@router.post("/pairing/{request_id}/refuse", dependencies=[Depends(_own_page_only)])
async def refuse_pairing(request_id: str, request: Request) -> dict:
    try:
        _pairings(request).refuse(request_id)
    except fiscal_pairing.PairingRefused as e:
        log.warning("offline pairing: refusal of %s not applied: %s", request_id[:64], e.detail["code"])
        raise HTTPException(status_code=e.status, detail=e.detail)
    return {"ok": True}


@router.api_route("/pairings", methods=["GET", "POST"], dependencies=[Depends(_own_page_only)])
async def list_pairings(request: Request) -> dict:
    return {"pairings": _pairings(request).pairings()}


@router.delete("/pairings/{pairing_id}", dependencies=[Depends(_own_page_only)])
async def revoke_pairing(pairing_id: str, request: Request) -> dict:
    try:
        revoked = _pairings(request).revoke(pairing_id)
    except fiscal_pairing.PairingRefused as e:
        log.warning("offline pairing: revoke of %s not saved: %s", pairing_id[:64], e.detail["code"])
        raise HTTPException(status_code=e.status, detail=e.detail)
    if not revoked:
        log.warning("offline pairing: revoke of unknown pairing %s", pairing_id[:64])
        raise HTTPException(status_code=404, detail={
            "code": "fiscal_pairing_unknown_id", "message": "Підтвердження доступу не знайдено.",
        })
    return {"ok": True}


@router.delete("/pairings", dependencies=[Depends(_own_page_only)])
async def revoke_all_pairings(request: Request) -> dict:
    """Revoke every pairing, or every pairing of `?product=` when it is given."""
    product = _product(request) if request.query_params.get("product") else None
    try:
        return {"removed": _pairings(request).forget_product(product)}
    except fiscal_pairing.PairingRefused as e:
        log.warning("offline pairing: revoking all (%s) not saved: %s", product or "all products", e.detail["code"])
        raise HTTPException(status_code=e.status, detail=e.detail)
