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
            "max_tokens": 50, "max_completion_tokens": 40, "top_p": 0.9,
            "stop": "\n", "stream_options": {"include_usage": True},
            "tools": [{"type": "function", "function": {"name": "f"}},
                      {"type": "code_interpreter"}, "bogus"],
            "tool_choice": "required",
            "response_format": {"type": "json_object"},
            "presence_penalty": 0.5, "frequency_penalty": 0.1, "n": 2,
            "logprobs": True, "parallel_tool_calls": True,
            "reasoning_effort": "high", "user": "u", "seed": 1,
            "messages": [{"role": "user", "content": "q"}]}
    out = P.chat_to_conversations(body, DEP)
    assert set(out) == {"model", "inputs", "stream", "store", "tools",
                        "completion_args"}
    assert out["stream"] is True
    # tool senza parameters -> schema oggetto vuoto (Mistral: 422 se manca)
    assert out["tools"] == [{"type": "function", "function": {
        "name": "f", "parameters": {"type": "object", "properties": {}}}}]
    assert out["completion_args"] == {
        "temperature": 0.2, "top_p": 0.9,
        "response_format": {"type": "json_object"}, "presence_penalty": 0.5,
        "max_tokens": 40, "stop": ["\n"], "tool_choice": "required",
        "random_seed": 1}


@pytest.mark.parametrize("tc,tools,expected", [
    ("auto", True, "auto"), ("none", True, "none"), ("none", False, "none"),
    ("required", True, "required"), ("required", False, None),
    # funzione forzata -> emulata con "required" (tools ristretti a "f")
    ({"type": "function", "function": {"name": "f"}}, True, "required"),
    ({"type": "function", "function": {"name": "g"}}, True, None),
    ("any", True, "required"), (None, True, None)])
def test_request_tool_choice(tc, tools, expected):
    body = {"messages": [{"role": "user", "content": "q"}]}
    if tc is not None:
        body["tool_choice"] = tc
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": "f"}}]
    out = P.chat_to_conversations(body, DEP)
    if expected is None:
        assert "completion_args" not in out
    else:
        assert out["completion_args"] == {"tool_choice": expected}


def test_request_without_tools_or_args_unchanged():
    out = P.chat_to_conversations(
        {"model": "x", "stream_options": {"include_usage": True}, "n": 1,
         "tools": [], "messages": [{"role": "user", "content": "q"}]}, DEP)
    assert out == {"model": "mistral-medium-latest",
                   "inputs": [{"role": "user", "content": "q"}],
                   "stream": False, "store": False}
    out = P.chat_to_conversations(
        {"max_tokens": 32, "stop": ["a", "b"],
         "messages": [{"role": "user", "content": "q"}]}, DEP)
    assert out["completion_args"] == {"max_tokens": 32, "stop": ["a", "b"]}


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


def test_request_tool_history_to_function_entries():
    body = {"messages": [
        {"role": "user", "content": "meteo?"},
        {"role": "assistant", "content": "Controllo.", "tool_calls": [
            {"id": "call_AbC-123_xyz_long", "type": "function",
             "function": {"name": "meteo", "arguments": '{"city":"Roma"}'}},
            {"id": "c2", "type": "function",
             "function": {"name": "ora", "arguments": {"tz": "CET"}}},
            {"id": "c3", "type": "function",
             "function": {"name": "nulla", "arguments": None}}]},
        {"role": "tool", "tool_call_id": "call_AbC-123_xyz_long",
         "content": "sole"},
        {"role": "tool", "tool_call_id": "c2",
         "content": [{"type": "text", "text": "12:00"}]},
        {"role": "tool", "tool_call_id": "c3", "content": None},
        {"role": "user", "content": "grazie"}]}
    out = P.chat_to_conversations(body, DEP)
    assert out["inputs"] == [
        {"role": "user", "content": "meteo?"},
        {"role": "assistant", "content": "Controllo."},
        {"type": "function.call", "tool_call_id": "call_AbC-123_xyz_long",
         "name": "meteo", "arguments": '{"city":"Roma"}'},
        {"type": "function.call", "tool_call_id": "c2", "name": "ora",
         "arguments": '{"tz": "CET"}'},
        {"type": "function.call", "tool_call_id": "c3", "name": "nulla",
         "arguments": "{}"},
        {"type": "function.result", "tool_call_id": "call_AbC-123_xyz_long",
         "result": "sole"},
        {"type": "function.result", "tool_call_id": "c2",
         "result": "12:00"},
        {"type": "function.result", "tool_call_id": "c3", "result": ""},
        {"role": "user", "content": "grazie"}]
    for e in out["inputs"]:
        assert not {"id", "created_at", "object"} & set(e)
        if e.get("type") == "function.call":
            assert isinstance(e["arguments"], str)


