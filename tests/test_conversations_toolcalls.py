"""api_style `conversations` (Mistral): tool call in TUTTE le casistiche.

Forme di richiesta/risposta copiate dai probe REALI su
https://api.mistral.ai/v1/conversations (2026-12-17, id anonimizzati):
- 400 "Not the same number of function calls and responses" (call senza
  result), "Unexpected role 'tool' after role 'user'" (result orfano o dopo
  un messaggio), "Expected last role User or Tool (or Assistant with prefix
  True)", "Duplicate tool call id in assistant message", "Function name was
  X but must be a-z, A-Z, 0-9, ..." (code 3290);
- 422 tool senza `parameters`, tool_choice diverso da auto/none/required,
  `parallel_tool_calls` (top-level e in completion_args), tool type custom;
- risposta: max_tokens raggiunto -> arguments troncati SENZA segnale di
  troncamento; prefill (`prefix: true`) ripetuto in testa al content;
  stream con eventi tool.execution.* (tool builtin web_search).
Pipeline: toolrepair / texttoolparse / fakecall / histnorm girano sull'output
gia' tradotto in Chat Completions (non-stream e stream). Nessuna rete.
"""
import asyncio
import json

import httpx
import pytest

from app import protocols as P
from app.forwarder import Forwarder

from test_protocol_conversations import (DEP, _aiter, _collect, _events,
                                         _mk_router, _split, _sse_conv,
                                         _tool_calls_from)

_TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Get weather for a city",
    "parameters": {"type": "object",
                   "properties": {"city": {"type": "string"},
                                  "urgent": {"type": "boolean"}},
                   "required": ["city"]}}}]
_TIME = {"type": "function", "function": {
    "name": "get_time", "description": "Get local time for a city",
    "parameters": {"type": "object",
                   "properties": {"city": {"type": "string"}}}}}
_U = {"role": "user", "content": "Weather in Rome and Milan?"}


def _call(i, name="get_weather", args='{"city": "Roma"}'):
    return {"id": i, "type": "function",
            "function": {"name": name, "arguments": args}}


def _fc(tcid, name, args, fid="fc_01a2", model="mistral-small-latest"):
    """Entry function.call REALE (non-stream)."""
    return {"object": "entry", "type": "function.call",
            "created_at": "2026-12-17T09:13:49.707607Z", "completed_at": None,
            "model": model, "id": fid, "tool_call_id": tcid, "name": name,
            "arguments": args, "confirmation_status": None}


def _msg(text, model="mistral-small-latest"):
    return {"object": "entry", "type": "message.output",
            "created_at": "2026-12-17T09:14:52.976137Z",
            "completed_at": "2026-12-17T09:14:53.174198Z", "model": model,
            "id": "msg_01a2", "role": "assistant", "content": text}


