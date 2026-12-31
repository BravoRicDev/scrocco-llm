"""Cache di prompt del provider: `prompt_cache_key` generata dal gateway,
`cache_control` verso Anthropic, token cached letti da tutti i formati e
propagati al client, `inject_identity` disattivabile da policy.
"""
import asyncio
import json

import httpx
import pytest

from app import forwarder as F
from app import protocols as P
from app.chat_helpers import _cached_tokens_of, _usage_of
from app.forwarder import Forwarder, UpstreamError
from app.policy import Policy
from app.routing import estimate as E


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _dep(unique="g__m__0", **kw):
    d = {"unique": unique, "group": "g", "model": "m", "provider": "p",
         "api_base": "https://api.test/v1", "api_key": "sk-test"}
    d.update(kw)
    return d


@pytest.fixture(autouse=True)
def _pck_reset():
    F._PCK_DISABLED.clear()
    yield
    F._PCK_DISABLED.clear()


OK = {"id": "x", "object": "chat.completion", "choices": [{
    "index": 0, "message": {"role": "assistant", "content": "ok"},
    "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}}
BODY = {"model": "g", "messages": [{"role": "user", "content": "ciao"}]}


def _fwd(handler):
    return Forwarder(client=httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))


# ------------------------------------------------------------ B1 prompt_cache_key
def test_pck_stabile_per_sessione_e_senza_dati_in_chiaro():
    a = F.prompt_cache_key_of("fq_abc")
    assert a == F.prompt_cache_key_of("fq_abc")
    assert a != F.prompt_cache_key_of("fq_abd")
    assert a.startswith("scr_") and "fq_abc" not in a
    assert F.prompt_cache_key_of(None) is None
    assert F.prompt_cache_key_of("") is None


def test_pck_iniettata_solo_stile_chat_e_senza_chiave_client():
    b = dict(BODY)
    assert F.apply_prompt_cache_key(b, _dep(), "fq_1") is True
    assert b["prompt_cache_key"] == F.prompt_cache_key_of("fq_1")
    # quella del client resta
    b = dict(BODY, prompt_cache_key="mia")
    assert F.apply_prompt_cache_key(b, _dep(), "fq_1") is False
    assert b["prompt_cache_key"] == "mia"
    # nessuna sessione -> niente
    b = dict(BODY)
    assert F.apply_prompt_cache_key(b, _dep(), None) is False
    assert "prompt_cache_key" not in b
    # stili tradotti -> niente
    for style in ("messages", "responses", "google", "conversations"):
        b = dict(BODY)
        assert F.apply_prompt_cache_key(
            b, _dep(api_style=style), "fq_1") is False
        assert "prompt_cache_key" not in b


def test_pck_rifiuto_disattiva_solo_quel_deployment():
    d1, d2 = _dep("g__m__0"), _dep("g__m__1")
    assert F.prompt_cache_key_rejected(
        d1, 400, 'Unrecognized request argument supplied: prompt_cache_key')
    assert F.apply_prompt_cache_key(dict(BODY), d1, "fq_1") is False
    assert F.apply_prompt_cache_key(dict(BODY), d2, "fq_1") is True
    # errori estranei / non 4xx non disattivano
    assert not F.prompt_cache_key_rejected(d2, 400, "context too long")
    assert not F.prompt_cache_key_rejected(d2, 500, "prompt_cache_key boom")
    assert F.apply_prompt_cache_key(dict(BODY), d2, "fq_1") is True


def test_call_ritenta_senza_campo_e_ricorda_il_rifiuto():
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if "prompt_cache_key" in body:
            return httpx.Response(400, json={"error": {
                "message": "Unknown parameter: 'prompt_cache_key'."}})
        return httpx.Response(200, json=OK)

    fwd = _fwd(handler)
    dep = _dep()
    out = _run(fwd.call(dep, dict(BODY), session="fq_1"))
    assert out["choices"][0]["message"]["content"] == "ok"
    assert [("prompt_cache_key" in b) for b in seen] == [True, False]
    assert seen[0]["prompt_cache_key"] == F.prompt_cache_key_of("fq_1")
    # richiesta successiva sullo stesso deployment: parte gia' senza
    _run(fwd.call(dep, dict(BODY), session="fq_1"))
    assert len(seen) == 3 and "prompt_cache_key" not in seen[2]
    # un altro deployment continua a riceverla
    _run(fwd.call(_dep("g__m__9"), dict(BODY), session="fq_1"))
    assert "prompt_cache_key" in seen[3]


def test_call_chiave_del_client_passa_e_non_viene_gestita():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(400, json={"error": {
            "message": "Unknown parameter: 'prompt_cache_key'."}})

    fwd = _fwd(handler)
    with pytest.raises(UpstreamError):
        _run(fwd.call(_dep(), dict(BODY, prompt_cache_key="mia"),
                      session="fq_1"))
    assert len(seen) == 1 and seen[0]["prompt_cache_key"] == "mia"
    assert not F._PCK_DISABLED


def test_call_denylist_di_policy_spegne_la_chiave():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json=OK)

    F.set_strip_client_fields(["fallback_models", "store", "prompt_cache_key"])
    try:
        _run(_fwd(handler).call(_dep(), dict(BODY), session="fq_1"))
    finally:
        F.set_strip_client_fields(["fallback_models", "store"])
    assert "prompt_cache_key" not in seen[0]


def test_stream_ritenta_senza_campo():
    seen = []
    sse = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
           b"data: [DONE]\n\n")

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if "prompt_cache_key" in body:
            return httpx.Response(422, json={"detail": [{
                "type": "extra_forbidden",
                "loc": ["body", "prompt_cache_key"],
                "msg": "Extra inputs are not permitted"}]})
        return httpx.Response(200, content=sse, headers={
            "content-type": "text/event-stream"})

    async def go():
        gen = await _fwd(handler).stream_response(
            _dep(), dict(BODY, stream=True), session="fq_1")
        out = b""
        async for c in gen:
            out += c
        return out

    out = _run(go())
    assert b'"ok"' in out
    assert [("prompt_cache_key" in b) for b in seen] == [True, False]
    assert "g__m__0" in F._PCK_DISABLED


