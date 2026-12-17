"""Streaming anti-stallo: lo stream verso il client NON parte finche' non
arriva CONTENUTO DI RISPOSTA reale.

- entro `stream_first_content_ms`: upstream vuoto/errore/lento -> rotazione
  trasparente (nessun byte al client);
- catena esaurita -> HTTP 503 retryable (mai un turno/stream finto)
  (contenuto in chiaro + finish_reason=stop + [DONE]); mai un `{"error"}`;
- post-commit (contenuto gia' partito): il watchdog puo' solo raffreddare il
  deployment, mai iniettare byte.

`app.main` va importato SOLO dentro funzioni/fixture (mai a livello di modulo).
"""
import asyncio

import pytest
from fastapi.responses import JSONResponse, StreamingResponse
from app import chat_stream
from app import sse_utils
from app import stream_verdicts
import app.state as gw_state
from conftest import register_fake_deployment, stub_fallback_chain


@pytest.fixture()
def M():
    import app.main as _M
    qj = gw_state.router.policy.qc_json
    qs = gw_state.router.policy.qc_sanity
    snap = (qj.stream_first_content_ms, qj.stream_total_deadline_ms,
            qj.stream_commit_include_reasoning, qj.stream_hold_until_finish,
            qs.rotate_on_length_empty,
            qj.stream_parachute_no_timeout)
    cooldown_keys = set(gw_state.router._cooldown)
    groups_keys = set(gw_state.config.groups)
    yield _M
    (qj.stream_first_content_ms, qj.stream_total_deadline_ms,
     qj.stream_commit_include_reasoning, qj.stream_hold_until_finish,
     qs.rotate_on_length_empty,
     qj.stream_parachute_no_timeout) = snap
    for k in list(gw_state.router._cooldown):
        if k not in cooldown_keys:
            gw_state.router._cooldown.pop(k, None)
    for k in list(gw_state.config.groups):
        if k not in groups_keys:
            gw_state.config.groups.pop(k, None)


def _fake_stream_response(chunks, delay=0.0):
    async def _stream_response(dep, payload, **kwargs):
        state = {"closed": False}

        async def _gen():
            try:
                for c in chunks:
                    if state["closed"]:
                        return
                    if delay:
                        await asyncio.sleep(delay)
                    yield c
            finally:
                # emula il finally del forwarder (resp.aclose()): si esegue
                # quando il generator viene chiuso/abbandonato.
                state["closed"] = True

        return _gen()
    return _stream_response


def _a_dep(M):
    for _grp, deps in gw_state.config.groups.items():
        if deps:
            return deps[0]
    # due deployment nello stesso gruppo: serve un'alternativa per la
    # rotazione (i test "rotates_until_exhausted" richiedono len(seen) >= 2).
    first = register_fake_deployment()
    register_fake_deployment(name=first["group"], idx=1)
    return first


def _set(M, first_ms=20000, deadline_ms=90000, incl_reason=False,
         rotate_length=False, hold=True):
    qj = gw_state.router.policy.qc_json
    qj.stream_first_content_ms = first_ms
    qj.stream_total_deadline_ms = deadline_ms
    qj.stream_commit_include_reasoning = incl_reason
    qj.stream_hold_until_finish = hold
    gw_state.router.policy.qc_sanity.rotate_on_length_empty = rotate_length


async def _drain(resp):
    out = b""
    try:
        async for c in resp.body_iterator:
            out += c
    except asyncio.CancelledError:
        raise
    return out


# ------------------------------------------------------------ _peek_stream
def test_peek_answer_content(M):
    chunk = b'data: {"choices":[{"delta":{"content":"ciao"}}]}\n\n'

    async def gen():
        yield chunk
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, False))
    assert v == "content" and buf == [chunk] and pend is None


def test_peek_reasoning_only_is_not_content(M):
    chunk = b'data: {"choices":[{"delta":{"reasoning_content":"penso"}}]}\n\n'

    async def gen():
        yield chunk                       # solo reasoning, poi lo stream resta muto
        await asyncio.sleep(1)
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 60, False))
    assert v == "timeout"                 # niente answer entro il budget
    if pend is not None:
        pend.cancel()


def test_peek_reasoning_counts_when_enabled(M):
    chunk = b'data: {"choices":[{"delta":{"reasoning_content":"penso"}}]}\n\n'

    async def gen():
        yield chunk
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, True))
    assert v == "content"


