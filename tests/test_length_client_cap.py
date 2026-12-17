"""Troncamento VOLUTO dal client (finish_reason=length sul suo max_tokens /
max_completion_tokens): la risposta esce cosi' com'e', per TUTTI i provider e
percorsi (stream/non-stream, hold e non), senza 503, rotazione o cooldown.
Troncamento NON voluto (si ferma prima del limite chiesto, o nessun limite del
client) -> comportamento di prima (rotazione/hold).

Incidente: `mistral-small-latest` (api_style=conversations, hold) con
max_tokens=20 -> 503 `length_truncated`: in hold il peek dava il verdetto sul
chunk finish=length PRIMA del chunk usage (l'adapter lo emette dopo), e la
stima chars/4 >= req_max-2 non bastava per un testo di 20 token.

`app.main` va importato SOLO dentro funzioni/fixture (mai a livello modulo).
"""
import asyncio
import json

import httpx
import pytest
from fastapi.responses import JSONResponse

from app import chat_stream
from app import sse_utils
from app.forwarder import (Forwarder, UpstreamError, _client_max_tokens,
                           _is_client_length_cap,
                           _length_truncated_should_fail)
import app.state as gw_state

from test_protocol_conversations import _sse_conv, _split


def _c(text):
    return ('data: ' + json.dumps({"choices": [{"delta": {"content": text}}]})
            + '\n\n').encode()


LENGTH = b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
STOP = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
DONE = b"data: [DONE]\n\n"


def _usage(ct, pt=10):
    return ('data: ' + json.dumps({"choices": [], "usage": {
        "prompt_tokens": pt, "completion_tokens": ct,
        "total_tokens": pt + ct}}) + '\n\n').encode()


# ~20 token reali di Mistral in italiano: 61 char (61/4 = 15 < 18 = il
# vecchio criterio chars/4 >= req_max-2 -> 503 in produzione).
TEXT20 = "Ciao! Sono qui per aiutarti con qualsiasi domanda tu abbia su"


# ------------------------------------------------------ regola condivisa
def test_client_max_tokens_primo_valido():
    assert _client_max_tokens({"max_tokens": 20}) == 20
    assert _client_max_tokens({"max_completion_tokens": 30}) == 30
    assert _client_max_tokens({"max_tokens": 0,
                               "max_completion_tokens": 30}) == 30
    assert _client_max_tokens({"max_tokens": None}) is None
    assert _client_max_tokens({"max_tokens": "x"}) is None
    assert _client_max_tokens({"max_tokens": True}) is None
    assert _client_max_tokens({}) is None
    assert _client_max_tokens(None) is None


def test_is_client_length_cap_usage_e_stima():
    assert _is_client_length_cap(20, 20, 61) is True        # usage esatto
    assert _is_client_length_cap(20, 18, 0) is True         # tolleranza -2
    assert _is_client_length_cap(8000, 4096, 16384) is False  # cap interno
    # usage assente: stima chars/4 >= min(req_max-2, 0.8*req_max)
    assert _is_client_length_cap(20, None, 64) is True       # 16 >= 16
    assert _is_client_length_cap(20, None, 63) is False
    assert _is_client_length_cap(20, 0, 64) is True          # usage 0 = ignoto
    assert _is_client_length_cap(8000, None, 16384) is False
    assert _is_client_length_cap(None, 20, 64) is False      # nessun limite
    assert _is_client_length_cap(20, None, 0) is False       # nessun dato


def test_should_fail_usa_la_stima_senza_usage():
    assert _length_truncated_should_fail(True, 80, 20, None, True) is False
    assert _length_truncated_should_fail(True, 10, 20, None, True) is True
    assert _length_truncated_should_fail(True, 80, None, None, True) is True


# ---------------------------------------------- peek hold: attesa usage
def _peek(chunks, **kw):
    async def gen():
        for c in chunks:
            yield c
    return asyncio.run(sse_utils._peek_stream(gen(), 500, False, 40,
                                              hold_until_finish=True, **kw))