def test_stream_errore_estraneo_resta_invariato():
    def handler(req):
        return httpx.Response(400, json={"error": {"message": "bad schema"}})

    async def go():
        await _fwd(handler).stream_response(
            _dep(), dict(BODY, stream=True), session="fq_1")

    with pytest.raises(UpstreamError) as ei:
        _run(go())
    assert ei.value.status == -400 and "bad schema" in ei.value.detail
    assert not F._PCK_DISABLED


# ------------------------------------------------------------ B2 cache_control
ANT = {"model": "claude-test", "api_base": "https://api.anthropic.com/v1",
       "api_key": "sk-test", "api_style": "messages"}
OTHER = {"model": "zen-model", "api_base": "https://api.test/v1",
         "api_key": "sk-test", "api_style": "messages"}
TOOLS = [{"type": "function", "function": {"name": n, "parameters": {
    "type": "object"}}} for n in ("a", "b")]


def _n_cc(out):
    return json.dumps(out).count('"cache_control"')


def test_cc_automatico_su_system_solo_anthropic():
    body = {"messages": [{"role": "system", "content": "sys"},
                         {"role": "user", "content": "ciao"}],
            "tools": TOOLS}
    out = P.chat_to_messages(body, ANT)
    assert out["system"] == [{"type": "text", "text": "sys",
                              "cache_control": {"type": "ephemeral"}}]
    assert _n_cc(out) == 1
    # provider non-Anthropic: nessun marcatore, system resta stringa
    out2 = P.chat_to_messages(body, OTHER)
    assert out2["system"] == "sys" and _n_cc(out2) == 0


def test_cc_automatico_su_ultimo_tool_senza_system():
    out = P.chat_to_messages({"messages": [
        {"role": "user", "content": "ciao"}], "tools": TOOLS}, ANT)
    assert "system" not in out
    assert "cache_control" not in out["tools"][0]
    assert out["tools"][1]["cache_control"] == {"type": "ephemeral"}
    # ne' system ne' tools: nessun marcatore
    out2 = P.chat_to_messages({"messages": [
        {"role": "user", "content": "ciao"}]}, ANT)
    assert _n_cc(out2) == 0