def test_peek_one_tiny_token_then_death_does_not_commit(M):
    """Un solo token poi lo stream muore (niente finish, niente [DONE]) ->
    NON impegna lo stream: timeout -> rotazione."""
    async def gen():
        yield b'data: {"choices":[{"delta":{"content":"E"}}]}\n\n'
        await asyncio.sleep(1)             # poi muto
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 80, False, 40))
    assert v == "timeout"
    if pend is not None:
        pend.cancel()


def test_peek_short_but_complete_answer_commits(M):
    """Risposta breve ma COMPLETA (finish_reason) -> impegna."""
    async def gen():
        yield b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
        yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, False, 40))
    assert v == "content"


def test_peek_reaches_min_chars_commits(M):
    long = "x" * 50
    async def gen():
        yield ('data: {"choices":[{"delta":{"content":"%s"}}]}\n\n'
               % long).encode()
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, False, 40))
    assert v == "content"


def test_peek_finish_reason_no_content_is_empty_eof(M):
    chunk = b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'

    async def gen():
        yield chunk
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, False))
    assert v == "empty_eof" and meta["finish_reason"] == "length"


def test_peek_error_event(M):
    chunk = b'data: {"error":{"message":"boom"}}\n\n'

    async def gen():
        yield chunk
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, False))
    assert v == "error"


def test_peek_provider_error_as_delta_content_is_error(M):
    """Provider che mette il proprio envelope d'errore DENTRO delta.content:
    non e' risposta reale -> verdict error (rotazione)."""
    inner = '{"type":"error","error":{"type":"server_error","message":"[404]"}}'
    chunk = ('data: {"choices":[{"delta":{"content":%s}}]}\n\n'
             % __import__("json").dumps(inner)).encode()

    async def gen():
        yield chunk
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 500, False, 40))
    assert v == "error"


def test_peek_empty_eof(M):
    async def gen():
        return
        yield b""
    v, buf, pend, meta = asyncio.run(sse_utils._peek_stream(gen(), 200, False))
    assert v == "empty_eof" and buf == []


def test_peek_timeout_keeps_pending(M):
    async def gen():
        await asyncio.sleep(0.5)
        yield b"data: {}\n\n"

    async def _run():
        v, buf, pend, meta = await sse_utils._peek_stream(gen(), 50, False)
        assert v == "timeout" and pend is not None
        assert await pend == b"data: {}\n\n"       # non cancellata a meta' frame
    asyncio.run(_run())


# ----------------------------------------------------- helper puri
def test_delta_helpers(M):
    ans = {"choices": [{"delta": {"content": "x"}}]}
    rea = {"choices": [{"delta": {"reasoning_content": "y"}}]}
    tc = {"choices": [{"delta": {"tool_calls": [{"id": "a"}]}}]}
    assert sse_utils._delta_has_answer(ans) and not sse_utils._delta_has_answer(rea)
    assert sse_utils._delta_has_answer(tc)
    assert sse_utils._delta_has_content(rea)              # reasoning conta come "content"
    assert sse_utils._chunk_finish_reason(
        {"choices": [{"finish_reason": "stop"}]}) == "stop"


# --------------------------------------------------- flusso end-to-end
def test_e2e_happy_stream_passthrough(M, monkeypatch):
    _set(M)
    dep = _a_dep(M)
    gw_state.router._cooldown.pop(dep["unique"], None)
    chunks = [
        b'data: {"choices":[{"delta":{"content":"ris"}}]}\n\n',
        b'data: {"choices":[{"delta":{"content":"posta"}}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    monkeypatch.setattr(gw_state.forwarder, "stream_response",
                        _fake_stream_response(chunks))

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, StreamingResponse)
        return await _drain(resp)
    out = asyncio.run(_run())
    assert b'"ris"' in out and b'"posta"' in out and b"[DONE]" in out
    assert b'"error"' not in out
    assert dep["unique"] not in gw_state.router._cooldown


def test_e2e_empty_stream_no_alternative_returns_503(M, monkeypatch):
    """Stream vuoto + nessun deployment alternativo (profile=None) -> errore
    503 RETRYABLE PULITO (mai uno stream/turno finto)."""
    _set(M, first_ms=2000)
    dep = _a_dep(M)

    async def _empty(dep, payload, **kwargs):
        async def _g():
            return
            yield b""
        return _g()
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _empty)

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        return await chat_stream._stream_with_fallback(None, dep, payload, scope="chain")
    resp = asyncio.run(_run())
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert b"upstream_unavailable" in resp.body
    assert resp.headers.get("retry-after") == "2"


