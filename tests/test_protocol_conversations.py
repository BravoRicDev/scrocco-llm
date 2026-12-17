"""api_style `conversations` (Mistral Conversations API, POST /conversations).

Traduzione Chat Completions <-> Conversations (richiesta, risposta JSON,
stream SSE con righe `event:`), validazione CSV/admin, e percorso completo nel
forwarder con upstream finto (httpx.MockTransport): nessuna rete.
"""
import asyncio
import json
import os
import tempfile

import httpx
import pytest

from app import protocols as P
from app import csv_store
from app.config import GatewayConfig
from app.forwarder import Forwarder
from app.policy import Policy
from app.router import Router


DEP = {"model": "mistral-medium-latest", "api_base": "https://mistral.test/v1",
       "api_key": "sk-test", "api_style": "conversations"}

CONV_RESP = {
    "object": "conversation.response", "conversation_id": "conv_1",
    "outputs": [{"object": "entry", "type": "message.output",
                 "model": "mistral-medium-latest", "role": "assistant",
                 "content": "Ciao!"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 3,
              "total_tokens": 13},
    "guardrails": None}


def _sse_conv(events):
    """SSE Mistral: riga `event:` + riga `data:` per ogni evento."""
    return b"".join(b"event: " + e["type"].encode() + b"\ndata: "
                    + json.dumps(e).encode() + b"\n\n" for e in events)


STREAM_EVENTS = [
    {"type": "conversation.response.started", "conversation_id": "conv_1"},
    {"type": "message.output.delta", "output_index": 0, "id": "m1",
     "content_index": 0, "model": "mistral-medium-latest",
     "role": "assistant", "content": "Ciao"},
    {"type": "message.output.delta", "output_index": 0, "id": "m1",
     "content_index": 0, "model": "mistral-medium-latest",
     "role": "assistant", "content": {"type": "text", "text": " mondo"}},
    {"type": "conversation.response.done",
     "usage": {"prompt_tokens": 7, "completion_tokens": 2,
               "total_tokens": 9}},
]


async def _aiter(chunks):
    for c in chunks:
        yield c


async def _collect(agen):
    out = b""
    async for b in agen:
        out += b
    return out


def _events(blob: bytes):
    out = []
    for line in blob.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        out.append(json.loads(payload))
    return out


def _split(blob: bytes, step: int):
    return [blob[i:i + step] for i in range(0, len(blob), step)]


# ------------------------------------------------------------------ style/url
def test_style_url_auth():
    assert P.normalize_style("conversations") == P.CONVERSATIONS
    assert P.normalize_style(" Conversations ") == P.CONVERSATIONS
    assert "conversations" in P.VALID_STYLES
    assert P.style_of(DEP) == P.CONVERSATIONS
    # default invariato per dep senza api_style
    assert P.style_of({"model": "x"}) == P.CHAT
    assert P.normalize_style("bogus") == P.CHAT
    assert P.build_url(DEP, stream=False) == \
        "https://mistral.test/v1/conversations"
    assert P.build_url(DEP, stream=True) == \
        "https://mistral.test/v1/conversations"
    h = P.apply_auth(DEP, {"Authorization": "Bearer sk-test"})
    assert h == {"Authorization": "Bearer sk-test"}


# -------------------------------------------------------------------- request
def test_request_system_developer_to_instructions():
    body = {"model": "scrocco-llm-agenti", "messages": [
        {"role": "system", "content": "Sei conciso."},
        {"role": "developer", "content": [{"type": "text", "text": "Rispondi"},
                                          {"type": "text", "text": " in IT."}]},
        {"role": "user", "content": "ciao"}]}
    out = P.translate_request("conversations", body, DEP)
    assert out["model"] == "mistral-medium-latest"
    assert out["instructions"] == "Sei conciso.\n\nRispondi in IT."
    assert out["inputs"] == [{"role": "user", "content": "ciao"}]
    assert all(i["role"] in ("user", "assistant") for i in out["inputs"])
    assert out["stream"] is False


def test_request_whitelist_drops_unsupported_fields():
    body = {"model": "x", "stream": True, "temperature": 0.2,
            "max_tokens": 50, "max_completion_tokens": 50, "top_p": 0.9,
            "stop": ["\n"], "stream_options": {"include_usage": True},
            "tools": [{"type": "function", "function": {"name": "f"}}],
            "tool_choice": "auto", "response_format": {"type": "json_object"},
            "reasoning_effort": "high", "user": "u", "seed": 1,
            "messages": [{"role": "user", "content": "q"}]}
    out = P.chat_to_conversations(body, DEP)
    assert set(out) == {"model", "inputs", "stream", "store"}
    assert out["stream"] is True


def test_request_store_false():
    """Privacy: Mistral salva di default ogni conversazione -> store False."""
    body = P.chat_to_conversations(
        {"messages": [{"role": "user", "content": "q"}]}, DEP)
    assert body["store"] is False


def test_request_multiturn_blocks_and_consecutive_roles():
    body = {"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "guarda "},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
            {"type": "text", "text": "qui"}]},
        {"role": "user", "content": "e poi"},
        {"role": "assistant", "content": "ok"},
        {"role": "assistant", "content": [{"type": "text", "text": "altro"}]},
        {"role": "user", "content": ""},
        {"role": "user", "content": "fine"}]}
    out = P.chat_to_conversations(body, DEP)
    assert "instructions" not in out
    assert out["inputs"] == [
        {"role": "user", "content": "guarda qui\n\ne poi"},
        {"role": "assistant", "content": "ok\n\naltro"},
        {"role": "user", "content": "fine"}]