def test_request_tool_entries_not_merged_and_no_text_turn():
    """Assistant senza testo -> solo function.call; user consecutivi intorno
    alle entry function.* restano separati dalle entry (mai fusi con esse)."""
    body = {"messages": [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
        {"role": "assistant", "content": "fatto"},
        {"role": "assistant", "content": "davvero"}]}
    out = P.chat_to_conversations(body, DEP)
    assert out["inputs"] == [
        {"role": "user", "content": "a"},
        {"type": "function.call", "tool_call_id": "c1", "name": "f",
         "arguments": "{}"},
        {"type": "function.result", "tool_call_id": "c1", "result": "r"},
        {"role": "assistant", "content": "fatto\n\ndavvero",
         "prefix": True}]


def test_request_orphan_tool_result_becomes_user_text():
    body = {"messages": [
        {"role": "user", "content": "q"},
        {"role": "tool", "tool_call_id": "ghost", "content": "dato"},
        {"role": "tool", "content": "senza id"}]}
    out = P.chat_to_conversations(body, DEP)
    assert out["inputs"] == [{"role": "user", "content":
                              "q\n\n[tool result ghost]\ndato"
                              "\n\n[tool result ]\nsenza id"}]
    assert not any(e.get("type") == "function.result" for e in out["inputs"])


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
                         "store", "completion_args"}
    assert body["completion_args"]["temperature"] == 0.3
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
                       "stream": True, "store": False,
                       "completion_args": {"temperature": 0.3,
                                           "max_tokens": 64}}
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


# ---------------------------------------------------------------- tool calls
# Eventi/entry nella forma REALE restituita da Mistral /v1/conversations.
_TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Meteo",
    "parameters": {"type": "object",
                   "properties": {"city": {"type": "string"}}}}}]


def _fc(tcid, name, args, fid="fc_1"):
    return {"object": "entry", "type": "function.call", "id": fid,
            "tool_call_id": tcid, "name": name, "arguments": args,
            "model": "mistral-medium-latest",
            "created_at": "2026-12-17T10:00:00Z"}


def _fcd(oi, tcid, args, name="get_weather", fid="fc_1"):
    return {"type": "function.call.delta", "output_index": oi, "id": fid,
            "model": "mistral-medium-latest", "name": name,
            "tool_call_id": tcid, "arguments": args}


_STARTED = {"type": "conversation.response.started",
            "conversation_id": "conv_1"}
_DONE = {"type": "conversation.response.done",
         "usage": {"prompt_tokens": 20, "completion_tokens": 8,
                   "total_tokens": 28}}


def test_response_single_function_call():
    obj = {"object": "conversation.response", "conversation_id": "c",
           "outputs": [_fc("t378Ta2Ql", "get_weather", '{"city": "Roma"}')],
           "usage": {"prompt_tokens": 5, "completion_tokens": 4,
                     "total_tokens": 9}}
    out = P.conversations_to_chat(obj, DEP)
    ch = out["choices"][0]
    assert ch["finish_reason"] == "tool_calls"
    assert ch["message"] == {"role": "assistant", "content": None,
                             "tool_calls": [{
                                 "id": "t378Ta2Ql", "type": "function",
                                 "function": {"name": "get_weather",
                                              "arguments": '{"city": "Roma"}'}
                             }]}
    assert out["usage"]["total_tokens"] == 9