def test_e2e_length_empty_rotates_until_exhausted(M, monkeypatch):
    """finish_reason=length + zero answer (con rotate_on_length_empty=False):
    la troncatura auto-inflitta NON viene mai consegnata al client; si prova
    ogni alternativa disponibile e solo a catena esaurita si risponde 503
    retryable (semantica decisa: 503 al client solo se non c'e' nulla altro)."""
    _set(M, first_ms=2000, rotate_length=False)
    dep = _a_dep(M)
    stub_fallback_chain(monkeypatch, gw_state.router,
                        gw_state.config.groups[dep["group"]][1:])
    seen = []

    async def _len_empty(d, payload, **kwargs):
        seen.append(d["unique"])
        async def _g():
            yield (b'data: {"choices":[{"delta":{},'
                   b'"finish_reason":"length"}]}\n\n')
        return _g()
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _len_empty)

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        return await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
    resp = asyncio.run(_run())
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert len(seen) >= 2                        # ha provato piu' alternative
    assert dep["unique"] not in gw_state.router._cooldown   # length-empty non punisce


def test_e2e_reasoning_then_finish_no_answer_rotates_until_exhausted(M, monkeypatch):
    """Modello che RAGIONA poi CHIUDE senza risposta: nessuna alternativa puo'
    produrre una risposta, ma si prova comunque fino a esaurimento -> 503
    (la mancanza di risposta non e' un troncamento: nessuna penale)."""
    _set(M, first_ms=2000)
    dep = _a_dep(M)
    stub_fallback_chain(monkeypatch, gw_state.router,
                        gw_state.config.groups[dep["group"]][1:])
    gw_state.router._cooldown.pop(dep["unique"], None)
    seen = []

    async def _reason_only(d, payload, **kwargs):
        seen.append(d["unique"])
        async def _g():
            yield (b'data: {"choices":[{"delta":'
                   b'{"reasoning_content":"sto pensando..."}}]}\n\n')
            yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            yield b"data: [DONE]\n\n"
        return _g()
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _reason_only)

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        return await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
    resp = asyncio.run(_run())
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert len(seen) >= 2                        # ha provato piu' alternative
    assert dep["unique"] not in gw_state.router._cooldown


def test_e2e_reasoning_truncated_no_finish_rotates(M, monkeypatch):
    """Reasoning TRONCATO (niente finish_reason): e' un troncamento upstream ->
    si ROTA verso un altro deployment (+ mark_failed sul primo)."""
    _set(M, first_ms=2000)
    dep = _a_dep(M)
    stub_fallback_chain(monkeypatch, gw_state.router,
                        gw_state.config.groups[dep["group"]][1:])
    gw_state.router._cooldown.pop(dep["unique"], None)
    seen = []

    async def _trunc(d, payload, **kwargs):
        seen.append(d["unique"])
        async def _g():
            yield (b'data: {"choices":[{"delta":'
                   b'{"reasoning_content":"penso e poi la linea cade"}}]}\n\n')
            # niente finish_reason, niente [DONE]: troncato
        return _g()
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _trunc)

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        return await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
    resp = asyncio.run(_run())
    # ogni dep tronca -> ha provato >1 dep, poi 503 retryable (mai turno finto)
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert len(seen) >= 2                                 # ha provato >1 dep
    assert dep["unique"] in gw_state.router._cooldown            # primo penalizzato


def test_e2e_post_commit_truncation_only_cools_down(M, monkeypatch):
    """Contenuto -> commit al client -> troncamento: nessun artefatto verso il
    client, ma il deployment va in cooldown. Con hold disattivato (si consegna
    il primo contenuto prima della chiusura pulita) per esercitare il percorso
    post-commit."""
    _set(M, first_ms=2000, hold=False)
    dep = _a_dep(M)
    gw_state.router._cooldown.pop(dep["unique"], None)
    chunks = [
        b'data: {"choices":[{"delta":{"content":"' + b"m" * 60 + b'"}}]}\n\n',
        # niente [DONE], niente finish_reason -> troncato
    ]
    monkeypatch.setattr(gw_state.forwarder, "stream_response",
                        _fake_stream_response(chunks))

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, StreamingResponse)
        return await _drain(resp)
    out = asyncio.run(_run())
    assert b"m" * 60 in out and b'"error"' not in out
    assert dep["unique"] in gw_state.router._cooldown