def test_request_tool_history_as_text_no_crash():
    body = {"messages": [
        {"role": "user", "content": "meteo?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "meteo", "arguments": '{"city":"Roma"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "sole"},
        {"role": "user", "content": "grazie"}]}
    out = P.chat_to_conversations(body, DEP)
    roles = [i["role"] for i in out["inputs"]]
    assert roles == ["user", "assistant", "user"]
    assert 'meteo({"city":"Roma"})' in out["inputs"][1]["content"]
    assert "sole" in out["inputs"][2]["content"]
    assert out["inputs"][2]["content"].endswith("grazie")


# ------------------------------------------------------------------- response
def test_response_to_chat():
    out = P.translate_response("conversations", CONV_RESP, DEP)
    assert out["object"] == "chat.completion"
    assert out["id"].startswith("chatcmpl")
    assert out["model"] == "mistral-medium-latest"
    assert isinstance(out["created"], int)
    ch = out["choices"][0]
    assert ch["message"] == {"role": "assistant", "content": "Ciao!"}
    assert ch["finish_reason"] == "stop"
    assert out["usage"] == {"prompt_tokens": 10, "completion_tokens": 3,
                            "total_tokens": 13}


def test_response_content_chunks_and_empty_outputs():
    obj = {"outputs": [
        {"type": "tool.execution", "name": "x"},
        {"type": "message.output", "role": "assistant", "content": [
            {"type": "thinking", "thinking": [{"type": "text", "text": "hm"}]},
            {"type": "text", "text": "A"}, {"type": "text", "text": "B"}]}]}
    out = P.conversations_to_chat(obj, DEP)
    msg = out["choices"][0]["message"]
    assert msg["content"] == "AB"
    assert msg["reasoning_content"] == "hm"
    assert out["usage"] is None
    for empty in ({}, {"outputs": []}, {"outputs": [{"type": "x"}]},
                  {"outputs": None, "usage": {}}):
        o = P.conversations_to_chat(empty, DEP)
        assert o["choices"][0]["message"]["content"] is None
        assert o["choices"][0]["finish_reason"] == "stop"


# --------------------------------------------------------------------- stream
@pytest.mark.parametrize("step", [1, 3, 7, 50, 10_000])
def test_stream_arbitrary_chunk_split(step):
    blob = _sse_conv(STREAM_EVENTS)
    out = asyncio.run(_collect(P.stream_translator(
        "conversations", _aiter(_split(blob, step)), DEP)))
    assert out.endswith(b"data: [DONE]\n\n")
    assert b"conversation.response" not in out     # formato Mistral nascosto
    evs = _events(out)
    assert all(e["object"] == "chat.completion.chunk" for e in evs)
    assert evs[0]["choices"][0]["delta"] == {"role": "assistant"}
    text = "".join(e["choices"][0]["delta"].get("content") or ""
                   for e in evs if e["choices"])
    assert text == "Ciao mondo"
    fin = [e for e in evs if e["choices"]
           and e["choices"][0]["finish_reason"]]
    assert len(fin) == 1 and fin[0]["choices"][0]["finish_reason"] == "stop"
    assert evs[-1]["usage"] == {"prompt_tokens": 7, "completion_tokens": 2,
                                "total_tokens": 9}
    assert evs.index(fin[0]) == len(evs) - 2


def test_stream_event_line_only_and_crlf():
    """Senza `type` nel JSON vale la riga `event:`; CRLF tollerato."""
    blob = (b"event: message.output.delta\r\ndata: {\"content\": \"x\"}\r\n\r\n"
            b"event: conversation.response.done\r\n"
            b"data: {\"usage\": {\"prompt_tokens\": 1, "
            b"\"completion_tokens\": 1}}\r\n\r\n")
    evs = _events(asyncio.run(_collect(P.stream_translator(
        "conversations", _aiter(_split(blob, 4)), DEP))))
    assert [e["choices"][0]["delta"].get("content") for e in evs
            if e["choices"]][:2] == [None, "x"]
    assert evs[-1]["usage"]["total_tokens"] == 2


def test_stream_empty_and_error_event():
    evs = _events(asyncio.run(_collect(P.stream_translator(
        "conversations", _aiter([b""]), DEP))))
    assert evs[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert evs[-1]["choices"][0]["finish_reason"] == "stop"
    blob = _sse_conv([{"type": "conversation.response.error",
                       "message": "boom", "code": 3000}])
    out = asyncio.run(_collect(P.stream_translator(
        "conversations", _aiter([blob]), DEP)))
    evs = _events(out)
    assert evs == [{"error": {"message": "boom", "type": "upstream_error",
                              "code": 3000}}]
    assert out.endswith(b"data: [DONE]\n\n")


# --------------------------------------------------------------- csv / config
def test_csv_store_accepts_conversations_rejects_unknown():
    row = {}
    csv_store.apply_payload(row, {"api_style": "Conversations"},
                            "scrocco-llm-")
    assert row.get("api_style") == "conversations"
    with pytest.raises(csv_store.CsvStoreError):
        csv_store.apply_payload({}, {"api_style": "mistral"}, "scrocco-llm-")


_CSV = ("commento,modello,provider,endpoint,data,context,max_input,"
        "priority,scrocco-llm-test,caps,api_style\n"
        "a,mistral-medium-latest,mistral,https://api.mistral.ai/v1,paid,128,"
        "8000,5,K1,,conversations\n"
        "a,good,groq,https://ok.test/v1,paid,128,8000,5,K2,,\n")


def _mk_router():
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w") as f:
        f.write(_CSV)
    pol = Policy.from_dict({"capability_routing": {"model_capabilities": {}}})
    cfg = GatewayConfig(path, proxy_prefix="scrocco-llm-", seed=1)
    router = Router(cfg, pol)
    os.unlink(path)
    grp = next(g for g, deps in cfg.groups.items()
               if any(d["api_key"] == "K1" for d in deps))
    mis = next(d for d in cfg.groups[grp] if d["api_key"] == "K1")
    good = next(d for d in cfg.groups[grp] if d["api_key"] == "K2")
    return router, mis, good


def test_config_chain_csv_to_dep():
    _, mis, good = _mk_router()
    assert mis["api_style"] == "conversations"
    assert good["api_style"] == "chat"


# ------------------------------------------------------- forwarder end-to-end
_PAYLOAD = {"model": "scrocco-llm-test", "temperature": 0.3, "max_tokens": 64,
            "messages": [{"role": "system", "content": "Breve."},
                         {"role": "developer", "content": "In italiano."},
                         {"role": "user", "content": "ciao"}]}


def test_forwarder_nonstream_e2e():
    router, mis, good = _mk_router()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization"),
                     json.loads(request.content)))
        return httpx.Response(200, json=CONV_RESP)

    async def _run():
        fwd = Forwarder(client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        return await fwd.call_with_fallback(router, "test", mis,
                                            dict(_PAYLOAD))

    data, used = asyncio.run(_run())
    assert used["unique"] == mis["unique"]
    assert data["choices"][0]["message"]["content"] == "Ciao!"
    assert data["usage"]["total_tokens"] == 13
    assert len(seen) == 1
    url, auth, body = seen[0]
    assert url == "https://api.mistral.ai/v1/conversations"
    assert auth == "Bearer K1"
    # call_with_fallback sostituisce il PRIMO system con quello d'identita'
    # (comportamento comune a tutti gli stili): il developer resta in coda.
    assert set(body) == {"model", "inputs", "instructions", "stream",
                         "store"}
    assert body["model"] == "mistral-medium-latest"
    assert body["inputs"] == [{"role": "user", "content": "ciao"}]
    assert body["instructions"].startswith("You are mistral-medium-latest.")
    assert body["instructions"].endswith("\n\nIn italiano.")
    assert body["stream"] is False
    assert body["store"] is False


@pytest.mark.parametrize("status", [429, 402])
def test_forwarder_upstream_error_rotates_like_other_styles(status):
    router, mis, good = _mk_router()
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "api.mistral.ai":
            return httpx.Response(status, json={
                "object": "error", "message": "limit", "type": "x",
                "code": "2314"})
        return httpx.Response(200, json={"choices": [
            {"message": {"content": "ok"}}]})

    async def _run():
        fwd = Forwarder(client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        router.fallback_next = lambda *a, **k: good
        return await fwd.call_with_fallback(router, "test", mis,
                                            dict(_PAYLOAD))

    data, used = asyncio.run(_run())
    assert data["choices"][0]["message"]["content"] == "ok"
    assert used["unique"] == good["unique"]
    assert hosts == ["api.mistral.ai", "ok.test"]
    if status == 429:
        assert router.is_cooled_down(mis["unique"])


def test_forwarder_stream_e2e():
    _, mis, _ = _mk_router()
    blob = _sse_conv(STREAM_EVENTS)
    seen = []

    async def _body():
        for c in _split(blob, 5):
            yield c

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=_body(),
                              headers={"content-type": "text/event-stream"})

    async def _run():
        fwd = Forwarder(client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        gen = await fwd.stream_response(mis, {**_PAYLOAD, "stream": True,
                                              "stream_options": {
                                                  "include_usage": True}})
        return await _collect(gen)

    out = asyncio.run(_run())
    assert seen[0] == {"model": "mistral-medium-latest",
                       "inputs": [{"role": "user", "content": "ciao"}],
                       "instructions": "Breve.\n\nIn italiano.",
                       "stream": True, "store": False}
    evs = _events(out)
    text = "".join(e["choices"][0]["delta"].get("content") or ""
                   for e in evs if e.get("choices"))
    assert text == "Ciao mondo"
    assert any(e.get("choices") and e["choices"][0].get("finish_reason")
               == "stop" for e in evs)
    assert evs[-1].get("usage", {}).get("total_tokens") == 9
    assert out.rstrip().endswith(b"data: [DONE]")


def test_stream_error_event_rotates_in_chat_stream(monkeypatch):
    """`conversation.response.error` tradotto in chunk `{"error":...}`: il peek
    di chat_stream lo vede come errore e ruota sull'alternativa."""
    from app import chat_stream
    import app.state as gw_state
    from fastapi.responses import StreamingResponse
    from conftest import register_fake_deployment, stub_fallback_chain

    first = register_fake_deployment("scrocco-llm-test-conv", 0)
    first["api_style"] = "conversations"
    alt = register_fake_deployment("scrocco-llm-test-conv", 1)
    stub_fallback_chain(monkeypatch, gw_state.router, [alt])
    cooldown_before = set(gw_state.router._cooldown)
    seen = []

    async def _resp(d, payload, **kwargs):
        seen.append(d["unique"])
        if d["unique"] == first["unique"]:
            blob = _sse_conv([{"type": "conversation.response.error",
                               "message": "boom", "code": 3000}])
            return P.stream_translator("conversations", _aiter([blob]), d)

        async def _g():
            yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            yield (b'data: {"choices":[{"delta":{},'
                   b'"finish_reason":"stop"}]}\n\n')
            yield b"data: [DONE]\n\n"
        return _g()

    monkeypatch.setattr(gw_state.forwarder, "stream_response", _resp)

    async def _run():
        payload = {"model": first["model"],
                   "messages": [{"role": "user", "content": "ciao"}]}
        resp = await chat_stream._stream_with_fallback(
            "test", first, payload, scope="chain")
        out = b""
        if isinstance(resp, StreamingResponse):
            async for c in resp.body_iterator:
                out += c if isinstance(c, bytes) else c.encode()
        return resp, out

    try:
        resp, out = asyncio.run(_run())
        assert isinstance(resp, StreamingResponse)
        assert seen == [first["unique"], alt["unique"]]
        assert b"ok" in out and b"boom" not in out
    finally:
        for k in list(gw_state.router._cooldown):
            if k not in cooldown_before:
                gw_state.router._cooldown.pop(k, None)


# ------------------------------------------- tools -> conversations escluso
_TOOLS = [{"type": "function", "function": {"name": "f", "parameters": {}}}]


def _with_tools(flag):
    """Contesto per-richiesta come in chat_completions: tools nel payload."""
    return P.set_request_tools(flag)


def test_tools_request_skips_conversations_in_selection():
    router, mis, good = _mk_router()
    grp = mis["group"]
    chain = [mis["unique"], good["unique"]]
    tok = _with_tools(True)
    try:
        assert P.conversations_tools_blocked(mis)
        assert not P.conversations_tools_blocked(good)
        assert router._walk_chain(chain, None)["unique"] == good["unique"]
        for _ in range(20):
            assert router.pick_deployment(grp)["unique"] == good["unique"]
        # escluso A MONTE: nessun cooldown/penalita' sul deployment
        assert not router.is_cooled_down(mis["unique"])
        assert router.stats_for(mis["unique"]).fail_count_24h == 0
        # catena di soli conversations -> nessun candidato (catena esaurita)
        assert router._walk_chain([mis["unique"]], None) is None
    finally:
        P._req_tools.reset(tok)
    # senza tools: comportamento invariato (conversations eleggibile)
    assert not P.conversations_tools_blocked(mis)
    assert router._walk_chain(chain, None)["unique"] == mis["unique"]


@pytest.mark.parametrize("tools", [True, False])
def test_forwarder_fallback_with_tools_never_calls_conversations(tools):
    """Catena [chat, conversations]: il primo fallisce; il fallback passa dai
    filtri reali del router (`_walk_chain`). Con tools il conversations NON
    viene chiamato (catena esaurita, errore come gli altri casi), senza tools
    riceve il fallback come prima."""
    router, mis, good = _mk_router()
    hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "api.mistral.ai":
            return httpx.Response(200, json=CONV_RESP)
        return httpx.Response(500, json={"error": {"message": "boom"}})

    async def _run():
        fwd = Forwarder(client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        router.fallback_next = lambda *a, **k: router._walk_chain(
            [mis["unique"]], None, tried=k.get("tried"))
        payload = dict(_PAYLOAD)
        if tools:
            payload["tools"] = _TOOLS
        return await fwd.call_with_fallback(router, "test", good, payload)

    tok = _with_tools(tools)
    try:
        if tools:
            from app.forwarder import UpstreamError
            with pytest.raises(UpstreamError):
                asyncio.run(_run())
            assert "api.mistral.ai" not in hosts
            assert not router.is_cooled_down(mis["unique"])
        else:
            data, used = asyncio.run(_run())
            assert used["unique"] == mis["unique"]
            assert hosts[-1] == "api.mistral.ai"
    finally:
        P._req_tools.reset(tok)