def test_response_parallel_function_calls_with_text():
    obj = {"outputs": [
        {"object": "entry", "type": "message.output", "role": "assistant",
         "model": "mistral-medium-latest", "content": "Controllo."},
        _fc("a1", "get_weather", '{"city": "Roma"}', "fc_1"),
        _fc("b2", "get_weather", '{"city": "Milano"}', "fc_2")]}
    out = P.conversations_to_chat(obj, DEP)
    ch = out["choices"][0]
    assert ch["finish_reason"] == "tool_calls"
    assert ch["message"]["content"] == "Controllo."
    assert [(t["id"], t["function"]["arguments"])
            for t in ch["message"]["tool_calls"]] == [
        ("a1", '{"city": "Roma"}'), ("b2", '{"city": "Milano"}')]


def _run_stream(events, step):
    blob = _sse_conv(events)
    out = asyncio.run(_collect(P.stream_translator(
        "conversations", _aiter(_split(blob, step)), DEP)))
    assert out.endswith(b"data: [DONE]\n\n")
    assert b"function.call" not in out
    return _events(out)


def _tool_calls_from(evs):
    """Ricompone le tool call come farebbe un client OpenAI."""
    calls: dict[int, dict] = {}
    for e in evs:
        for tc in ((e.get("choices") or [{}])[0].get("delta") or {}).get(
                "tool_calls") or []:
            c = calls.setdefault(tc["index"], {"id": None, "name": None,
                                               "arguments": "", "ids": 0})
            if "id" in tc:
                c["id"] = tc["id"]
                c["ids"] += 1
            fn = tc.get("function") or {}
            if "name" in fn:
                c["name"] = fn["name"]
            c["arguments"] += fn.get("arguments") or ""
    return calls


def _finish(evs):
    fin = [e for e in evs if e.get("choices")
           and e["choices"][0]["finish_reason"]]
    assert len(fin) == 1
    return fin[0]["choices"][0]["finish_reason"]


@pytest.mark.parametrize("step", [1, 3, 7, 10_000])
def test_stream_single_tool_call_fragments(step):
    evs = _run_stream([_STARTED, _fcd(0, "xElMIcU54", ""),
                       _fcd(0, "xElMIcU54", '{"city":'),
                       _fcd(0, "xElMIcU54", ' "Roma"}'), _DONE], step)
    calls = _tool_calls_from(evs)
    assert calls == {0: {"id": "xElMIcU54", "name": "get_weather",
                         "arguments": '{"city": "Roma"}', "ids": 1}}
    assert _finish(evs) == "tool_calls"
    assert evs[-1]["usage"]["total_tokens"] == 28
    assert not any((e.get("choices") or [{}])[0].get("delta", {}).get(
        "content") for e in evs)


@pytest.mark.parametrize("step", [1, 3, 7, 10_000])
def test_stream_parallel_tool_calls_interleaved(step):
    evs = _run_stream([
        _STARTED,
        _fcd(0, "aaa", "", fid="fc_1"), _fcd(1, "bbb", "", fid="fc_2"),
        _fcd(0, "aaa", '{"city": ', fid="fc_1"),
        _fcd(1, "bbb", '{"city": "Mil', fid="fc_2"),
        _fcd(0, "aaa", '"Roma"}', fid="fc_1"),
        _fcd(1, "bbb", 'ano"}', fid="fc_2"), _DONE], step)
    calls = _tool_calls_from(evs)
    assert calls == {
        0: {"id": "aaa", "name": "get_weather",
            "arguments": '{"city": "Roma"}', "ids": 1},
        1: {"id": "bbb", "name": "get_weather",
            "arguments": '{"city": "Milano"}', "ids": 1}}
    assert _finish(evs) == "tool_calls"