# ------------------------------------------- paracadute (-go/-fallback)
def _mute_stream_response():
    """Upstream che NON produce contenuto entro il budget: _peek_stream ->
    timeout. Resta muto oltre il clamp minimo di fc_ms (2s), poi yielda un
    chunk non-answer (che non committa) e termina."""
    async def _stream_response(dep, payload, **kwargs):
        async def _gen():
            await asyncio.sleep(3.0)      # oltre fc_ms clamp (2s) -> timeout
            yield b"data: {}\n\n"          # non-answer, non committa
        return _gen()
    return _stream_response


def _parachute_dep(M, suffix="-go"):
    base = "scrocco-llm-test" + suffix
    dep = {"unique": base + "__fake__0", "group": base,
           "model": "fake-model", "api_key": "sk-fake",
           "api_base": "https://fake.test/v1"}
    gw_state.config.groups.setdefault(base, [dep])
    return dep


def test_parachute_go_timeout_transmits_not_503(M, monkeypatch):
    """SENZA hold, sulla catena -go (paracadute) il timeout primo-contenuto NON
    produce 503: lo stream parte comunque (comportamento storico live)."""
    qj = gw_state.router.policy.qc_json
    qj.stream_first_content_ms = 60
    qj.stream_parachute_no_timeout = True
    monkeypatch.setattr(qj, "stream_hold_until_finish", False, raising=False)
    dep = _parachute_dep(M, suffix="-go")
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _mute_stream_response())

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, StreamingResponse), "deve trasmettere, non 503"
        await _drain(resp)
    asyncio.run(_run())


def test_parachute_go_timeout_hold_empty_buffer_is_503(M, monkeypatch):
    """HOLD attivo: -go timeout con buffer VUOTO -> resta timeout -> 503
    (mai una risposta vuota/live al client)."""
    qj = gw_state.router.policy.qc_json
    qj.stream_first_content_ms = 60
    qj.stream_parachute_no_timeout = True
    monkeypatch.setattr(qj, "stream_hold_until_finish", True, raising=False)
    dep = _parachute_dep(M, suffix="-go")
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _mute_stream_response())

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, JSONResponse) and resp.status_code == 503
    asyncio.run(_run())


def test_parachute_go_timeout_hold_partial_buffer_transmits(M, monkeypatch):
    """HOLD attivo: -go timeout con buffer PARZIALE -> consegna bufferizzata
    (mai byte live), cosi' il tool repair hold gira sul buffer."""
    qj = gw_state.router.policy.qc_json
    qj.stream_first_content_ms = 60
    qj.stream_parachute_no_timeout = True
    monkeypatch.setattr(qj, "stream_hold_until_finish", True, raising=False)
    monkeypatch.setattr(qj, "stream_hold_idle_ms", 80, raising=False)
    dep = _parachute_dep(M, suffix="-go")
    chunk = (b'data: {"choices":[{"delta":{"content":"'
             + b"x" * 60 + b'"}}]}\n\n')

    async def _stream_response(dep, payload, **kwargs):
        async def _gen():
            yield chunk
            await asyncio.sleep(5.0)      # poi muto -> idle timeout
        return _gen()
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _stream_response)

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, StreamingResponse), "hold: consegna il buffer"
        return await _drain(resp)
    out = asyncio.run(_run())
    assert b"x" * 60 in out


def test_parachute_go_timeout_legacy_503(M, monkeypatch):
    """Parametro disattivato (stream_parachute_no_timeout=False): sulla -go il
    timeout resta rotazione/503 (utile con molte chiavi valide in catena)."""
    qj = gw_state.router.policy.qc_json
    qj.stream_first_content_ms = 60
    qj.stream_parachute_no_timeout = False
    dep = _parachute_dep(M, suffix="-go")
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _mute_stream_response())

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, JSONResponse) and resp.status_code == 503
    asyncio.run(_run())


def test_parachute_does_not_affect_dims(M, monkeypatch):
    """I -dim NON sono paracadute: il timeout primo-contenuto resta timeout
    (rotazione) anche col parametro attivo — comportamento invariato."""
    qj = gw_state.router.policy.qc_json
    qj.stream_first_content_ms = 60
    qj.stream_parachute_no_timeout = True
    dep = _parachute_dep(M, suffix="-200k")
    monkeypatch.setattr(gw_state.forwarder, "stream_response", _mute_stream_response())

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", dep, payload, scope="chain")
        assert isinstance(resp, JSONResponse) and resp.status_code == 503
    asyncio.run(_run())