def _resp(outputs, pt=129, ct=24):
    return {"object": "conversation.response", "conversation_id": "conv_x",
            "outputs": outputs,
            "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                      "total_tokens": pt + ct}, "guardrails": None}


def _fcd(oi, tcid, args, name="get_weather", fid="fc_01a2"):
    """Evento function.call.delta REALE: name e tool_call_id su OGNI delta."""
    return {"type": "function.call.delta",
            "created_at": "2026-12-17T09:14:51.823838Z", "output_index": oi,
            "id": fid, "model": "mistral-small-latest", "name": name,
            "tool_call_id": tcid, "arguments": args}


def _mod(oi, text):
    return {"type": "message.output.delta",
            "created_at": "2026-12-17T09:14:54.360980Z", "output_index": oi,
            "id": "msg_01a2", "content_index": 0,
            "model": "mistral-small-latest", "role": "assistant",
            "content": text}


_STARTED = {"type": "conversation.response.started",
            "created_at": "2026-12-17T09:14:51.820609Z",
            "conversation_id": "conv_x"}


def _done(pt=133, ct=24):
    return {"type": "conversation.response.done",
            "created_at": "2026-12-17T09:14:51.953143Z",
            "usage": {"prompt_tokens": pt, "completion_tokens": ct,
                      "total_tokens": pt + ct}}


def _stream(events, step=7, req=None):
    blob = _sse_conv(events)
    out = asyncio.run(_collect(P.stream_translator(
        "conversations", _aiter(_split(blob, step)), DEP, req=req)))
    assert out.endswith(b"data: [DONE]\n\n")
    return _events(out)


def _text(evs):
    return "".join((e["choices"][0]["delta"].get("content") or "")
                   for e in evs if e.get("choices"))


def _fin(evs):
    fin = [e["choices"][0]["finish_reason"] for e in evs
           if e.get("choices") and e["choices"][0]["finish_reason"]]
    assert len(fin) == 1
    return fin[0]


def _req(messages, **kw):
    return {"model": "x", "messages": messages, **kw}


def _conv(messages, **kw):
    return P.chat_to_conversations(_req(messages, **kw), DEP)


def _shape(inputs):
    return [(e.get("type") or e.get("role"), e.get("tool_call_id"))
            for e in inputs]


# ===================================================== richiesta: history
def test_call_without_result_gets_empty_synthetic_result():
    """Reale: 400 'Not the same number of function calls and responses'."""
    body = _conv([_U, {"role": "assistant", "content": None, "tool_calls": [
        _call("abcdef123"), _call("bcdefg234", args='{"city":"Milano"}')]},
        {"role": "tool", "tool_call_id": "abcdef123", "content": "sunny"}],
        tools=_TOOLS)
    assert body["inputs"][1:] == [
        {"type": "function.call", "tool_call_id": "abcdef123",
         "name": "get_weather", "arguments": '{"city": "Roma"}'},
        {"type": "function.call", "tool_call_id": "bcdefg234",
         "name": "get_weather", "arguments": '{"city":"Milano"}'},
        {"type": "function.result", "tool_call_id": "abcdef123",
         "result": "sunny"},
        {"type": "function.result", "tool_call_id": "bcdefg234",
         "result": ""}]


def test_call_as_last_input_is_closed():
    """Reale: 400 'Expected last role User or Tool' se l'ultimo input e' una
    function.call."""
    body = _conv([_U, {"role": "assistant", "tool_calls": [
        _call("abcdef123")]}], tools=_TOOLS)
    assert _shape(body["inputs"]) == [
        ("user", None), ("function.call", "abcdef123"),
        ("function.result", "abcdef123")]
    assert body["inputs"][-1]["result"] == ""


def test_result_after_user_message_becomes_user_text():
    """Reale: 400 "Unexpected role 'tool' after role 'user'" -> la call viene
    chiusa prima del messaggio user, il result tardivo diventa testo user."""
    body = _conv([_U, {"role": "assistant", "tool_calls": [
        _call("abcdef123")]}, {"role": "user", "content": "hurry"},
        {"role": "tool", "tool_call_id": "abcdef123", "content": "sunny"}],
        tools=_TOOLS)
    assert _shape(body["inputs"]) == [
        ("user", None), ("function.call", "abcdef123"),
        ("function.result", "abcdef123"), ("user", None)]
    assert body["inputs"][-1]["content"] == (
        "hurry\n\n[tool result abcdef123]\nsunny")


def test_duplicate_ids_get_synthetic_ids_results_fifo():
    """Reale: 400 'Duplicate tool call id in assistant message'."""
    body = _conv([_U, {"role": "assistant", "tool_calls": [
        _call("abcdef123"), _call("abcdef123", args='{"city":"Milano"}')]},
        {"role": "tool", "tool_call_id": "abcdef123", "content": "sunny"},
        {"role": "tool", "tool_call_id": "abcdef123", "content": "rain"}],
        tools=_TOOLS)
    ins = body["inputs"]
    assert [e["tool_call_id"] for e in ins[1:3]] == ["abcdef123", "gwcall2"]
    assert [(e["tool_call_id"], e["result"]) for e in ins[3:]] == [
        ("abcdef123", "sunny"), ("gwcall2", "rain")]


def test_missing_and_empty_ids_are_synthetic_and_stable():
    """Reale: entry senza tool_call_id -> 422; id vuoto accettato ma non
    abbinabile. Id sintetici posizionali (stessa history -> stessi byte)."""
    msgs = [_U, {"role": "assistant", "tool_calls": [
        {"type": "function", "function": {"name": "get_weather",
                                          "arguments": "{}"}},
        _call("", args='{"city":"Milano"}')]},
        {"role": "tool", "content": "sunny"},
        {"role": "tool", "tool_call_id": "", "content": "rain"}]
    a = _conv(msgs, tools=_TOOLS)
    assert a == _conv(msgs, tools=_TOOLS)
    assert [(e["type"], e["tool_call_id"]) for e in a["inputs"][1:]] == [
        ("function.call", "gwcall1"), ("function.call", "gwcall2"),
        ("function.result", "gwcall1"), ("function.result", "gwcall2")]
    assert [e.get("result") for e in a["inputs"][3:]] == ["sunny", "rain"]


def test_tool_content_list_and_object():
    body = _conv([_U, {"role": "assistant", "tool_calls": [
        _call("a1"), _call("b2")]},
        {"role": "tool", "tool_call_id": "a1",
         "content": [{"type": "text", "text": "sun"},
                     {"type": "text", "text": "ny"}]},
        {"role": "tool", "tool_call_id": "b2", "content": {"temp": 20}}],
        tools=_TOOLS)
    # Reale: result oggetto -> 422; deve essere stringa.
    assert [e["result"] for e in body["inputs"][3:]] == [
        "sunny", '{"temp": 20}']


@pytest.mark.parametrize("args,expected", [
    ({"city": "Roma"}, '{"city": "Roma"}'),
    (None, "{}"),
    ("city=Roma", "city=Roma"),      # reale: accettata cosi' (200)
    ("", ""),                        # reale: accettata (200)
])
def test_history_arguments_serialization(args, expected):
    body = _conv([_U, {"role": "assistant", "tool_calls": [
        _call("a1", args=args)]},
        {"role": "tool", "tool_call_id": "a1", "content": "ok"}],
        tools=_TOOLS)
    assert body["inputs"][1]["arguments"] == expected


def test_assistant_prefill_last_gets_prefix_true():
    """Reale: 400 senza `prefix: true` sull'ultimo assistant."""
    body = _conv([{"role": "user", "content": "Count to five."},
                  {"role": "assistant", "content": "ZQX7 one,"}])
    assert body["inputs"][-1] == {"role": "assistant",
                                  "content": "ZQX7 one,", "prefix": True}
    body = _conv([{"role": "user", "content": "Count to five."}])
    assert "prefix" not in body["inputs"][-1]


# ======================================================== richiesta: tools
_BAD = {"type": "function", "function": {
    "name": "mcp__srv:tool/x", "description": "d",
    "parameters": {"type": "object", "properties": {}}}}
_SPACE = {"type": "function", "function": {
    "name": "my tool", "parameters": {"type": "object", "properties": {}}}}
_DOTS = {"type": "function", "function": {
    "name": "my.tool-name", "parameters": {"type": "object",
                                           "properties": {}}}}


def test_invalid_tool_names_sanitized_reversibly():
    """Reale: 'Function name was mcp__srv:tool/x but must be a-z, A-Z, 0-9,
    or contain underscores, dashes, and non consecutive dots' (400)."""
    msgs = [_U, {"role": "assistant", "tool_calls": [
        _call("a1", name="mcp__srv:tool/x", args="{}")]},
        {"role": "tool", "tool_call_id": "a1", "content": "ok"}]
    body = _conv(msgs, tools=[_BAD, _SPACE, _DOTS] + _TOOLS)
    assert [t["function"]["name"] for t in body["tools"]] == [
        "mcp__srv_tool_x", "my_tool", "my.tool-name", "get_weather"]
    assert body["inputs"][1]["name"] == "mcp__srv_tool_x"
    # Il client non e' toccato (copia).
    assert _BAD["function"]["name"] == "mcp__srv:tool/x"
    req = _req(msgs, tools=[_BAD, _SPACE, _DOTS] + _TOOLS)
    out = P.conversations_to_chat(_resp([
        _fc("PxxVHFEK6", "mcp__srv_tool_x", "{}"),
        _fc("LSkWUx1Qv", "my_tool", "{}", fid="fc_2"),
        _fc("2yZbTis26", "my.tool-name", "{}", fid="fc_3")]), DEP, req)
    assert [t["function"]["name"]
            for t in out["choices"][0]["message"]["tool_calls"]] == [
        "mcp__srv:tool/x", "my tool", "my.tool-name"]
    evs = _stream([_STARTED, _fcd(0, "PxxVHFEK6", "", "mcp__srv_tool_x"),
                   _fcd(0, "PxxVHFEK6", "{}", "mcp__srv_tool_x"), _done()],
                  req=req)
    assert _tool_calls_from(evs)[0]["name"] == "mcp__srv:tool/x"


def test_sanitized_name_never_collides_with_valid_one():
    t2 = {"type": "function", "function": {
        "name": "my_tool", "parameters": {"type": "object"}}}
    body = _conv([_U], tools=[_SPACE, t2])
    assert [t["function"]["name"] for t in body["tools"]] == [
        "my_tool_2", "my_tool"]


def test_tool_without_parameters_and_non_function_tools():
    """Reale: tool senza parameters -> 422; type custom -> 422; web_search
    accettato ma ESEGUITO lato Mistral (tool.execution) -> scartato."""
    body = _conv([_U], tools=[
        {"type": "function", "function": {"name": "ping"}},
        {"type": "function", "function": {"name": "p2", "parameters": None}},
        {"type": "web_search"}, {"type": "custom", "name": "foo"},
        {"type": "function", "function": {"description": "senza nome"}}])
    assert body["tools"] == [
        {"type": "function", "function": {
            "name": "ping", "parameters": {"type": "object",
                                           "properties": {}}}},
        {"type": "function", "function": {
            "name": "p2", "parameters": {"type": "object",
                                         "properties": {}}}}]


@pytest.mark.parametrize("tc", [
    {"type": "function", "function": {"name": "get_time"}},
    {"type": "function", "name": "get_time"},
    {"name": "get_time"},
    "get_time",
])
def test_forced_function_is_emulated(tc):
    """Reale: tool_choice oggetto/nome -> 422 (solo auto/none/required).
    Emulazione verificata dal vivo: tools ristretti + 'required' -> 200 e
    function.call di quella funzione (anche con history di altri tool)."""
    body = _conv([_U], tools=_TOOLS + [_TIME], tool_choice=tc)
    assert [t["function"]["name"] for t in body["tools"]] == ["get_time"]
    assert body["completion_args"]["tool_choice"] == "required"


def test_forced_undeclared_function_ignored_and_any_maps_required():
    body = _conv([_U], tools=_TOOLS, tool_choice={
        "type": "function", "function": {"name": "nope"}})
    assert [t["function"]["name"] for t in body["tools"]] == ["get_weather"]
    assert "completion_args" not in body
    body = _conv([_U], tools=_TOOLS, tool_choice="any")
    assert body["completion_args"]["tool_choice"] == "required"


def test_parallel_tool_calls_never_sent():
    """Reale: parallel_tool_calls -> 422 sia top-level sia in
    completion_args: si emula lato risposta."""
    body = _conv([_U], tools=_TOOLS, parallel_tool_calls=False)
    assert "parallel_tool_calls" not in body
    assert "parallel_tool_calls" not in body.get("completion_args", {})


# ============================================================ risposta
_PAR = [_fc("rG5AmBvaM", "get_weather", '{"city": "Rome"}', "fc_1"),
        _fc("TB4THGpDp", "get_weather", '{"city": "Milan"}', "fc_2")]
_PAR_STREAM = [
    _STARTED, _fcd(0, "F0X74Zu85", "", fid="fc_1"),
    _fcd(0, "F0X74Zu85", '{"city": "', fid="fc_1"),
    _fcd(0, "F0X74Zu85", 'Rome"}', fid="fc_1"),
    _fcd(1, "g3unMpaGq", '{"', fid="fc_2"),
    _fcd(1, "g3unMpaGq", 'city": "M', fid="fc_2"),
    _fcd(1, "g3unMpaGq", 'ilan"}', fid="fc_2"), _done()]


def test_parallel_false_keeps_first_call():
    req = _req([_U], tools=_TOOLS, parallel_tool_calls=False)
    out = P.conversations_to_chat(_resp(_PAR), DEP, req)
    tcs = out["choices"][0]["message"]["tool_calls"]
    assert [t["id"] for t in tcs] == ["rG5AmBvaM"]
    # senza il flag: entrambe
    out = P.conversations_to_chat(_resp(_PAR), DEP, _req([_U]))
    assert len(out["choices"][0]["message"]["tool_calls"]) == 2


@pytest.mark.parametrize("step", [1, 5, 10_000])
def test_stream_parallel_false_keeps_first_call(step):
    req = _req([_U], tools=_TOOLS, parallel_tool_calls=False)
    evs = _stream(_PAR_STREAM, step, req=req)
    assert _tool_calls_from(evs) == {0: {
        "id": "F0X74Zu85", "name": "get_weather",
        "arguments": '{"city": "Rome"}', "ids": 1}}
    assert _fin(evs) == "tool_calls"


def test_max_tokens_reached_is_length():
    """Reale (max_tokens=8): arguments '{"city":' troncati e nessun segnale
    di troncamento nella risposta -> finish_reason 'length'."""
    resp = _resp([_fc("TuYZM4ywx", "get_weather", '{"city":')], 75, 8)
    out = P.conversations_to_chat(resp, DEP, _req([_U], max_tokens=8))
    assert out["choices"][0]["finish_reason"] == "length"
    out = P.conversations_to_chat(resp, DEP, _req([_U], max_tokens=50))
    assert out["choices"][0]["finish_reason"] == "tool_calls"
    evs = _stream([_STARTED, _fcd(0, "u9jmdktZU", ""),
                   _fcd(0, "u9jmdktZU", '{"city":'), _done(75, 8)],
                  req=_req([_U], max_completion_tokens=8))
    assert _fin(evs) == "length"


@pytest.mark.parametrize("step", [1, 3, 10_000])
def test_prefill_echo_stripped(step):
    """Reale: prefix 'ZQX7 one,' -> content 'ZQX7 one, two, three, four,
    five.' (il prefisso e' ripetuto)."""
    req = _req([{"role": "user", "content": "Count to five."},
                {"role": "assistant", "content": "ZQX7 one,"}])
    out = P.conversations_to_chat(_resp([_msg(
        "ZQX7 one, two, three, four, five.")]), DEP, req)
    assert out["choices"][0]["message"]["content"] == (
        " two, three, four, five.")
    evs = _stream([_STARTED, _mod(0, "ZQX7"), _mod(0, " one, two,"),
                   _mod(0, " three."), _done()], step, req=req)
    assert _text(evs) == " two, three."
    # niente eco -> testo intatto
    evs = _stream([_STARTED, _mod(0, "Two"), _mod(0, ", three."), _done()],
                  step, req=req)
    assert _text(evs) == "Two, three."


def test_arguments_object_and_missing_ids_in_response():
    out = P.conversations_to_chat(_resp([
        {"type": "function.call", "name": "get_weather",
         "arguments": {"city": "Roma"}},
        {"type": "function.call", "name": "get_weather",
         "arguments": {"city": "Milano"}}]), DEP)
    tcs = out["choices"][0]["message"]["tool_calls"]
    assert [t["function"]["arguments"] for t in tcs] == [
        '{"city": "Roma"}', '{"city": "Milano"}']
    assert tcs[0]["id"] and tcs[1]["id"] and tcs[0]["id"] != tcs[1]["id"]


@pytest.mark.parametrize("step", [1, 4, 10_000])
def test_stream_tool_call_id_missing_or_changing(step):
    """tool_call_id assente nel primo delta, poi presente, poi diverso: la
    call resta UNA (chiave output_index); name solo nel primo delta."""
    d1 = _fcd(0, "", "")
    d2 = dict(_fcd(0, "abc", '{"city":'), name="")
    d3 = dict(_fcd(0, "zzz", ' "Roma"}'))
    d3.pop("name")
    evs = _stream([_STARTED, d1, d2, d3, _done()], step)
    calls = _tool_calls_from(evs)
    assert list(calls) == [0]
    assert calls[0]["name"] == "get_weather"
    assert calls[0]["arguments"] == '{"city": "Roma"}'
    assert calls[0]["id"] == "fc_01a2" and calls[0]["ids"] == 1


def test_stream_name_arrives_late_and_empty_args():
    d1 = dict(_fcd(0, "abc", ""), name="")
    evs = _stream([_STARTED, d1, _fcd(0, "abc", ""), _done()], 10_000)
    calls = _tool_calls_from(evs)
    assert calls[0]["name"] == "get_weather"
    assert calls[0]["arguments"] == ""
    assert _fin(evs) == "tool_calls"


def test_stream_unknown_events_ignored():
    """Forma reale degli eventi del tool builtin web_search + eventi agent."""
    evs = _stream([
        _STARTED,
        {"type": "tool.execution.started", "output_index": 0,
         "id": "tool_exec_01a2", "model": "mistral-small-latest",
         "name": "web_search", "arguments": "{\"", "function": "web_search"},
        {"type": "tool.execution.delta", "output_index": 0,
         "id": "tool_exec_01a2", "name": "web_search",
         "arguments": "query\": \"x\"}", "function": "web_search"},
        {"type": "tool.execution.done", "output_index": 0,
         "id": "tool_exec_01a2", "name": "web_search",
         "function": "web_search", "info": {"results": []}},
        {"type": "agent.handoff.started", "output_index": 1},
        {"type": "agent.handoff.done", "output_index": 1},
        _mod(2, [{"type": "text", "text": "Inter."},
                 {"type": "tool_reference", "tool": "web_search",
                  "title": "t", "url": "https://x.test"}]),
        _done()])
    assert _text(evs) == "Inter."
    assert _tool_calls_from(evs) == {}
    assert _fin(evs) == "stop"


# ====================================== tool call native Mistral come TESTO
_V3 = ('[TOOL_CALLS][{"name": "get_weather", "arguments": {"city": "Rome"}},'
       ' {"name": "get_weather", "arguments": {"city": "Milan"}}]')
_V11 = ('[TOOL_CALLS]get_weather[ARGS]{"city": "Rome"}'
        '[TOOL_CALLS]get_weather[CALL_ID]a1B2c3D4e[ARGS]{"city": "Milan"}')


@pytest.mark.parametrize("text", [_V3, _V11, "Controllo. " + _V3])
def test_text_tool_calls_nonstream(text):
    out = P.conversations_to_chat(_resp([_msg(text)]), DEP,
                                  _req([_U], tools=_TOOLS))
    ch = out["choices"][0]
    assert ch["finish_reason"] == "tool_calls"
    assert [json.loads(t["function"]["arguments"])["city"]
            for t in ch["message"]["tool_calls"]] == ["Rome", "Milan"]
    assert ch["message"]["content"] == (
        "Controllo." if text.startswith("Controllo") else None)
    if text == _V11:
        assert ch["message"]["tool_calls"][1]["id"] == "a1B2c3D4e"


@pytest.mark.parametrize("step", [1, 3, 10_000])
@pytest.mark.parametrize("text", [_V3, _V11, "Controllo. " + _V3])
def test_text_tool_calls_stream(text, step):
    chunks = [text[i:i + 6] for i in range(0, len(text), 6)]
    evs = _stream([_STARTED] + [_mod(0, c) for c in chunks] + [_done()],
                  step)
    calls = _tool_calls_from(evs)
    assert [json.loads(c["arguments"])["city"] for c in calls.values()] == [
        "Rome", "Milan"]
    assert all(c["name"] == "get_weather" for c in calls.values())
    assert _text(evs) == ("Controllo. " if text.startswith("Controllo")
                          else "")
    assert _fin(evs) == "tool_calls"


@pytest.mark.parametrize("text", [
    '[TOOL_CALLS][{"name": "get_weather", "arguments": {"city": "Ro',
    "Usa i marker [TOOL_CALLS] per chiamare.",
    "Array [TOOL", "[1, 2]"])
def test_text_tool_calls_unparsable_stays_text(text):
    out = P.conversations_to_chat(_resp([_msg(text)]), DEP)
    assert out["choices"][0]["message"]["content"] == text
    assert "tool_calls" not in out["choices"][0]["message"]
    evs = _stream([_STARTED, _mod(0, text[:5]), _mod(0, text[5:]), _done()],
                  2)
    assert _text(evs) == text
    assert _tool_calls_from(evs) == {}


# ======================================== pipeline (forwarder, MockTransport)
_REPAIR_CASES = [
    ('{"city": "Roma", "urgent": True}', {"city": "Roma", "urgent": True}),
    ('{"city": "Roma",}', {"city": "Roma"}),
    ('```json\n{"city": "Roma"}\n```', {"city": "Roma"}),
    ('{"city": "Roma"', {"city": "Roma"}),
]
_PAYLOAD = {"model": "scrocco-llm-test", "max_tokens": 64,
            "messages": [{"role": "user", "content": "meteo Roma?"}],
            "tools": _TOOLS}


def _fwd(handler):
    return Forwarder(client=httpx.AsyncClient(
        transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("bad,good", _REPAIR_CASES)
def test_pipeline_nonstream_args_repaired_without_rotation(bad, good):
    router, mis, _ = _mk_router()
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json=_resp([_fc("t1", "get_weather", bad)],
                                              20, 9))

    data, used = asyncio.run(_fwd(handler).call_with_fallback(
        router, "test", mis, dict(_PAYLOAD)))
    assert hosts == ["api.mistral.ai"] and used["unique"] == mis["unique"]
    tc = data["choices"][0]["message"]["tool_calls"][0]
    assert json.loads(tc["function"]["arguments"]) == good
    assert tc["id"] == "t1"


def _stream_fwd(events, payload, step=5):
    _, mis, _ = _mk_router()
    blob = _sse_conv(events)
    seen = []

    async def _body():
        for c in _split(blob, step):
            yield c

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, content=_body(),
                              headers={"content-type": "text/event-stream"})

    async def _run():
        gen = await _fwd(handler).stream_response(mis, {**payload,
                                                        "stream": True})
        return await _collect(gen)

    return seen, _events(asyncio.run(_run()))


@pytest.mark.parametrize("bad,good", _REPAIR_CASES)
def test_pipeline_stream_args_repaired(bad, good):
    frags = [bad[i:i + 4] for i in range(0, len(bad), 4)]
    events = ([_STARTED, _fcd(0, "t1", "")]
              + [_fcd(0, "t1", f) for f in frags] + [_done(20, 9)])
    _, evs = _stream_fwd(events, _PAYLOAD)
    calls = _tool_calls_from(evs)
    assert json.loads(calls[0]["arguments"]) == good
    assert calls[0]["id"] == "t1"


def test_pipeline_stream_restores_names_and_parallel_false():
    payload = {**_PAYLOAD, "tools": [_BAD] + _TOOLS,
               "parallel_tool_calls": False}
    events = [_STARTED, _fcd(0, "a", "", "mcp__srv_tool_x", "fc_1"),
              _fcd(0, "a", "{}", "mcp__srv_tool_x", "fc_1"),
              _fcd(1, "b", '{"city": "Roma"}', fid="fc_2"), _done()]
    seen, evs = _stream_fwd(events, payload)
    assert [t["function"]["name"] for t in seen[0]["tools"]] == [
        "mcp__srv_tool_x", "get_weather"]
    assert "parallel_tool_calls" not in seen[0]
    assert _tool_calls_from(evs) == {0: {
        "id": "a", "name": "mcp__srv:tool/x", "arguments": "{}", "ids": 1}}


def test_pipeline_nonstream_restores_names_and_forced_choice():
    router, mis, _ = _mk_router()
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_resp([
            _fc("cHcOvVNuo", "mcp__srv_tool_x", "{}")]))

    payload = {**_PAYLOAD, "tools": [_BAD] + _TOOLS,
               "tool_choice": {"type": "function",
                               "function": {"name": "mcp__srv:tool/x"}}}
    data, _ = asyncio.run(_fwd(handler).call_with_fallback(
        router, "test", mis, payload))
    assert [t["function"]["name"] for t in seen[0]["tools"]] == [
        "mcp__srv_tool_x"]
    assert seen[0]["completion_args"]["tool_choice"] == "required"
    assert data["choices"][0]["message"]["tool_calls"][0]["function"][
        "name"] == "mcp__srv:tool/x"


