"""Autenticazione PRIMA del body (POST LLM /v1/*, /api/* ollama).

[IT] Gli handler leggono il body (JSON/multipart) e solo dopo chiamano
`authenticate`; davanti a loro `AffinityProxy` (cluster) e
`AdmissionMiddleware` possono bufferizzare l'intero body. Senza questo
middleware un client SENZA chiave valida faceva quindi leggere in memoria un
body arbitrario prima del 401. Qui la chiave si verifica con la STESSA
funzione degli handler (`gw_state.authn.authenticate`, solo header
Authorization) e, se non e' valida, si risponde con lo STESSO 401
(`http_responses.unauthorized`) senza mai chiamare `receive()`.

- Copre solo le POST che oggi richiedono gia' la chiave nell'handler
  (`PROTECTED_POST`): le rotte pubbliche restano come prima (path
  sconosciuti: vedi sotto).
- Chiave valida: si passa oltre; gli handler rifanno authenticate +
  authorize_model come prima (difesa in profondita'). Il log "[auth] ok" di
  questo controllo e' soppresso (resta quello dell'handler: niente doppioni);
  le negazioni sono loggate una volta, qui (l'handler non viene raggiunto).
- Un secondo passaggio sulla stessa richiesta (middleware dell'app dietro
  quello del socket pubblico del cluster) o una richiesta inoltrata tra worker
  (`scrocco.internal`, gia' verificata dal worker che l'ha ricevuta) non
  ripetono il controllo.

Stessa logica, stesso punto di montaggio (prima di AffinityProxy e di
Admission, quindi prima di ogni lettura del body):

- POST /v1/*, /api/* su un path che nessuna rotta dell'app conosce: lo
  STESSO 404 dell'app (`{"detail":"Not Found"}`), senza leggere il body. Il
  confronto e' col matching di Starlette sulle rotte registrate (`app.routes`);
  metodo sbagliato (405) o slash finale (307) passano oltre come prima.
- POST/PUT/PATCH/DELETE /admin/* su una rotta admin registrata: la STESSA
  verifica master degli handler (`admin._require_master`, solo header
  Authorization) e lo stesso 401, prima che AffinityProxy legga il body per
  ricavare `session_id`. Path admin sconosciuti: il 404 dell'app.
- Tetto alla dimensione del body (policy `limits.*`, riletta a ogni richiesta
  da `gw_state.router.policy` come fa Admission): `Content-Length` oltre il
  tetto -> 413 subito; body chunked/senza Content-Length -> `receive` contato,
  superato il tetto si interrompe la lettura (`BodyTooLarge`) e si risponde
  413 se la risposta non e' ancora partita. Upload (multipart, /v1/audio/*,
  /v1/images/edits) e /admin/* hanno tetti propri; 0 = nessun tetto.

[EN] Authenticate LLM POSTs from the Authorization header before any body
read; same function and same 401 as the endpoint handlers. Also: same 404
for unknown /v1, /api POSTs, master-key check for admin writes, and body
size caps (413), all before any layer reads the body.
"""
from __future__ import annotations

import contextvars
import logging

from starlette.responses import JSONResponse
from starlette.routing import Match

from . import state as gw_state
from .affinity import _affinity_kind
from .http_responses import request_too_large, unauthorized

log = logging.getLogger("nx.limits")

# POST che oggi autenticano nell'handler (tutte, in ogni ramo che non e' un 4xx).
PROTECTED_POST = frozenset({
    "/v1/chat/completions",
    "/v1/images/generations",
    "/v1/images/edits",
    "/v1/videos/generations",
    "/v1/audio/speech",
    "/v1/audio/transcriptions",
    "/v1/audio/translations",
    "/v1/systemone",
    "/api/show",
})
# Gli handler audio (app/audio_api.py) ripiegano su un messaggio fisso se
# `auth.error` manca; gli altri passano `auth.error` cosi' com'e'.
_AUDIO_FALLBACK = frozenset({"/v1/audio/speech", "/v1/audio/transcriptions", "/v1/audio/translations",
                             "/v1/systemone"})

_CHECKED = "scrocco.early_auth"
_EARLY = contextvars.ContextVar("scrocco_early_auth", default=False)


class _QuietOk(logging.Filter):
    """Durante il controllo anticipato scarta i log sotto WARNING ("[auth] ok"):
    l'handler lo rilogga. Le negazioni (WARNING) passano."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or not _EARLY.get()


logging.getLogger("nx.auth").addFilter(_QuietOk())


def _authorization(scope) -> str | None:
    for k, v in scope.get("headers") or ():
        if k == b"authorization":
            return v.decode("latin-1")
    return None


def _content_length(scope) -> int | None:
    for k, v in scope.get("headers") or ():
        if k == b"content-length":
            try:
                return int(v)
            except ValueError:
                return None
    return None


def _app_routes():
    """Rotte foglia dell'app (FastAPI recente annida i router inclusi)."""
    from .main import app

    def walk(routes):
        for r in routes:
            inner = getattr(r, "original_router", None)
            yield from walk(inner.routes) if inner is not None else (r,)

    return walk(app.routes)