def test_parachute_verdict_helper(M):
    pol = gw_state.router.policy
    dep_go = {"group": "scrocco-llm-test-go"}
    dep_fb = {"group": "scrocco-llm-test-fallback"}
    dep_dim = {"group": "scrocco-llm-test-200k"}
    pol.qc_json.stream_parachute_no_timeout = True
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_go, pol) == "content"
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_fb, pol) == "content"
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_dim, pol) == "timeout"
    assert stream_verdicts._parachute_verdict("empty_eof", pol.qc_json, dep_go, pol) == "empty_eof"
    # HOLD: consegna bufferizzata solo se c'e' un buffer parziale da mandare
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_go, pol,
                                hold=True, has_buffer=True) == "content"
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_go, pol,
                                hold=True, has_buffer=False) == "timeout"
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_fb, pol,
                                hold=True, has_buffer=False) == "timeout"
    pol.qc_json.stream_parachute_no_timeout = False
    assert stream_verdicts._parachute_verdict("timeout", pol.qc_json, dep_go, pol) == "timeout"


# ------------------------------------------------- client disconnesso durante lo stream
class _FakeRequest:
    """Minimo stub di Starlette Request: is_disconnected() True dopo un attimo."""

    def __init__(self, disconnect_after=0.05):
        self._t = disconnect_after
        self._start = None

    async def is_disconnected(self):
        import time as _t
        if self._start is None:
            self._start = _t.monotonic()
        return _t.monotonic() - self._start > self._t