def test_pipeline_nonstream_text_toolcall_generic_format():
    """Formato testuale NON Mistral (`<tool_call>{json}</tool_call>`) dentro
    message.output: lo converte texttoolparse nel forwarder, come per gli
    altri stili."""
    router, mis, _ = _mk_router()

    def handler(request):
        return httpx.Response(200, json=_resp([_msg(
            '<tool_call>{"name": "get_weather", "arguments": '
            '{"city": "Roma"}}</tool_call>')]))

    data, used = asyncio.run(_fwd(handler).call_with_fallback(
        router, "test", mis, dict(_PAYLOAD)))
    assert used["unique"] == mis["unique"]
    tc = data["choices"][0]["message"]["tool_calls"][0]
    assert tc["function"]["name"] == "get_weather"
    assert json.loads(tc["function"]["arguments"]) == {"city": "Roma"}


def test_pipeline_nonstream_mistral_text_toolcall():
    router, mis, _ = _mk_router()

    def handler(request):
        return httpx.Response(200, json=_resp([_msg(_V3)]))

    data, used = asyncio.run(_fwd(handler).call_with_fallback(
        router, "test", mis, dict(_PAYLOAD)))
    assert used["unique"] == mis["unique"]
    tcs = data["choices"][0]["message"]["tool_calls"]
    assert [json.loads(t["function"]["arguments"]) for t in tcs] == [
        {"city": "Rome"}, {"city": "Milan"}]
    assert data["choices"][0]["finish_reason"] == "tool_calls"