def test_peek_hold_attende_usage_dopo_length():
    v, buf, pend, meta = _peek([_c(TEXT20), LENGTH, _usage(20), DONE])
    assert v == "length_truncated" and pend is None
    assert sse_utils._buffered_completion_tokens(buf) == 20
    assert meta["finish_reason"] == "length"


def test_peek_hold_length_senza_usage_resta_length():
    v, buf, _p, meta = _peek([_c(TEXT20), LENGTH, DONE])
    assert v == "length_truncated"
    assert sse_utils._buffered_completion_tokens(buf) is None


def test_peek_hold_usage_mai_arrivato_non_appende():
    async def gen():
        yield _c(TEXT20)
        yield LENGTH
        await asyncio.sleep(30)
        yield _usage(20)

    async def go():
        old = sse_utils._LEN_USAGE_GRACE_S
        sse_utils._LEN_USAGE_GRACE_S = 0.05
        try:
            out = await sse_utils._peek_stream(gen(), 500, False, 40,
                                               hold_until_finish=True)
        finally:
            sse_utils._LEN_USAGE_GRACE_S = old
        if out[2] is not None:
            out[2].cancel()
        return out
    v, _b, pend, _m = asyncio.run(go())
    assert v == "length_truncated" and pend is not None


# ------------------------------- stream hold end-to-end (_stream_with_fallback)
CSV = """commento,modello,provider,endpoint,data,context,max_input,priority,scrocco-llm-test,caps,intelligence_score
t@x.com,m/small,groq,https://api.groq.com/openai/v1,free,32,32000,5,K-S,,5
t@x.com,m/big,groq,https://api.groq.com/openai/v1,free,1000,1000000,5,K-B,,9
"""
BASE = "scrocco-llm-test"


@pytest.fixture()
def ML(tmp_path):
    import app.main as _M
    csv = tmp_path / "k.csv"
    csv.write_text(CSV)
    orig_csv = gw_state.config.csv_path
    qj = gw_state.router.policy.qc_json
    snap = (qj.stream_hedge_delay_ms, qj.stream_first_content_ms,
            qj.stream_hold_until_finish)
    cooled = set(gw_state.router._cooldown)
    gw_state.config.csv_path = csv
    gw_state.config.reload()
    qj.stream_hedge_delay_ms = 0
    qj.stream_first_content_ms = 5000
    qj.stream_hold_until_finish = True
    yield _M
    qj.stream_hedge_delay_ms, qj.stream_first_content_ms, \
        qj.stream_hold_until_finish = snap
    gw_state.config.csv_path = orig_csv
    gw_state.config.reload()
    for k in list(gw_state.router._cooldown):
        if k not in cooled:
            gw_state.router._cooldown.pop(k, None)


def _fake_stream(monkeypatch, chunks):
    calls = []

    async def stream_response(dep, payload, **kwargs):
        calls.append(dep["unique"])

        async def gen():
            for c in chunks:
                yield c
        return gen()
    monkeypatch.setattr(gw_state.forwarder, "stream_response", stream_response)
    return calls


async def _drain(resp):
    out = b""
    if hasattr(resp, "body_iterator"):
        async for c in resp.body_iterator:
            out += c if isinstance(c, bytes) else c.encode()
    return out


def _go_stream(extra):
    small = gw_state.config.groups[f"{BASE}-32k"][0]

    async def go():
        payload = {"model": small["model"],
                   "messages": [{"role": "user", "content": "ciao"}], **extra}
        resp = await chat_stream._stream_with_fallback("test", small, payload,
                                                       scope="chain")
        return resp, await _drain(resp)
    return small, asyncio.run(go())


def _fin(out):
    fr = []
    for line in out.split(b"\n"):
        line = line.strip()
        if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
            try:
                o = json.loads(line[5:])
            except ValueError:
                continue
            for ch in o.get("choices") or []:
                if ch.get("finish_reason"):
                    fr.append(ch["finish_reason"])
    return fr