@pytest.mark.parametrize("step", [1, 3, 7, 10_000])
def test_stream_text_then_tool_call(step):
    """message.output a output_index 0, tool call a output_index 1: l'index
    OpenAI della tool call resta 0 (progressivo, non l'output_index)."""
    evs = _run_stream([
        _STARTED,
        {"type": "message.output.delta", "output_index": 0, "id": "m1",
         "content_index": 0, "model": "mistral-medium-latest",
         "role": "assistant", "content": "Controllo"},
        _fcd(1, "t1", ""),
        {"type": "message.output.delta", "output_index": 0, "id": "m1",
         "content_index": 0, "model": "mistral-medium-latest",
         "role": "assistant", "content": " ora."},
        _fcd(1, "t1", '{"city": "Roma"}'), _DONE], step)
    text = "".join((e["choices"][0]["delta"].get("content") or "")
                   for e in evs if e.get("choices"))
    assert text == "Controllo ora."
    assert _tool_calls_from(evs) == {0: {
        "id": "t1", "name": "get_weather", "arguments": '{"city": "Roma"}',
        "ids": 1}}
    assert _finish(evs) == "tool_calls"


def test_stream_without_tools_finish_stop():
    evs = _run_stream(STREAM_EVENTS, 3)
    assert _finish(evs) == "stop"
    assert _tool_calls_from(evs) == {}


def test_forwarder_nonstream_tools_e2e():
    router, mis, good = _mk_router()
    seen = []
    resp = {"object": "conversation.response", "conversation_id": "c",
            "outputs": [_fc("t378Ta2Ql", "get_weather", '{"city": "Roma"}')],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4,
                      "total_tokens": 9}}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, json.loads(request.content)))
        return httpx.Response(200, json=resp)

    async def _run():
        fwd = Forwarder(client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler)))
        payload = {**_PAYLOAD, "tools": _TOOLS, "tool_choice": "auto"}
        return await fwd.call_with_fallback(router, "test", mis, payload)

    data, used = asyncio.run(_run())
    assert used["unique"] == mis["unique"]
    assert [h for h, _ in seen] == ["api.mistral.ai"]
    body = seen[0][1]
    assert set(body) == {"model", "inputs", "instructions", "stream",
                         "store", "tools", "completion_args"}
    assert body["tools"] == _TOOLS
    assert body["completion_args"]["tool_choice"] == "auto"
    ch = data["choices"][0]
    assert ch["finish_reason"] == "tool_calls"
    assert ch["message"]["tool_calls"][0]["id"] == "t378Ta2Ql"
    assert ch["message"]["tool_calls"][0]["function"] == {
        "name": "get_weather", "arguments": '{"city": "Roma"}'}


def test_forwarder_stream_tools_e2e():
    _, mis, _ = _mk_router()
    blob = _sse_conv([_STARTED, _fcd(0, "xElMIcU54", ""),
                      _fcd(0, "xElMIcU54", '{"city": "Ro'),
                      _fcd(0, "xElMIcU54", 'ma"}'), _DONE])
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
        history = _PAYLOAD["messages"] + [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c0", "type": "function", "function": {
                    "name": "get_weather", "arguments": '{"city":"Pisa"}'}}]},
            {"role": "tool", "tool_call_id": "c0", "content": "pioggia"},
            {"role": "user", "content": "e Roma?"}]
        gen = await fwd.stream_response(mis, {**_PAYLOAD, "stream": True,
                                              "messages": history,
                                              "tools": _TOOLS})
        return await _collect(gen)

    out = asyncio.run(_run())
    body = seen[0]
    assert body["tools"] == _TOOLS
    assert "stream_options" not in body
    assert body["inputs"] == [
        {"role": "user", "content": "ciao"},
        {"type": "function.call", "tool_call_id": "c0",
         "name": "get_weather", "arguments": '{"city":"Pisa"}'},
        {"type": "function.result", "tool_call_id": "c0",
         "result": "pioggia"},
        {"role": "user", "content": "e Roma?"}]
    evs = _events(out)
    assert _tool_calls_from(evs) == {0: {
        "id": "xElMIcU54", "name": "get_weather",
        "arguments": '{"city": "Roma"}', "ids": 1}}
    assert any(e.get("choices") and e["choices"][0].get("finish_reason")
               == "tool_calls" for e in evs)
    assert out.rstrip().endswith(b"data: [DONE]")