def test_cc_del_client_inoltrato_senza_automatico():
    cc = {"type": "ephemeral", "ttl": "1h"}
    body = {"messages": [
        {"role": "system", "content": [
            {"type": "text", "text": "A", "cache_control": cc},
            {"type": "text", "text": "B"}]},
        {"role": "user", "content": [
            {"type": "text", "text": "u1", "cache_control": cc}]},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2", "cache_control": cc}],
        "tools": [dict(TOOLS[0], cache_control=cc), TOOLS[1]]}
    for dep in (ANT, OTHER):
        out = P.chat_to_messages(body, dep)
        assert out["system"] == [
            {"type": "text", "text": "A", "cache_control": cc},
            {"type": "text", "text": "B"}]
        assert out["tools"][0]["cache_control"] == cc
        assert "cache_control" not in out["tools"][1]
        assert out["messages"][0]["content"][0]["cache_control"] == cc
        assert out["messages"][2]["content"] == [
            {"type": "text", "text": "u2", "cache_control": cc}]
        assert _n_cc(out) == 4


def test_cc_del_client_massimo_quattro_restano_gli_ultimi():
    cc = {"type": "ephemeral"}
    msgs = [{"role": "system", "content": "sys", "cache_control": cc}]
    for i in range(3):
        msgs.append({"role": "user", "content": [
            {"type": "text", "text": f"u{i}", "cache_control": cc}]})
        msgs.append({"role": "assistant", "content": f"a{i}",
                     "cache_control": cc})
    out = P.chat_to_messages({"messages": msgs}, ANT)
    assert _n_cc(out) == 4
    assert out["system"] == [{"type": "text", "text": "sys"}]
    assert "cache_control" in out["messages"][-1]["content"][-1]


def test_cc_mai_su_testo_vuoto_e_system_concatenato_identico():
    cc = {"type": "ephemeral"}
    out = P.chat_to_messages({"messages": [
        {"role": "system", "content": "uno"},
        {"role": "system", "content": "due", "cache_control": cc},
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": None, "cache_control": cc},
        {"role": "user", "content": "y"}]}, ANT)
    assert out["system"] == [{"type": "text", "text": "uno\n\ndue",
                              "cache_control": cc}]
    assert out["messages"][1]["content"] == [{"type": "text", "text": ""}]


# ------------------------------------------------------------ B3 usage cached
@pytest.mark.parametrize("u,exp", [
    ({"prompt_tokens_details": {"cached_tokens": 7}}, 7),
    ({"input_tokens_details": {"cached_tokens": 8}}, 8),
    ({"prompt_cache_hit_tokens": 9}, 9),
    ({"cache_read_input_tokens": 10}, 10),
    ({"cached_tokens": 11}, 11),
    ({"prompt_tokens": 5}, None),
])
def test_cached_tokens_tutti_i_formati(u, exp):
    assert _cached_tokens_of(u) == exp
    assert P.cached_tokens_of(u) == exp


def test_usage_of_ledger_cached_e_creation():
    u = _usage_of({"usage": {"prompt_tokens": 100, "completion_tokens": 2,
                             "total_tokens": 102,
                             "cache_read_input_tokens": 60,
                             "cache_creation_input_tokens": 30}})
    assert u["cached_tokens"] == 60 and u["cache_creation_tokens"] == 30
    u = _usage_of({"usage": {"input_tokens": 100, "output_tokens": 2,
                             "input_tokens_details": {"cached_tokens": 40}}})
    assert u["prompt_tokens"] == 100 and u["cached_tokens"] == 40


def test_usage_add_cached_formato_openai():
    u = {"prompt_tokens": 10, "prompt_cache_hit_tokens": 6}
    assert P.usage_add_cached(u) is True
    assert u["prompt_tokens_details"] == {"cached_tokens": 6}
    assert u["prompt_cache_hit_tokens"] == 6          # originale intatto
    # gia' in formato OpenAI / nessun dato: invariato
    u = {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 3}}
    assert P.usage_add_cached(u) is False
    u = {"prompt_tokens": 10}
    assert P.usage_add_cached(u) is False and u == {"prompt_tokens": 10}
    # dettagli esistenti senza cached: si aggiunge, il resto resta
    u = {"prompt_tokens_details": {"audio_tokens": 0}, "cached_tokens": 4}
    assert P.usage_add_cached(u) is True
    assert u["prompt_tokens_details"] == {"audio_tokens": 0,
                                          "cached_tokens": 4}


def test_messages_to_chat_usage_cache():
    out = P.messages_to_chat({"content": [{"type": "text", "text": "ok"}],
                              "usage": {"input_tokens": 5, "output_tokens": 2,
                                        "cache_read_input_tokens": 90,
                                        "cache_creation_input_tokens": 10}},
                             ANT)
    u = out["usage"]
    assert u["prompt_tokens"] == 105 and u["total_tokens"] == 107
    assert u["prompt_tokens_details"] == {"cached_tokens": 90}
    assert u["cache_creation_input_tokens"] == 10
    # senza campi di cache: forma storica
    out = P.messages_to_chat({"content": [], "usage": {
        "input_tokens": 5, "output_tokens": 2}}, ANT)
    assert out["usage"] == {"prompt_tokens": 5, "completion_tokens": 2,
                            "total_tokens": 7}