def test_pipeline_nonstream_fake_toolcall_escalates():
    """Tool call testuale NON recuperabile (nome non dichiarato): fakecall
    -> escalation su un altro deployment, come per gli altri stili."""
    router, mis, good = _mk_router()
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "api.mistral.ai":
            return httpx.Response(200, json=_resp([_msg(
                "<function=get_wether><parameter=city>Roma</parameter>"
                "</function>")]))
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": None, "tool_calls": [
                {"id": "x", "type": "function", "function": {
                    "name": "get_weather",
                    "arguments": '{"city":"Roma"}'}}]},
            "finish_reason": "tool_calls"}]})

    # Il router di test mette i deployment nel bucket `-fallback`
    # (escalation): li' fakecall NON ruota (niente loop), toglie i marker.
    data, used = asyncio.run(_fwd(handler).call_with_fallback(
        router, "test", mis, dict(_PAYLOAD)))
    assert hosts == ["api.mistral.ai"]
    msg = data["choices"][0]["message"]
    assert "tool_calls" not in msg and "<function=" not in msg["content"]
    # Fuori dal bucket di escalation: escalation su un altro deployment.
    hosts.clear()
    router.force_escalation = lambda *a, **k: good
    data, used = asyncio.run(_fwd(handler).call_with_fallback(
        router, "test", {**mis, "group": "scrocco-llm-test"},
        dict(_PAYLOAD)))
    assert hosts == ["api.mistral.ai", "ok.test"]
    assert used["unique"] == good["unique"]
    assert data["choices"][0]["message"]["tool_calls"][0]["id"] == "x"