@pytest.mark.parametrize("key", ["max_tokens", "max_completion_tokens"])
def test_stream_hold_cap_client_usage_consegna(ML, monkeypatch, key):
    calls = _fake_stream(monkeypatch, [_c(TEXT20), LENGTH, _usage(20), DONE])
    small, (resp, out) = _go_stream({key: 20})
    assert not isinstance(resp, JSONResponse)
    assert TEXT20.encode() in out and _fin(out) == ["length"]
    assert calls == [small["unique"]]                     # nessuna rotazione
    assert small["unique"] not in gw_state.router._cooldown


def test_stream_hold_cap_client_senza_usage_stima(ML, monkeypatch):
    text = "x" * 72                                       # 18 token stimati
    calls = _fake_stream(monkeypatch, [_c(text), LENGTH, DONE])
    small, (resp, out) = _go_stream({"max_tokens": 20})
    assert not isinstance(resp, JSONResponse)
    assert text.encode() in out
    assert calls == [small["unique"]]
    assert small["unique"] not in gw_state.router._cooldown


def test_stream_hold_troncamento_non_voluto_ruota(ML, monkeypatch):
    # si ferma a 20 token ma il client ne aveva chiesti 500: come prima.
    calls = _fake_stream(monkeypatch, [_c(TEXT20), LENGTH, _usage(20), DONE])
    small, (resp, _out) = _go_stream({"max_tokens": 500})
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert len(calls) == 2 and calls[0] == small["unique"]


def test_stream_hold_senza_max_tokens_client_come_prima(ML, monkeypatch):
    calls = _fake_stream(monkeypatch, [_c(TEXT20), LENGTH, _usage(20), DONE])
    small, (resp, _out) = _go_stream({})
    assert isinstance(resp, JSONResponse) and resp.status_code == 503
    assert len(calls) == 2


# ---------------------------------------------------- non-stream hold
from test_hold_nostream_truncated import (PAYLOAD, _deps, _fwd, _mk_router,  # noqa: E402
                                          _no_rotate, _run)


