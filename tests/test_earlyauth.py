"""Autenticazione PRIMA del body (app/earlyauth.py).

Una POST LLM senza chiave valida deve ricevere il 401 degli handler senza che
nessun layer (EarlyAuth, AffinityProxy, AdmissionMiddleware, handler) chiami
`receive()`: il body (anche enorme) non viene mai letto. Con chiave valida la
richiesta passa con il body intatto. Rotte pubbliche e path non protetti
restano come prima.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile

import pytest

import app.state as gw_state
from app.auth import AuthManager
from app.config import GatewayConfig
from app.earlyauth import PROTECTED_POST, EarlyAuthMiddleware

CSV_ROWS = """commento,modello,provider,endpoint,data,context,max_input,priority,scrocco-llm-test,scrocco-llm-other,caps
t@x.com,m-a,groq,https://api.groq.com/openai/v1,free,32,8000,0,K-A,K-B,text
"""
MASTER = "mk-early-auth-test"
CUSTOM = "sk-custom-other-0123456789"


@pytest.fixture()
def authn(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w") as f:
        f.write(CSV_ROWS)
    monkeypatch.delenv("GATEWAY_ENV", raising=False)
    cfg = GatewayConfig(path, proxy_prefix="scrocco-llm-", seed=1)
    a = AuthManager(cfg, master_key=MASTER, client_keys_provider=lambda: {"other": CUSTOM})
    monkeypatch.setattr(gw_state, "authn", a)
    yield a
    os.unlink(path)


class _Body:
    """receive() strumentato: conta le chiamate, serve un body "enorme" a pezzi."""

    def __init__(self, chunks: int = 1000, size: int = 1 << 20, body: bytes | None = None):
        self.calls = 0
        self.chunks, self.size, self.body = chunks, size, body

    async def __call__(self):
        self.calls += 1
        if self.body is not None:
            return {"type": "http.request", "body": self.body, "more_body": False}
        last = self.calls >= self.chunks
        return {"type": "http.request", "body": b"x" * self.size, "more_body": not last}


def _scope(path: str, method: str = "POST", key: str | None = None,
           ctype: str = "application/json", extra: list | None = None) -> dict:
    headers = [(b"content-type", ctype.encode()), (b"host", b"test")]
    if key is not None:
        headers.append((b"authorization", key.encode()))
    headers += extra or []
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": b"", "headers": headers, "client": ("203.0.113.7", 5555),
            "server": ("test", 80)}


async def _call(app, scope, receive):
    sent: list = []

    async def send(m):
        sent.append(m)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


def _inner(seen: list):
    async def app(scope, receive, send):
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        seen.append((scope, body))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    return app


def _expected_401(msg: str) -> bytes:
    return json.dumps({"error": {"message": msg, "type": "auth_error", "param": None, "code": "401"}},
                      separators=(",", ":")).encode()


NO_KEY = "Authentication Error, No api key passed in."
BAD_KEY = "Authentication Error, Invalid api key."
_MULTIPART = "multipart/form-data; boundary=xyz"


# ------------------------------------------------ (a) 401 senza leggere il body
@pytest.mark.parametrize("path", sorted(PROTECTED_POST))
@pytest.mark.parametrize("key,msg", [(None, NO_KEY), ("Bearer sk-wrong", BAD_KEY),
                                     ("Basic abc", NO_KEY), ("Bearer sk-nessuno", BAD_KEY)])
def test_rejects_without_reading_body(authn, path, key, msg):
    seen: list = []
    rx = _Body()
    ctype = _MULTIPART if "audio/trans" in path else "application/json"
    status, headers, body = asyncio.run(_call(EarlyAuthMiddleware(_inner(seen)),
                                              _scope(path, key=key, ctype=ctype), rx))
    assert status == 401 and body == _expected_401(msg)
    assert headers[b"content-type"] == b"application/json"
    assert rx.calls == 0 and seen == []


# ------------------------------------------- (b)/(f) chiave valida: body intatto
@pytest.mark.parametrize("key", [f"Bearer {MASTER}", "Bearer sk-test", f"Bearer {CUSTOM}"])
def test_valid_key_passes_with_body_intact(authn, key):
    seen: list = []
    payload = b'{"model":"m","messages":[]}'
    status, _, _ = asyncio.run(_call(EarlyAuthMiddleware(_inner(seen)),
                                     _scope("/v1/chat/completions", key=key), _Body(body=payload)))
    assert status == 200 and seen[0][1] == payload
    assert dict(seen[0][0]["headers"])[b"authorization"] == key.encode()


def test_profile_key_rules_match_authenticate(authn):
    # chiave deterministica di un profilo con override client_keys: negata come oggi
    for key, ok in (("Bearer sk-other", False), ("Bearer sk-test", True), (f"Bearer {CUSTOM}", True),
                    (f"Bearer {MASTER}x", False)):
        assert authn.authenticate(key).ok is ok
        seen: list = []
        rx = _Body(body=b"{}")
        status, _, _ = asyncio.run(_call(EarlyAuthMiddleware(_inner(seen)),
                                         _scope("/v1/chat/completions", key=key), rx))
        assert (status == 200) is ok and (rx.calls > 0) is ok


# ------------------------------------------------ (d) rotte non toccate
@pytest.mark.parametrize("method,path", [("GET", "/healthz"), ("GET", "/health/liveliness"), ("GET", "/metrics"),
                                         ("GET", "/v1/models"), ("GET", "/bootstrap"), ("GET", "/api/tags"),
                                         ("POST", "/v1/unknown"), ("POST", "/v1/chat/completions/"),
                                         ("POST", "/admin/policy"), ("GET", "/v1/chat/completions")])
def test_unprotected_routes_pass_through(authn, method, path):
    seen: list = []
    status, _, _ = asyncio.run(_call(EarlyAuthMiddleware(_inner(seen)), _scope(path, method=method), _Body(body=b"")))
    assert status == 200 and len(seen) == 1


def test_internal_and_already_checked_skip(authn, monkeypatch):
    calls = []
    monkeypatch.setattr(authn, "authenticate", lambda h: calls.append(h))
    for mark in ("scrocco.internal", "scrocco.early_auth"):
        scope = _scope("/v1/chat/completions")
        scope[mark] = True
        seen: list = []
        status, _, _ = asyncio.run(_call(EarlyAuthMiddleware(_inner(seen)), scope, _Body(body=b"{}")))
        assert status == 200 and seen
    assert calls == []


def test_protected_set_matches_app_routes():
    """Ogni POST /v1/*, /api/* dell'app e' protetta (e viceversa)."""
    from app.main import app

    def walk(routes):                     # FastAPI recente: router inclusi annidati
        for r in routes:
            inner = getattr(r, "original_router", None)
            yield from walk(inner.routes) if inner is not None else (r,)

    posts = {r.path for r in walk(app.routes) if "POST" in (getattr(r, "methods", None) or ())
             and (r.path.startswith("/v1/") or r.path.startswith("/api/"))}
    assert posts == set(PROTECTED_POST)


# ------------------------------------------- (e) stesso 401 dell'handler
_VALID_BODIES = {
    "/v1/chat/completions": b'{"model":"scrocco-llm-test","messages":[{"role":"user","content":"hi"}]}',
    "/v1/images/generations": b'{"model":"x","prompt":"p"}',
    "/v1/videos/generations": b'{"model":"x","prompt":"p"}',
    "/v1/audio/speech": b'{"model":"x","input":"p"}',
    "/v1/systemone": b'{"model":"x","state":{},"questions":{"q":"a"}}',
    "/api/show": b'{"name":"x"}',
}


@pytest.mark.parametrize("path", sorted(_VALID_BODIES))
@pytest.mark.parametrize("key", [None, "Bearer sk-wrong"])
def test_same_401_as_handler(authn, path, key):
    from app.main import app
    bypass = _scope(path, key=key)
    bypass["scrocco.early_auth"] = True                 # salta EarlyAuth: risponde l'handler
    handler = asyncio.run(_call(app, bypass, _Body(body=_VALID_BODIES[path])))
    early = asyncio.run(_call(EarlyAuthMiddleware(_inner([])), _scope(path, key=key), _Body()))
    assert handler[0] == early[0] == 401
    assert handler[2] == early[2]
    assert handler[1][b"content-type"] == early[1][b"content-type"]


@pytest.mark.parametrize("path,msg", [("/v1/audio/speech", "Authentication failed"),
                                      ("/v1/systemone", "Authentication failed"),
                                      ("/v1/audio/transcriptions", "Authentication failed"),
                                      ("/v1/chat/completions", None), ("/api/show", None)])
def test_missing_detail_like_handler(authn, monkeypatch, path, msg):
    """error=None: gli handler audio ripiegano su un messaggio fisso, gli altri no."""
    from app.auth import AuthResult
    monkeypatch.setattr(authn, "authenticate", lambda _h: AuthResult(False, None, None, None))
    rx = _Body()
    status, _, body = asyncio.run(_call(EarlyAuthMiddleware(_inner([])), _scope(path, key="Bearer x"), rx))
    assert status == 401 and json.loads(body)["error"]["message"] == msg and rx.calls == 0


# --------------------------- (c) stack completi: Admission / AffinityProxy
@pytest.mark.parametrize("path", sorted(PROTECTED_POST))
def test_full_app_stack_never_reads_body(authn, path):
    from app.admission import limits_from_policy
    from app.main import app
    lim = limits_from_policy(gw_state.router.policy)
    assert lim.max_inflight or lim.max_streams          # Admission leggerebbe il body
    rx = _Body()
    status, headers, body = asyncio.run(_call(app, _scope(path), rx))
    assert status == 401 and body == _expected_401(NO_KEY) and rx.calls == 0
    assert b"x-request-id" in headers or os.environ.get("GATEWAY_OBSERVABILITY", "1") == "0"


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/api/show", "/v1/audio/transcriptions"])
def test_cluster_public_stack_never_reads_body(authn, path):
    """Come serve.run_worker: EarlyAuth(AffinityProxy(app)); JSON senza header
    di sessione -> AffinityProxy leggerebbe il body per ricavare la sessione."""
    from app.affinity import AffinityProxy
    seen: list = []
    stack = EarlyAuthMiddleware(AffinityProxy(_inner(seen), index=0, workers=2, peers=object()))
    rx = _Body()
    status, _, body = asyncio.run(_call(stack, _scope(path, key="Bearer sk-wrong"), rx))
    assert status == 401 and body == _expected_401(BAD_KEY) and rx.calls == 0 and seen == []


def test_cluster_public_stack_valid_key_body_reaches_app(authn):
    from app.affinity import AffinityProxy
    seen: list = []
    stack = EarlyAuthMiddleware(AffinityProxy(_inner(seen), index=0, workers=1, peers=object()))
    payload = b'{"model":"m","messages":[]}'
    status, _, _ = asyncio.run(_call(stack, _scope("/v1/chat/completions", key="Bearer sk-test"),
                                     _Body(body=payload)))
    assert status == 200 and seen[0][1] == payload and seen[0][0]["scrocco.early_auth"]


def test_full_app_stack_valid_key_reaches_handler(authn):
    """Chiave valida sullo stack completo: il body arriva all'handler (/api/show)."""
    from app.main import app
    rx = _Body(body=b'{"name":"modello-che-non-esiste"}')
    status, _, body = asyncio.run(_call(app, _scope("/api/show", key=f"Bearer {MASTER}"), rx))
    assert status == 404 and b"modello-che-non-esiste" in body and rx.calls >= 1


# ------------------------------------------- log: niente doppioni
def test_auth_logged_once(authn, caplog):
    seen: list = []

    async def handler(scope, receive, send):        # come gli handler: rifanno authenticate
        gw_state.authn.authenticate(dict(scope["headers"]).get(b"authorization", b"").decode())
        await _inner(seen)(scope, receive, send)

    with caplog.at_level(logging.INFO, logger="nx.auth"):
        asyncio.run(_call(EarlyAuthMiddleware(handler), _scope("/v1/chat/completions", key="Bearer sk-test"),
                          _Body(body=b"{}")))
        asyncio.run(_call(EarlyAuthMiddleware(handler), _scope("/v1/chat/completions", key="Bearer sk-wrong"),
                          _Body()))
    msgs = [r.getMessage() for r in caplog.records if r.name == "nx.auth"]
    assert sum("[auth] ok" in m for m in msgs) == 1
    assert sum("NEGATA" in m for m in msgs) == 1
