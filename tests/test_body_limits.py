"""Tetti del body, 404 anticipato e auth admin anticipata (app/earlyauth.py).

- `limits.*` di policy: Content-Length oltre il tetto -> 413 senza `receive`;
  body chunked oltre il tetto -> 413, lettura interrotta subito dopo il
  superamento; tetti distinti JSON/upload/admin; 0 = nessun tetto; hot reload.
- POST /v1/*, /api/* su path sconosciuti: lo STESSO 404 dell'app, body mai letto.
- Scritture /admin/*: lo STESSO 401 degli handler admin, body mai letto.
- Stack completi (singolo: app.main; cluster: EarlyAuth(AffinityProxy(app))):
  nessun layer legge il body quando la risposta e' 413/404/401.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile

import pytest

import app.state as gw_state
from app.auth import AuthManager
from app.config import GatewayConfig
from app.earlyauth import PROTECTED_POST, EarlyAuthMiddleware
from app.policy import Policy

CSV_ROWS = """commento,modello,provider,endpoint,data,context,max_input,priority,scrocco-llm-test,caps
t@x.com,m-a,groq,https://api.groq.com/openai/v1,free,32,8000,0,K-A,text
"""
MASTER = "mk-body-limits-test"
MIB = 1 << 20
_MULTIPART = "multipart/form-data; boundary=xyz"


@pytest.fixture()
def authn(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w") as f:
        f.write(CSV_ROWS)
    monkeypatch.delenv("GATEWAY_ENV", raising=False)
    cfg = GatewayConfig(path, proxy_prefix="scrocco-llm-", seed=1)
    a = AuthManager(cfg, master_key=MASTER)
    monkeypatch.setattr(gw_state, "authn", a)
    yield a
    os.unlink(path)


@pytest.fixture()
def limits(monkeypatch):
    """Imposta i tetti sulla policy viva del router (come un hot reload)."""
    pol = gw_state.router.policy

    def set_(body=None, upload=None, admin=None):
        for name, v in (("limits_max_body_bytes", body), ("limits_max_upload_bytes", upload),
                        ("limits_max_admin_body_bytes", admin)):
            if v is not None:
                monkeypatch.setattr(pol, name, v)
    return set_


class _Body:
    """receive() strumentato: conta le chiamate e i byte serviti."""

    def __init__(self, chunks: int = 1000, size: int = MIB, body: bytes | None = None):
        self.calls = 0
        self.served = 0
        self.chunks, self.size, self.body = chunks, size, body

    async def __call__(self):
        self.calls += 1
        if self.body is not None:
            if self.calls > 1:
                return {"type": "http.disconnect"}
            self.served += len(self.body)
            return {"type": "http.request", "body": self.body, "more_body": False}
        if self.calls > self.chunks:
            return {"type": "http.disconnect"}
        self.served += self.size
        return {"type": "http.request", "body": b"x" * self.size, "more_body": self.calls < self.chunks}


def _scope(path: str, method: str = "POST", key: str | None = None, ctype: str = "application/json",
           length: int | None = None) -> dict:
    headers = [(b"content-type", ctype.encode()), (b"host", b"test")]
    if key is not None:
        headers.append((b"authorization", key.encode()))
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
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
    headers = {k: v for k, v in start["headers"] if k != b"x-request-id"}
    return start["status"], headers, body


def _run(app, scope, receive):
    return asyncio.run(_call(app, scope, receive))


def _inner(seen: list, swallow: bool = False):
    """App di prova che legge tutto il body; swallow=True imita gli handler
    che catturano ogni eccezione della lettura e rispondono 400."""
    async def app(scope, receive, send):
        body = b""
        try:
            while True:
                m = await receive()
                body += m.get("body", b"")
                if not m.get("more_body"):
                    break
        except Exception:
            if not swallow:
                raise
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"invalid JSON body"})
            return
        seen.append((scope, body))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    return app


def _is_413(status, headers, body, limit):
    assert status == 413 and headers[b"content-type"] == b"application/json"
    assert json.loads(body) == {"error": {"message": f"request body too large (limit {limit} bytes)",
                                          "type": "invalid_request_error", "param": None,
                                          "code": "request_too_large"}}
    return True


def _bypass(scope):
    scope = dict(scope)
    scope["scrocco.early_auth"] = True          # salta EarlyAuth: risponde l'app di oggi
    return scope


# ------------------------------------------------------------- policy
def test_policy_defaults_and_parsing():
    p = Policy.from_dict({})
    assert (p.limits_max_body_bytes, p.limits_max_upload_bytes, p.limits_max_admin_body_bytes) == \
        (64 * MIB, 256 * MIB, 32 * MIB)
    p = Policy.from_dict({"limits": {"max_body_bytes": 0, "max_upload_bytes": 5, "max_admin_body_bytes": 7}})
    assert (p.limits_max_body_bytes, p.limits_max_upload_bytes, p.limits_max_admin_body_bytes) == (0, 5, 7)


@pytest.mark.parametrize("raw", [{"limits": []}, {"limits": {"max_body_bytes": -1}},
                                 {"limits": {"max_upload_bytes": True}}, {"limits": {"max_admin_body_bytes": "1"}},
                                 {"limits": {"max_body_bytes": 1.5}}])
def test_policy_invalid(raw):
    with pytest.raises(ValueError):
        Policy.from_dict(raw)


# ------------------------------------------------- (1) Content-Length oltre
@pytest.mark.parametrize("key", [None, f"Bearer {MASTER}"])
def test_content_length_over_cap_413_without_receive(authn, limits, key):
    limits(body=1000)
    seen: list = []
    rx = _Body()
    status, headers, body = _run(EarlyAuthMiddleware(_inner(seen)),
                                 _scope("/v1/chat/completions", key=f"Bearer {MASTER}", length=1001), rx)
    assert _is_413(status, headers, body, 1000) and rx.calls == 0 and seen == []
    # path pubblico/non LLM: il tetto vale lo stesso
    rx = _Body()
    status, headers, body = _run(EarlyAuthMiddleware(_inner(seen)), _scope("/healthz", key=key, length=5000), rx)
    assert _is_413(status, headers, body, 1000) and rx.calls == 0 and seen == []


# ------------------------------------------------- (2) chunked oltre il tetto
@pytest.mark.parametrize("swallow", [False, True])
def test_chunked_over_cap_stops_reading(authn, limits, swallow):
    limits(body=3 * MIB)
    seen: list = []
    rx = _Body(chunks=1000, size=MIB)                 # 1000 MiB annunciati a pezzi
    status, headers, body = _run(EarlyAuthMiddleware(_inner(seen, swallow=swallow)),
                                 _scope("/v1/chat/completions", key=f"Bearer {MASTER}"), rx)
    assert _is_413(status, headers, body, 3 * MIB)
    assert rx.calls == 4 and rx.served == 4 * MIB and seen == []


def test_lying_content_length_counted(authn, limits):
    limits(body=2 * MIB)
    rx = _Body(chunks=10, size=MIB)
    status, headers, body = _run(EarlyAuthMiddleware(_inner([])),
                                 _scope("/v1/chat/completions", key=f"Bearer {MASTER}", length=10), rx)
    assert _is_413(status, headers, body, 2 * MIB) and rx.calls == 3


def test_over_cap_after_response_started_is_cut(authn, limits, caplog):
    """Risposta gia' partita: niente 413 (non si puo'), la lettura si ferma."""
    limits(body=MIB)

    async def early_start(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while (await receive()).get("more_body"):
            pass

    sent: list = []

    async def send(m):
        sent.append(m)

    rx = _Body(chunks=100, size=MIB)
    with caplog.at_level("WARNING", logger="nx.limits"):
        asyncio.run(EarlyAuthMiddleware(early_start)(_scope("/v1/chat/completions", key=f"Bearer {MASTER}"),
                                                     rx, send))
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [200]
    assert rx.calls == 2
    assert any("[limits]" in r.getMessage() for r in caplog.records)


# ------------------------------------------------- (3) sotto il tetto
def test_under_cap_body_intact(authn, limits):
    limits(body=3 * MIB)
    seen: list = []
    rx = _Body(chunks=3, size=MIB)
    status, _, _ = _run(EarlyAuthMiddleware(_inner(seen)),
                        _scope("/v1/chat/completions", key=f"Bearer {MASTER}", length=3 * MIB), rx)
    assert status == 200 and seen[0][1] == b"x" * (3 * MIB)


# ------------------------------------------------- (4) 0 = nessun tetto
def test_zero_means_no_cap(authn, limits):
    limits(body=0, upload=0, admin=0)
    for path, ctype in (("/v1/chat/completions", "application/json"),
                        ("/v1/audio/transcriptions", _MULTIPART)):
        seen: list = []
        rx = _Body(chunks=8, size=MIB)
        status, _, _ = _run(EarlyAuthMiddleware(_inner(seen)),
                            _scope(path, key=f"Bearer {MASTER}", ctype=ctype, length=8 * MIB), rx)
        assert status == 200 and len(seen[0][1]) == 8 * MIB


# ------------------------------------------------- (5) tetti distinti
@pytest.mark.parametrize("path,ctype,size,ok", [
    ("/v1/chat/completions", "application/json", 1500, False),     # JSON: 1000
    ("/v1/chat/completions", "application/json", 900, True),
    ("/v1/audio/transcriptions", _MULTIPART, 1500, True),            # upload: 2000
    ("/v1/audio/transcriptions", _MULTIPART, 2500, False),
    ("/v1/audio/speech", "application/json", 1500, True),            # /v1/audio/* = upload
    ("/v1/images/edits", "application/json", 1500, True),
    ("/v1/images/generations", _MULTIPART, 1500, True),              # multipart = upload
    ("/v1/images/generations", "application/json", 1500, False),
    ("/admin/pressure/inspect", "application/json", 2500, True),     # admin: 3000
    ("/admin/pressure/inspect", "application/json", 3500, False),
])
def test_distinct_caps(authn, limits, path, ctype, size, ok):
    limits(body=1000, upload=2000, admin=3000)
    for length in (size, None):                       # dichiarato e chunked
        seen: list = []
        rx = _Body(chunks=size // 100, size=100) if size % 100 == 0 else None
        status, headers, body = _run(EarlyAuthMiddleware(_inner(seen)),
                                     _scope(path, key=f"Bearer {MASTER}", ctype=ctype, length=length), rx)
        if ok:
            assert status == 200 and len(seen[0][1]) == size
        else:
            limit = 3000 if path.startswith("/admin/") else (2000 if "audio" in path else 1000)
            assert _is_413(status, headers, body, limit) and seen == []
            assert rx.calls == (0 if length is not None else limit // 100 + 1)


# ------------------------------------------------- (6) hot reload
def test_hot_reload_of_cap(authn, monkeypatch):
    def go():
        seen: list = []
        return _run(EarlyAuthMiddleware(_inner(seen)),
                    _scope("/v1/chat/completions", key=f"Bearer {MASTER}"), _Body(chunks=20, size=100))[0]

    monkeypatch.setattr(gw_state.router, "policy", Policy.from_dict({"limits": {"max_body_bytes": 1000}}))
    assert go() == 413
    monkeypatch.setattr(gw_state.router, "policy", Policy.from_dict({"limits": {"max_body_bytes": 5000}}))
    assert go() == 200
    monkeypatch.setattr(gw_state.router.policy, "limits_max_body_bytes", 1999)
    assert go() == 413


def test_internal_requests_not_rechecked(authn, limits):
    limits(body=100)
    for mark in ("scrocco.internal", "scrocco.early_auth"):
        scope = _scope("/v1/chat/completions", length=5000)
        scope[mark] = True
        seen: list = []
        status, _, _ = _run(EarlyAuthMiddleware(_inner(seen)), scope, _Body(chunks=50, size=100))
        assert status == 200 and len(seen[0][1]) == 5000


# ------------------------------------------------- (7) POST su path sconosciuti
_UNKNOWN = ["/v1/foo", "/api/foo", "/v1/embeddings", "/v1/completions", "/v1/responses", "/v1/messages",
            "/api/chat", "/api/generate", "/v1/chat/completions/extra"]


@pytest.mark.parametrize("path", _UNKNOWN)
@pytest.mark.parametrize("key", [None, f"Bearer {MASTER}"])
def test_unknown_post_same_404_never_reads(authn, path, key):
    from app.main import app
    today = _run(app, _bypass(_scope(path, key=key)), _Body(body=b"{}"))
    rx = _Body()
    early = _run(app, _scope(path, key=key), rx)
    assert today[0] == early[0] == 404
    assert today == early and early[2] == b'{"detail":"Not Found"}'
    assert rx.calls == 0
    seen: list = []
    rx = _Body()
    assert _run(EarlyAuthMiddleware(_inner(seen)), _scope(path, key=key), rx)[0] == 404
    assert rx.calls == 0 and seen == []


@pytest.mark.parametrize("method,path", [("PUT", "/v1/chat/completions"), ("POST", "/v1/chat/completions/"),
                                         ("POST", "/v1/models"), ("POST", "/admin/policy"),
                                         ("POST", "/admin/policy/"), ("PUT", "/admin/policy")])
def test_method_mismatch_and_slash_unchanged(authn, method, path):
    """405/307 di oggi: passano oltre come prima (stessa risposta dell'app)."""
    from app.main import app
    today = _run(app, _bypass(_scope(path, method=method)), _Body(body=b"{}"))
    now = _run(app, _scope(path, method=method), _Body(body=b"{}"))
    assert today == now and now[0] in (405, 307)


def _route_paths():
    from app.main import app

    def walk(routes):
        for r in routes:
            inner = getattr(r, "original_router", None)
            yield from walk(inner.routes) if inner is not None else (r,)
    return list(walk(app.routes))


def test_known_post_routes_are_the_protected_ones():
    """Le POST /v1, /api registrate sono esattamente PROTECTED_POST: nessuna
    POST LLM pubblica che il 404 anticipato possa toccare."""
    posts = {r.path for r in _route_paths() if "POST" in (getattr(r, "methods", None) or ())
             and (r.path.startswith("/v1/") or r.path.startswith("/api/"))}
    assert posts == set(PROTECTED_POST)


@pytest.mark.parametrize("path", sorted(PROTECTED_POST))
def test_registered_post_routes_reach_handler(authn, path):
    seen: list = []
    ctype = _MULTIPART if "audio/trans" in path else "application/json"
    status, _, _ = _run(EarlyAuthMiddleware(_inner(seen)), _scope(path, key=f"Bearer {MASTER}", ctype=ctype),
                        _Body(body=b'{"a":1}'))
    assert status == 200 and seen[0][1] == b'{"a":1}'


# ------------------------------------------------- (8) admin
def _admin_writes():
    out = []
    for r in _route_paths():
        methods = (getattr(r, "methods", None) or set()) - {"GET", "HEAD"}
        if r.path.startswith("/admin/"):
            for m in sorted(methods):
                out.append((m, re.sub(r"\{[^}]+\}", "x", r.path)))
    return out


def test_admin_write_routes_exist():
    routes = _admin_writes()
    assert len(routes) >= 25 and ("PUT", "/admin/csv") in routes and ("DELETE", "/admin/replay") in routes


@pytest.mark.parametrize("key", [None, "Bearer sk-test", "Bearer sk-wrong", f"Bearer {MASTER}x"])
def test_admin_write_unauth_same_401_never_reads(authn, monkeypatch, tmp_path, key):
    from app.main import app
    monkeypatch.setattr(gw_state, "VAR_DIR", tmp_path)       # lock di _config_write_guard su tmp
    for method, path in _admin_writes():
        today = _run(app, _bypass(_scope(path, method=method, key=key)), _Body(body=b"{}"))
        rx = _Body()
        early = _run(app, _scope(path, method=method, key=key), rx)
        assert today[0] == early[0] == 401, (method, path)
        assert today == early, (method, path)
        assert json.loads(early[2]) == {"error": {"message": "admin only: master key richiesta",
                                                  "type": "auth_error"}}
        assert rx.calls == 0, (method, path)


def test_admin_unknown_write_same_404(authn):
    from app.main import app
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        today = _run(app, _bypass(_scope("/admin/nope", method=method)), _Body(body=b"{}"))
        rx = _Body()
        assert _run(app, _scope("/admin/nope", method=method), rx) == today and today[0] == 404
        assert rx.calls == 0


def test_admin_master_body_intact(authn):
    seen: list = []
    payload = b'{"session_id":"s1","unique":"x"}'
    status, _, _ = _run(EarlyAuthMiddleware(_inner(seen)),
                        _scope("/admin/pressure/inspect", key=f"Bearer {MASTER}"), _Body(body=payload))
    assert status == 200 and seen[0][1] == payload
    # app completa: il body arriva all'handler (JSON invalido -> 400 dell'handler)
    from app.main import app
    rx = _Body(body=b"not json")
    status, _, body = _run(app, _scope("/admin/pressure/inspect", key=f"Bearer {MASTER}"), rx)
    assert status == 400 and json.loads(body) == {"error": {"message": "invalid JSON body"}} and rx.calls >= 1


@pytest.mark.parametrize("key", [None, f"Bearer {MASTER}"])
def test_admin_get_unchanged(authn, key):
    from app.main import app
    for path in ("/admin/deployments", "/admin/policy", "/admin/replay"):
        today = _run(app, _bypass(_scope(path, method="GET", key=key)), _Body(body=b""))
        now = _run(app, _scope(path, method="GET", key=key), _Body(body=b""))
        assert today[0] == now[0] and (key is not None or now[0] == 401)
        if key is None:
            assert today == now


# ------------------------------------------------- (9) stack completi
def _cluster(app):
    from app.affinity import AffinityProxy
    return EarlyAuthMiddleware(AffinityProxy(app, index=0, workers=2, peers=object()))


@pytest.mark.parametrize("case", ["413-cl", "404", "401-llm", "401-admin"])
@pytest.mark.parametrize("mode", ["single", "cluster"])
def test_full_stacks_never_read_body(authn, limits, case, mode):
    from app.main import app
    limits(body=1000, admin=1000)
    stack = app if mode == "single" else _cluster(app)
    scope = {"413-cl": _scope("/v1/chat/completions", key=f"Bearer {MASTER}", length=10 * MIB),
             "404": _scope("/v1/embeddings", key=f"Bearer {MASTER}"),
             "401-llm": _scope("/v1/chat/completions"),
             "401-admin": _scope("/admin/policy", method="PATCH", key="Bearer sk-test")}[case]
    rx = _Body()
    status, _, _ = _run(stack, scope, rx)
    assert status == {"413-cl": 413, "404": 404, "401-llm": 401, "401-admin": 401}[case]
    assert rx.calls == 0


@pytest.mark.parametrize("mode", ["single", "cluster"])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/admin/sessions/release"])
def test_full_stacks_chunked_over_cap(authn, limits, mode, path):
    """Admission (singolo) / AffinityProxy (cluster) leggono il body: si
    fermano al superamento del tetto e la risposta e' il 413."""
    from app.main import app
    limits(body=MIB, admin=MIB)
    stack = app if mode == "single" else _cluster(app)
    rx = _Body(chunks=1000, size=MIB // 4)
    status, headers, body = _run(stack, _scope(path, key=f"Bearer {MASTER}"), rx)
    assert _is_413(status, headers, body, MIB) and rx.calls == 5