def _route_match(scope) -> Match:
    """Come il router di Starlette: FULL = una rotta servira' la richiesta;
    PARTIAL = path noto ma metodo no (405) o noto con/senza slash finale
    (redirect 307); NONE = 404."""
    best = Match.NONE
    routes = list(_app_routes())
    for route in routes:
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return match
        if match == Match.PARTIAL:
            best = match
    path = scope.get("path", "")
    if best == Match.NONE and path != "/":
        alt = dict(scope)
        alt["path"] = path[:-1] if path.endswith("/") else path + "/"
        if any(route.matches(alt)[0] != Match.NONE for route in routes):
            best = Match.PARTIAL
    return best


def _not_found() -> JSONResponse:
    """Il 404 dell'app (handler HTTPException di FastAPI)."""
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def _admin_denied(scope):
    """La verifica degli handler admin (master key dall'header)."""
    from starlette.requests import Request

    from .admin import _require_master

    token = _EARLY.set(True)
    try:
        return _require_master(Request(scope))
    finally:
        _EARLY.reset(token)


_UPLOAD_PATHS = frozenset({"/v1/images/edits"})


def _body_limit(scope) -> int:
    """Tetto di policy per la richiesta (0 = nessuno), riletto ogni volta."""
    path = scope.get("path", "")
    if path.startswith("/admin/"):
        name, default = "limits_max_admin_body_bytes", 32 * 1024 * 1024
    elif (path.startswith("/v1/audio/") or path in _UPLOAD_PATHS
          or "multipart/" in (_header(scope, b"content-type") or "").lower()):
        name, default = "limits_max_upload_bytes", 256 * 1024 * 1024
    else:
        name, default = "limits_max_body_bytes", 64 * 1024 * 1024
    try:
        return max(0, int(getattr(gw_state.router.policy, name, default)))
    except (TypeError, ValueError):
        return default


def _header(scope, name: bytes) -> str | None:
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1")
    return None


class BodyTooLarge(Exception):
    """`receive()` oltre il tetto: la lettura si interrompe qui."""


class EarlyAuthMiddleware:
    """Middleware ASGI: 401 per le POST protette senza chiave valida, 404 per
    le POST LLM su path sconosciuti, 401 per le scritture admin senza master
    key, 413 oltre il tetto del body; tutto senza leggere il body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get(_CHECKED) or scope.get("scrocco.internal"):
            await self.app(scope, receive, send)
            return
        kind = _affinity_kind(scope)
        if kind == "llm" and scope.get("path") in PROTECTED_POST:
            token = _EARLY.set(True)
            try:
                auth = gw_state.authn.authenticate(_authorization(scope))
            finally:
                _EARLY.reset(token)
            if not auth.ok:
                detail = (auth.error or "Authentication failed") if scope["path"] in _AUDIO_FALLBACK else auth.error
                await unauthorized(detail)(scope, receive, send)
                return
        elif kind == "llm" or (kind == "admin" and scope.get("method") not in ("GET", "HEAD")):
            match = _route_match(scope)
            if match == Match.NONE:
                await _not_found()(scope, receive, send)
                return
            if kind == "admin" and match == Match.FULL:
                denied = _admin_denied(scope)
                if denied is not None:
                    await denied(scope, receive, send)
                    return
        scope = dict(scope)
        scope[_CHECKED] = True
        limit = _body_limit(scope)
        if not limit:
            await self.app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > limit:
            log.warning("[limits] %s %s: Content-Length %d oltre il tetto di %d byte: 413",
                        scope.get("method"), scope.get("path"), declared, limit)
            await request_too_large(limit)(scope, receive, send)
            return
        await self._capped(scope, receive, send, limit)

    async def _capped(self, scope, receive, send, limit: int) -> None:
        """`receive` contato per TUTTI i layer sotto (Affinity, Admission,
        handler): oltre il tetto solleva `BodyTooLarge` (anche alle chiamate
        successive) e la risposta diventa il 413; quel che l'app prova a
        inviare dopo il superamento viene scartato."""
        seen = 0
        tripped = False
        started = False

        async def capped_receive():
            nonlocal seen, tripped
            if tripped:
                raise BodyTooLarge(limit)
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:
                    tripped = True
                    raise BodyTooLarge(limit)
            return message

        async def guarded_send(message):
            nonlocal started
            if tripped:
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, capped_receive, guarded_send)
        except Exception:
            if not tripped:
                raise
        if not tripped:
            return
        log.warning("[limits] %s %s: body oltre il tetto di %d byte (letti %d): %s",
                    scope.get("method"), scope.get("path"), limit, seen,
                    "risposta gia' iniziata, interrotta" if started else "413")
        if not started:
            await request_too_large(limit)(scope, receive, send)