def test_pipeline_histnorm_runs_before_translation():
    """histnorm (coda) toglie la call pendente e il tool orfano PRIMA della
    traduzione: nessuna function.call/result sintetica arriva a Mistral."""
    router, mis, _ = _mk_router()
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=_resp([_msg("ok")]))

    payload = {**_PAYLOAD, "messages": [
        {"role": "user", "content": "meteo Roma?"},
        {"role": "assistant", "content": "Controllo.", "tool_calls": [
            _call("dangling1")]},
        {"role": "tool", "tool_call_id": "ghost", "content": "x"}]}
    asyncio.run(_fwd(handler).call_with_fallback(router, "test", mis,
                                                 payload))
    assert seen[0]["inputs"] == [
        {"role": "user", "content": "meteo Roma?"},
        {"role": "assistant", "content": "Controllo.", "prefix": True}]


# ============================================ prefill falso / nome troncato
_PLACEHOLDER = {"role": "user", "content": "[contenuto non testuale omesso]"}


@pytest.mark.parametrize("tail", [
    {"role": "user", "content": [{"type": "image_url", "image_url": {
        "url": "data:image/png;base64,AAAA"}}]},
    {"role": "user", "content": ""},
    {"role": "system", "content": "sii breve"},
    {"role": "assistant", "content": None},
])
def test_no_false_prefill_when_last_message_dropped(tail):
    """L'ultimo messaggio sorgente non produce input (solo immagine, vuoto,
    `system` in coda): il vecchio assistant NON diventa un prefill (il
    modello ne continuerebbe il testo); l'ultimo input resta `user`."""
    msgs = [{"role": "user", "content": "ciao"},
            {"role": "assistant", "content": "Risposta vecchia"}, tail]
    body = _conv(msgs)
    assert body["inputs"][-2:] == [
        {"role": "assistant", "content": "Risposta vecchia"}, _PLACEHOLDER]
    assert all("prefix" not in i for i in body["inputs"])
    # una sola fonte di verita': nessun prefisso da togliere dalla risposta
    req = _req(msgs)
    assert P._conv_req_ctx(req, DEP)["prefix"] == ""
    out = P.conversations_to_chat(_resp([_msg(
        "Risposta vecchia e poi altro")]), DEP, req)
    assert out["choices"][0]["message"]["content"] == (
        "Risposta vecchia e poi altro")


def test_real_prefill_unchanged_and_ctx_follows_request():
    msgs = [{"role": "user", "content": "Count to five."},
            {"role": "assistant", "content": "ZQX7 one,"}]
    assert _conv(msgs)["inputs"][-1] == {
        "role": "assistant", "content": "ZQX7 one,", "prefix": True}
    assert P._conv_req_ctx(_req(msgs), DEP)["prefix"] == "ZQX7 one,"


def test_name_map_truncation_never_ends_with_dot():
    """Reale: 400 Mistral 3290 se il nome inviato finisce con '.' (il taglio
    a 250 cadeva su un punto)."""
    name = "a" * 249 + ".b" + "/x" * 20
    sent = P._conv_name_map({"tools": [{"type": "function",
                                        "function": {"name": name}}]})[name]
    assert len(sent) <= 250 and not sent.endswith(".")
    assert P._CONV_NAME_OK.fullmatch(sent)
    dots = "." * 300 + "/"
    assert P._conv_name_map({"tools": [{"type": "function", "function": {
        "name": dots}}]})[dots] == "_"
