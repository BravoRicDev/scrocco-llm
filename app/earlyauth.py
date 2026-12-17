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
  (`PROTECTED_POST`): rotte pubbliche e path sconosciuti restano come prima.
- Chiave valida: si passa oltre; gli handler rifanno authenticate +
  authorize_model come prima (difesa in profondita'). Il log "[auth] ok" di
  questo controllo e' soppresso (resta quello dell'handler: niente doppioni);
  le negazioni sono loggate una volta, qui (l'handler non viene raggiunto).
- Un secondo passaggio sulla stessa richiesta (middleware dell'app dietro
  quello del socket pubblico del cluster) o una richiesta inoltrata tra worker
  (`scrocco.internal`, gia' verificata dal worker che l'ha ricevuta) non
  ripetono il controllo.

[EN] Authenticate LLM POSTs from the Authorization header before any body
read; same function and same 401 as the endpoint handlers.
"""
from __future__ import annotations

import contextvars
import logging

from . import state as gw_state
from .affinity import _affinity_kind
from .http_responses import unauthorized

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


class EarlyAuthMiddleware:
    """Middleware ASGI: 401 per le POST protette senza chiave valida, senza
    leggere il body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if (scope["type"] != "http" or scope.get(_CHECKED) or scope.get("scrocco.internal")
                or _affinity_kind(scope) != "llm" or scope.get("path") not in PROTECTED_POST):
            await self.app(scope, receive, send)
            return
        token = _EARLY.set(True)
        try:
            auth = gw_state.authn.authenticate(_authorization(scope))
        finally:
            _EARLY.reset(token)
        if not auth.ok:
            detail = (auth.error or "Authentication failed") if scope["path"] in _AUDIO_FALLBACK else auth.error
            await unauthorized(detail)(scope, receive, send)
            return
        scope = dict(scope)
        scope[_CHECKED] = True
        await self.app(scope, receive, send)