def test_responses_to_chat_usage_cache():
    out = P.responses_to_chat({"output": [], "usage": {
        "input_tokens": 50, "output_tokens": 2,
        "input_tokens_details": {"cached_tokens": 30}}}, _dep())
    assert out["usage"]["prompt_tokens"] == 50
    assert out["usage"]["prompt_tokens_details"] == {"cached_tokens": 30}
    assert P._resp_usage({"input_tokens": 5, "output_tokens": 2}) == {
        "prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    assert P._resp_usage({"input_tokens": 5, "output_tokens": 2,
                          "input_tokens_details": {"cached_tokens": 4}})[
        "prompt_tokens_details"] == {"cached_tokens": 4}


async def _aiter(chunks):
    for c in chunks:
        yield c


def _sse_objs(blob):
    out = []
    for ln in blob.split(b"\n"):
        if ln.startswith(b"data:") and b"[DONE]" not in ln:
            out.append(json.loads(ln[5:].strip()))
    return out


def test_stream_messages_usage_cache():
    evs = [
        {"type": "message_start", "message": {"id": "m", "usage": {
            "input_tokens": 5, "cache_read_input_tokens": 90,
            "cache_creation_input_tokens": 10}}},
        {"type": "content_block_delta", "delta": {
            "type": "text_delta", "text": "ok"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
         "usage": {"output_tokens": 3}},
    ]
    src = _aiter([b"data: " + json.dumps(e).encode() + b"\n\n" for e in evs])

    async def go():
        out = b""
        async for c in P.stream_translator("messages", src, ANT):
            out += c
        return out

    u = [o for o in _sse_objs(_run(go())) if o.get("usage")][-1]["usage"]
    assert u["prompt_tokens"] == 105 and u["completion_tokens"] == 3
    assert u["total_tokens"] == 108
    assert u["prompt_tokens_details"] == {"cached_tokens": 90}


def test_usage_cached_sse_formato_openai_verso_il_client():
    plain = b'data: {"choices":[{"index":0,"delta":{"content":"x"}}]}\n\n'
    assert F.usage_cached_sse(plain) is plain
    openai = (b'data: {"choices":[],"usage":{"prompt_tokens":9,'
              b'"prompt_tokens_details":{"cached_tokens":4}}}\n\n')
    assert F.usage_cached_sse(openai) is openai
    ds = (b'data: {"choices":[],"usage":{"prompt_tokens":9,'
          b'"prompt_cache_hit_tokens":6}}\n\ndata: [DONE]\n\n')
    out = F.usage_cached_sse(ds)
    assert out.endswith(b"\n\ndata: [DONE]\n\n")
    u = _sse_objs(out)[0]["usage"]
    assert u["prompt_tokens_details"] == {"cached_tokens": 6}
    assert u["prompt_cache_hit_tokens"] == 6
    # riga spezzata a meta': chunk byte-identico
    broken = b'data: {"choices":[],"usage":{"prompt_cache_hit_tokens":6'
    assert F.usage_cached_sse(broken) is broken


def test_call_non_stream_propaga_cached_in_formato_openai():
    def handler(req):
        return httpx.Response(200, json=dict(OK, usage={
            "prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11,
            "prompt_cache_hit_tokens": 8}))

    out = _run(_fwd(handler).call(_dep(), dict(BODY)))
    assert out["usage"]["prompt_tokens_details"] == {"cached_tokens": 8}
    assert _usage_of(out)["cached_tokens"] == 8


def test_stream_propaga_cached_in_formato_openai():
    sse = (b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\n'
           b'data: {"choices":[],"usage":{"prompt_tokens":10,'
           b'"completion_tokens":1,"total_tokens":11,'
           b'"prompt_cache_hit_tokens":8}}\n\ndata: [DONE]\n\n')

    def handler(req):
        return httpx.Response(200, content=sse, headers={
            "content-type": "text/event-stream"})

    async def go():
        gen = await _fwd(handler).stream_response(
            _dep(), dict(BODY, stream=True))
        out = b""
        async for c in gen:
            out += c
        return out

    u = [o for o in _sse_objs(_run(go())) if o.get("usage")][-1]["usage"]
    assert u["prompt_tokens_details"] == {"cached_tokens": 8}


# ------------------------------------------------------------ B4 inject_identity
def test_policy_inject_identity_default_e_parsing():
    assert Policy.from_dict({}).inject_identity is True
    assert Policy.from_dict({"inject_identity": False}).inject_identity is False


def _cfg_identity(value):
    E.configure_estimate(adaptive=E._ESTIMATE_ADAPTIVE,
                         shadow=E._ESTIMATE_SHADOW, identity=value)


def test_inject_identity_default_antepone_al_system():
    data = {"messages": [{"role": "system", "content": "mio"},
                         {"role": "user", "content": "ciao"}]}
    E.inject_identity(data, _dep())
    head = data["messages"][0]["content"]
    assert head.startswith("You are m.") and head.endswith("\n\nmio")
    assert data["model"] == "g__m__0"
    # fallback su un altro modello: l'identita' si sostituisce, non si accumula
    E.inject_identity(data, {**_dep(), "model": "claude-x.1"})
    E.inject_identity(data, _dep())
    assert data["messages"][0]["content"] == head
    parts = [{"type": "text", "text": "mio", "cache_control": {"type": "ephemeral"}}]
    lista = {"messages": [{"role": "system", "content": parts}]}
    E.inject_identity(lista, _dep())
    E.inject_identity(lista, _dep())
    assert lista["messages"][0]["content"][1:] == parts
    assert len(parts) == 1


def test_inject_identity_disattivata_lascia_i_messaggi():
    msgs = [{"role": "system", "content": "mio"},
            {"role": "user", "content": "ciao"}]
    data = {"messages": list(msgs)}
    _cfg_identity(False)
    try:
        E.inject_identity(data, _dep())
        assert data["messages"] == msgs
        assert data["model"] == "g__m__0"
        d2 = {"messages": [{"role": "user", "content": "ciao"}]}
        E.inject_identity(d2, _dep())
        assert len(d2["messages"]) == 1
    finally:
        _cfg_identity(True)
    # identity=None (default del chiamante) non cambia lo stato
    E.configure_estimate(adaptive=E._ESTIMATE_ADAPTIVE,
                         shadow=E._ESTIMATE_SHADOW)
    E.inject_identity(data, _dep())
    assert data["messages"][0]["content"].startswith("You are m.")


# ------------------------------------------------------------ B3 relay stream
def _relay():
    from types import SimpleNamespace
    from app.chat_relay import _ClientRelay
    r = object.__new__(_ClientRelay)
    r.fb = SimpleNamespace(sniffer=None, dep=_dep(), ctx=None, ses=None,
                           est_chars=0, payload=dict(BODY))
    r.chunks = 0
    r.seen_done = r.seen_error = r.sent_first = False
    r.usage_final = None
    r.answer_total = 0
    r.finish_len = r.saw_finish_reason = r.had_tool_calls = False
    r.last_finish_reason = None
    return r


def test_relay_piu_chunk_usage_vince_il_piu_completo():
    r = _relay()
    r._ingest(b'data: {"choices":[{"index":0,"delta":{"content":"a"}}]}\n\n')
    # primo chunk usage: parziale, senza dettagli di cache
    r._ingest(b'data: {"choices":[],"usage":{"prompt_tokens":100,'
              b'"completion_tokens":1,"total_tokens":101}}\n\n')
    assert r.usage_final == {"prompt_tokens": 100, "completion_tokens": 1,
                             "total_tokens": 101}
    # chunk finale coi cached (formato Anthropic)
    r._ingest(b'data: {"choices":[],"usage":{"prompt_tokens":100,'
              b'"completion_tokens":7,"total_tokens":107,'
              b'"cache_read_input_tokens":80,'
              b'"cache_creation_input_tokens":5}}\n\n')
    assert r.usage_final["completion_tokens"] == 7
    assert r.usage_final["cached_tokens"] == 80
    assert r.usage_final["cache_creation_tokens"] == 5
    # un chunk successivo senza dettagli non cancella i cached gia' letti
    r._ingest(b'data: {"choices":[],"usage":{"prompt_tokens":100,'
              b'"completion_tokens":9,"total_tokens":109}}\n\n')
    assert r.usage_final["completion_tokens"] == 9
    assert r.usage_final["cached_tokens"] == 80
    # `usage: null` non tocca nulla
    r._ingest(b'data: {"choices":[],"usage":null}\n\n')
    assert r.usage_final["cached_tokens"] == 80