def test_client_disconnect_aborts_upstream_and_no_cooldown(M, monkeypatch):
    """Se il client si disconnette a meta' stream, il task dello streaming
    viene cancellato subito (niente token sprecati) e il deployment NON finisce
    in cooldown (non e' colpa sua). hold disattivato per far partire subito il
    contenuto verso il client."""
    _set(M, first_ms=100, hold=False)
    dep = _a_dep(M)
    gw_state.router._cooldown.pop(dep["unique"], None)
    # primo chunk grande (commit immediato, >= min_chars), poi 50 chunk lenti
    big = b'data: {"choices":[{"delta":{"content":"' + b"x" * 80 + b'"}}]}\n\n'
    chunks = [big] + [b'data: {"choices":[{"delta":{"content":"y%d"}}]}\n\n' % i
                      for i in range(50)]
    monkeypatch.setattr(gw_state.forwarder, "stream_response",
                        _fake_stream_response(chunks, delay=0.05))

    async def _run():
        payload = {"model": dep["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        req = _FakeRequest(disconnect_after=0.1)
        resp = await chat_stream._stream_with_fallback(
            "test", dep, payload, scope="chain", request=req)
        assert isinstance(resp, StreamingResponse)
        # il drain gira in un task figlio: quando il monitor rileva la
        # disconnessione, cancella QUESTO task (come fa Starlette con la
        # StreamingResponse) -> il drain si interrompe.
        t0 = _monotonic()
        consumed = []

        async def _drain_child():
            async for c in resp.body_iterator:
                consumed.append(c)

        task = asyncio.create_task(_drain_child())
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        # termina MOLTO prima di consumare tutti i 51 chunk lenti (~2.5s)
        assert _monotonic() - t0 < 1.5, f"drain troppo lento ({_monotonic()-t0:.2f}s)"
        # non tutti i chunk lenti sono stati consumati -> upstream interrotto
        out = b"".join(consumed)
        assert b"y49" not in out, "l'upstream non e' stato interrotto"
    asyncio.run(_run())
    # il deployment NON deve essere punito (client-aborted, non colpa sua)
    assert dep["unique"] not in gw_state.router._cooldown


def _monotonic():
    import time as _t
    return _t.monotonic()


# ------------------------------------------- tool call testuali (synth)
_TXT_TC = (b'data: {"choices":[{"delta":{"content":"<function=read>'
           b'<parameter=filePath>/x.txt</parameter></function>'
           + b" " * 60 + b'"}}]}\n\n')
_TXT_TOOLS = [{"type": "function",
               "function": {"name": "read", "parameters": {}}}]
_STOP_DONE = [b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
              b"data: [DONE]\n\n"]


def _tracked_stream_response(seq, closed):
    """`seq[i]` = chunk dell'i-esimo tentativo; `closed` conta i generator
    upstream chiusi (finally)."""
    calls = []

    async def _stream_response(dep, payload, **kwargs):
        calls.append(dep["unique"])
        chunks = seq[min(len(calls) - 1, len(seq) - 1)]

        async def _gen():
            try:
                for c in chunks:
                    yield c
            finally:
                closed.append(dep["unique"])
        return _gen()
    return _stream_response, calls


@pytest.mark.parametrize("hold", [False, True])
def test_synth_text_toolcall_releases_inflight_and_stream(M, monkeypatch, hold):
    """Tool call testuale convertita (ramo `_synth` del relay): a fine
    risposta inflight torna a zero e lo stream upstream viene chiuso."""
    _set(M, hold=hold)
    dep = register_fake_deployment()
    monkeypatch.setattr(chat_stream, "looks_like_fake_tool_call",
                        lambda *a, **k: None)
    closed = []
    sr, _calls = _tracked_stream_response([[_TXT_TC] + _STOP_DONE], closed)
    monkeypatch.setattr(gw_state.forwarder, "stream_response", sr)
    st = gw_state.router.stats_for(dep["unique"])
    before = (st.inflight, st.inflight_tokens)

    async def _run():
        payload = {"model": dep["model"], "tools": _TXT_TOOLS, "stream": True,
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback(
            "test", dep, payload, scope="chain", ctx=1000)
        assert isinstance(resp, StreamingResponse)
        out = await _drain(resp)
        return out, list(closed)
    out, closed_at_end = asyncio.run(_run())
    assert b'"tool_calls"' in out
    st = gw_state.router.stats_for(dep["unique"])
    assert (st.inflight, st.inflight_tokens) == before
    assert closed_at_end == [dep["unique"]]


def test_synth_not_carried_over_to_next_attempt(M, monkeypatch):
    """La tool call sintetica di un tentativo SCARTATO (fake_tool_call) non
    deve essere emessa al posto della risposta del deployment successivo."""
    _set(M, hold=False)
    a = register_fake_deployment()
    b = register_fake_deployment(name=a["group"], idx=1)
    verdicts = iter(["pat"])
    monkeypatch.setattr(chat_stream, "looks_like_fake_tool_call",
                        lambda *x, **k: next(verdicts, None))
    monkeypatch.setattr(
        gw_state.router, "force_escalation",
        lambda *x, **k: b if b["unique"] not in (k.get("tried") or set())
        else None)
    closed = []
    sr, calls = _tracked_stream_response(
        [[_TXT_TC] + _STOP_DONE,
         [b'data: {"choices":[{"delta":{"content":"RISPOSTA VERA DEL '
          b'SECONDO deployment, abbastanza lunga"}}]}\n\n'] + _STOP_DONE],
        closed)
    monkeypatch.setattr(gw_state.forwarder, "stream_response", sr)

    async def _run():
        payload = {"model": a["model"], "tools": _TXT_TOOLS, "stream": True,
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback(
            "test", a, payload, scope="chain", ctx=1000)
        assert isinstance(resp, StreamingResponse)
        return await _drain(resp)
    out = asyncio.run(_run())
    assert calls == [a["unique"], b["unique"]]
    assert b"SECONDO" in out
    assert b'"tool_calls"' not in out
    for d in (a, b):
        assert gw_state.router.stats_for(d["unique"]).inflight == 0


def test_unexpected_exception_closes_stream_and_lease(M, monkeypatch):
    """Eccezione imprevista a stream gia' aperto: l'upstream viene chiuso e
    la lease per chiave rilasciata (come `_close_rejected_attempt`)."""
    _set(M, hold=False)
    dep = register_fake_deployment()
    monkeypatch.setattr(gw_state.router.policy, "key_concurrency_enabled",
                        True, raising=False)

    def _boom(*a, **k):
        raise RuntimeError("parser rotto")
    monkeypatch.setattr(chat_stream, "parse_text_toolcalls", _boom)
    stub_fallback_chain(monkeypatch, gw_state.router, [])
    closed = []
    sr, _calls = _tracked_stream_response([[_TXT_TC] + _STOP_DONE], closed)
    monkeypatch.setattr(gw_state.forwarder, "stream_response", sr)

    async def _run():
        payload = {"model": dep["model"], "tools": _TXT_TOOLS, "stream": True,
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback(
            "test", dep, payload, scope="chain", ctx=1000)
        return resp, list(closed), gw_state.router.key_inflight(dep)
    resp, closed_at_return, leases = asyncio.run(_run())
    gw_state.router._key_leases().clear()
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert closed_at_return == [dep["unique"]]
    assert leases == 0
    assert gw_state.router.stats_for(dep["unique"]).inflight == 0