@pytest.mark.parametrize("key", ["max_tokens", "max_completion_tokens"])
def test_nonstream_hold_cap_client_consegna(key):
    router = _mk_router(hold=True)
    trunc, _good = _deps(router)

    def handler(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": TEXT20},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20}})

    router.fallback_next = _no_rotate
    data, used = _run(router, _fwd(handler), trunc,
                      {**PAYLOAD, key: 20})[:2]
    assert used["api_key"] == "K1"
    assert data["choices"][0]["finish_reason"] == "length"
    assert not router.is_cooled_down(trunc["unique"])


def test_nonstream_hold_cap_client_senza_usage_stima():
    router = _mk_router(hold=True)
    trunc, _good = _deps(router)
    text = "y" * 80

    def handler(request):
        return httpx.Response(200, json={"choices": [{
            "message": {"content": text}, "finish_reason": "length"}]})

    router.fallback_next = _no_rotate
    data, used = _run(router, _fwd(handler), trunc,
                      {**PAYLOAD, "max_tokens": 20})[:2]
    assert used["api_key"] == "K1"
    assert data["choices"][0]["message"]["content"] == text
    assert not router.is_cooled_down(trunc["unique"])


def test_nonstream_hold_troncamento_non_voluto_ruota():
    router = _mk_router(hold=True)
    trunc, _good = _deps(router)

    def handler(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": TEXT20},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20}})

    router.fallback_next = lambda *a, **k: None
    with pytest.raises(UpstreamError) as ei:
        _run(router, _fwd(handler), trunc, {**PAYLOAD, "max_tokens": 500})
    assert ei.value.status == 503
    assert router.is_cooled_down(trunc["unique"])


# ------------------------------- end-to-end adapter conversations (Mistral)
CSV_CONV = """commento,modello,provider,endpoint,data,context,max_input,priority,scrocco-llm-test,caps,api_style,hold_until_finish
t@x.com,mistral-small-latest,mistral,https://api.mistral.ai/v1,free,32,32000,5,K-M,,conversations,true
t@x.com,m/big,groq,https://big.test/v1,free,1000,1000000,5,K-B,,,
"""
_EV_DELTA = {"type": "message.output.delta", "output_index": 0,
             "id": "msg_1", "content_index": 0,
             "model": "mistral-small-latest", "role": "assistant",
             "content": TEXT20}
_CONV_DONE = {"type": "conversation.response.done",
              "usage": {"prompt_tokens": 9, "completion_tokens": 20,
                        "total_tokens": 29}}
_CONV_RESP = {"object": "conversation.response", "conversation_id": "c",
              "outputs": [{"object": "entry", "type": "message.output",
                           "model": "mistral-small-latest",
                           "role": "assistant", "content": TEXT20}],
              "usage": {"prompt_tokens": 9, "completion_tokens": 20,
                        "total_tokens": 29}}


@pytest.fixture()
def MC(tmp_path, monkeypatch):
    import app.main as _M
    csv = tmp_path / "k.csv"
    csv.write_text(CSV_CONV)
    orig_csv = gw_state.config.csv_path
    qj = gw_state.router.policy.qc_json
    snap = (qj.stream_hedge_delay_ms, qj.stream_first_content_ms,
            qj.stream_hold_until_finish)
    cooled = set(gw_state.router._cooldown)
    gw_state.config.csv_path = csv
    gw_state.config.reload()
    qj.stream_hedge_delay_ms = 0
    qj.stream_first_content_ms = 5000
    qj.stream_hold_until_finish = False     # hold SOLO dalla riga CSV
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        body = json.loads(request.content)
        if request.url.host != "api.mistral.ai":
            return httpx.Response(500, json={"error": "non qui"})
        if body.get("stream"):
            blob = _sse_conv([_EV_DELTA, _CONV_DONE])

            async def _b():
                for c in _split(blob, 50):
                    yield c
            return httpx.Response(200, content=_b(), headers={
                "content-type": "text/event-stream"})
        return httpx.Response(200, json=_CONV_RESP)

    monkeypatch.setattr(gw_state, "forwarder", Forwarder(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))
    yield hosts
    qj.stream_hedge_delay_ms, qj.stream_first_content_ms, \
        qj.stream_hold_until_finish = snap
    gw_state.config.csv_path = orig_csv
    gw_state.config.reload()
    for k in list(gw_state.router._cooldown):
        if k not in cooled:
            gw_state.router._cooldown.pop(k, None)


def _mis():
    return next(d for g in gw_state.config.groups.values() for d in g
                if d.get("api_key") == "K-M")


def test_conversations_stream_hold_cap_client(MC):
    mis = _mis()
    assert mis["api_style"] == "conversations" and mis["hold_until_finish"]

    async def go():
        payload = {"model": "mistral-small-latest", "stream": True,
                   "max_tokens": 20,
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback("test", mis, payload,
                                                       scope="chain")
        return resp, await _drain(resp)
    resp, out = asyncio.run(go())
    assert not isinstance(resp, JSONResponse)
    assert TEXT20.encode() in out and _fin(out) == ["length"]
    assert MC == ["api.mistral.ai"]
    assert mis["unique"] not in gw_state.router._cooldown


def test_conversations_nonstream_hold_cap_client(MC):
    mis = _mis()
    data, used = asyncio.run(gw_state.forwarder.call_with_fallback(
        gw_state.router, "test", mis,
        {"model": "mistral-small-latest", "max_tokens": 20,
         "messages": [{"role": "user", "content": "ciao"}]},
        collect_qc_failures=True))[:2]
    assert used["unique"] == mis["unique"] and MC == ["api.mistral.ai"]
    assert data["choices"][0]["finish_reason"] == "length"
    assert data["choices"][0]["message"]["content"] == TEXT20
    assert not gw_state.router.is_cooled_down(mis["unique"])
