"""Adapter di protocollo: traduzione OpenAI Chat Completions <-> altri SDK.

scrocco-llm (e i suoi client) parlano SEMPRE OpenAI Chat Completions
(`/chat/completions`). Alcuni provider espongono i modelli solo su protocolli
nativi diversi, selezionati dal client OpenCode tramite l'SDK:

  @ai-sdk/openai-compatible -> /chat/completions   (api_style = chat, default)
  @ai-sdk/openai            -> /responses          (api_style = responses)
  @ai-sdk/anthropic         -> /messages           (api_style = messages)
  @ai-sdk/google            -> /models/{model}:*   (api_style = google)
  Mistral Conversations     -> /conversations      (api_style = conversations)

Questo modulo traduce richiesta, risposta (JSON) e stream SSE dal formato
nativo a Chat Completions, cosi' il resto della pipeline (fallback, filtri
tool/stream, note_result, ...) resta invariato.

Copertura: testo, immagini (data URL), tool calls / tool results, usage.
Non copre: audio, video, generazione immagini (che restano endpoint dedicati).
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any, AsyncIterator

CHAT = "chat"
RESPONSES = "responses"
MESSAGES = "messages"
GOOGLE = "google"
JEV = "jev"
CONVERSATIONS = "conversations"

VALID_STYLES = (CHAT, RESPONSES, MESSAGES, GOOGLE, JEV, CONVERSATIONS)


def normalize_style(value: Any) -> str:
    """Normalizza il valore dell'`api_style` (default 'chat')."""
    v = ("" if value is None else str(value)).strip().lower()
    return v if v in VALID_STYLES else CHAT


def style_of(dep: dict) -> str:
    return normalize_style(dep.get("api_style"))


# --------------------------------------------------------------------------- io
def _sse(obj: Any) -> bytes:
    return b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n"


def _now() -> int:
    return int(time.time())


def _new_id(prefix: str) -> str:
    return f"{prefix}-{int(time.time() * 1000):x}"


# --------------------------------------------------------------- request build
def build_url(dep: dict, *, stream: bool) -> str:
    """URL upstream in base allo stile del deployment."""
    base = (dep.get("api_base") or "").rstrip("/")
    style = style_of(dep)
    if style == RESPONSES:
        return f"{base}/responses"
    if style == MESSAGES:
        return f"{base}/messages"
    if style == GOOGLE:
        model = dep.get("model", "")
        verb = "streamGenerateContent" if stream else "generateContent"
        q = "?alt=sse" if stream else ""
        return f"{base}/models/{model}:{verb}{q}"
    if style == JEV:
        # `api_base` e' gia' il path completo (es. .../v1/systemone):
        # nessun suffisso, come per gli altri stili non lo aggiungiamo.
        return base
    if style == CONVERSATIONS:
        # Mistral: stesso URL per stream e non-stream (decide `stream` nel body).
        return f"{base}/conversations"
    return f"{base}/chat/completions"


def apply_auth(dep: dict, headers: dict[str, str]) -> dict[str, str]:
    """Adatta gli header di autenticazione allo stile del deployment."""
    style = style_of(dep)
    key = dep.get("api_key", "")
    out = dict(headers)
    if style == MESSAGES:
        out.pop("Authorization", None)
        out["x-api-key"] = key
        out.setdefault("anthropic-version", "2023-06-01")
        ws = (dep.get("workspace_id") or "").strip()
        if ws:
            out.setdefault("anthropic-workspace-id", ws)
    elif style == GOOGLE:
        out.pop("Authorization", None)
        out["x-goog-api-key"] = key
    # chat / responses / conversations: Authorization Bearer va gia' bene.
    return out


# ------------------------------------------------------------- data-url helpers
def split_data_url(url: str) -> tuple[str, str] | None:
    """'data:image/png;base64,AAAA' -> ('image/png', 'AAAA'); altrimenti None."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    try:
        head, data = url.split(",", 1)
    except ValueError:
        return None
    if ";base64" not in head:
        return None
    mime = head[len("data:"):].split(";", 1)[0] or "application/octet-stream"
    return mime, data


def _parts_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") in ("text", "input_text", "output_text"):
                    out.append(str(p.get("text") or ""))
                elif isinstance(p.get("text"), str):
                    out.append(p["text"])
        return "".join(out)
    return "" if content is None else str(content)


# ------------------------------------------------------------- usage cached
def cached_tokens_of(u: Any) -> int | None:
    """Token di prompt serviti dalla cache, da TUTTI i formati noti:
    OpenAI chat (`prompt_tokens_details.cached_tokens`), OpenAI Responses
    (`input_tokens_details.cached_tokens`), DeepSeek
    (`prompt_cache_hit_tokens`), Anthropic (`cache_read_input_tokens`) e la
    forma piatta `cached_tokens`. None = il provider non lo dichiara."""
    if not isinstance(u, dict):
        return None
    try:
        for dk in ("prompt_tokens_details", "input_tokens_details"):
            d = u.get(dk)
            if isinstance(d, dict) and d.get("cached_tokens") is not None:
                return int(d["cached_tokens"])
        for k in ("cached_tokens", "prompt_cache_hit_tokens",
                  "cache_read_input_tokens"):
            if u.get(k) is not None:
                return int(u[k])
    except (TypeError, ValueError):
        return None
    return None


def usage_add_cached(u: Any) -> bool:
    """Porta i token cached nel formato OpenAI verso il client:
    aggiunge `prompt_tokens_details.cached_tokens` a un usage che li dichiara
    solo in un formato provider. Non tocca gli altri campi ne' un valore gia'
    presente. True = usage modificato (in place)."""
    if not isinstance(u, dict):
        return False
    d = u.get("prompt_tokens_details")
    if isinstance(d, dict) and d.get("cached_tokens") is not None:
        return False
    if d is not None and not isinstance(d, dict):
        return False
    c = cached_tokens_of(u)
    if c is None:
        return False
    u["prompt_tokens_details"] = {**(d or {}), "cached_tokens": c}
    return True


def _anthropic_usage(u: dict) -> dict:
    """usage Anthropic -> OpenAI. `input_tokens` Anthropic ESCLUDE i token
    letti/scritti in cache: `prompt_tokens` OpenAI li include."""
    it = int(u.get("input_tokens") or 0)
    ot = int(u.get("output_tokens") or 0)
    cr, cc = u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens")
    pt = it + int(cr or 0) + int(cc or 0)
    usage: dict[str, Any] = {"prompt_tokens": pt, "completion_tokens": ot,
                             "total_tokens": pt + ot}
    if cr is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": int(cr)}
    if cc is not None:
        usage["cache_creation_input_tokens"] = int(cc)
    return usage


# ================================================================ RESPONSES
def _reasoning_from_body(body: dict) -> str | None:
    """Effort normalizzato dal body chat (apply_effort_policy lo ha gia'
    messo/tolto): 'low'|'medium'|'high' o None."""
    eff = str(body.get("reasoning_effort") or "").strip().lower()
    return eff if eff in ("low", "medium", "high") else None


# Budget di thinking per livello nei protocolli nativi che lo chiedono in
# token (Anthropic budget_tokens / Gemini thinkingBudget).
_THINK_BUDGET = {"low": 1024, "medium": 4096, "high": 8192}


def chat_to_responses(body: dict, dep: dict) -> dict:
    """OpenAI Chat Completions -> OpenAI Responses API (/responses)."""
    out: dict[str, Any] = {"model": dep.get("model") or body.get("model")}

    instructions: list[str] = []
    items: list[dict] = []
    for m in (body.get("messages") or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            instructions.append(_parts_to_text(m.get("content")))
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": m.get("tool_call_id") or "",
                "output": _parts_to_text(m.get("content")),
            })
        elif role == "assistant":
            if m.get("content"):
                items.append({"role": "assistant", "content": [
                    {"type": "output_text", "text": _parts_to_text(
                        m.get("content"))}]})
            for tc in (m.get("tool_calls") or []):
                fn = (tc or {}).get("function") or {}
                items.append({
                    "type": "function_call",
                    "call_id": tc.get("id") or "",
                    "name": fn.get("name") or "",
                    "arguments": fn.get("arguments") or "",
                })
        else:  # user / developer
            parts = []
            content = m.get("content")
            if isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    if p.get("type") == "image_url":
                        iu = p.get("image_url") or {}
                        url = iu.get("url") if isinstance(iu, dict) else None
                        if url:
                            parts.append({"type": "input_image",
                                          "image_url": url})
                    elif p.get("type") in ("text", "input_text"):
                        parts.append({"type": "input_text",
                                      "text": p.get("text") or ""})
            else:
                parts.append({"type": "input_text",
                              "text": _parts_to_text(content)})
            items.append({"role": role or "user", "content": parts})
    if instructions:
        out["instructions"] = "\n\n".join(t for t in instructions if t)
    out["input"] = items

    tools = []
    for t in (body.get("tools") or []):
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        tools.append({"type": "function", "name": fn["name"],
                      "description": fn.get("description") or "",
                      "parameters": fn.get("parameters") or {"type": "object",
                                                             "properties": {}}})
    if tools:
        out["tools"] = tools
        if body.get("tool_choice") is not None:
            out["tool_choice"] = body.get("tool_choice")
    mx = body.get("max_completion_tokens") or body.get("max_tokens")
    if mx:
        out["max_output_tokens"] = int(mx)
    for k_src, k_dst in (("temperature", "temperature"), ("top_p", "top_p")):
        if body.get(k_src) is not None:
            out[k_dst] = body[k_src]
    eff = _reasoning_from_body(body)
    if eff:
        # 'summary': auto -> l'upstream rimette il riepilogo del thinking
        # (item type=="reasoning") che responses_to_chat riconverte in
        # reasoning_content. Senza effort richiesto, non chiediamo nulla.
        out["reasoning"] = {"effort": eff, "summary": "auto"}
    if body.get("stream"):
        out["stream"] = True
    return out


def responses_to_chat(obj: dict, dep: dict) -> dict:
    """OpenAI Responses API -> OpenAI Chat Completion.

    Gli item `type=="reasoning"` (riepilogo del thinking, presente ANCHE
    nella risposta non-stream quando abbiamo chiesto `reasoning.summary`)
    finiscono in `message.reasoning_content`, come i provider OpenAI-compat.
    """
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict] = []
    for item in (obj.get("output") or []):
        if not isinstance(item, dict):
            continue
        it = item.get("type")
        if it == "reasoning":
            for s in (item.get("summary") or []):
                if isinstance(s, dict) and s.get("text"):
                    reasoning_parts.append(str(s["text"]))
        elif it == "message":
            for c in (item.get("content") or []):
                if isinstance(c, dict) and c.get("type") in (
                        "output_text", "text"):
                    text_parts.append(c.get("text") or "")
        elif it == "function_call":
            tool_calls.append({
                "id": item.get("call_id") or item.get("id") or "",
                "type": "function",
                "function": {"name": item.get("name") or "",
                             "arguments": item.get("arguments") or ""},
            })
    finish = "tool_calls" if tool_calls else "stop"
    if obj.get("status") == "incomplete":
        finish = "length"
    msg: dict[str, Any] = {"role": "assistant",
                           "content": "".join(text_parts) or None}
    if reasoning_parts:
        msg["reasoning_content"] = "\n\n".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
    u = obj.get("usage") or {}
    usage = None
    if u:
        it = int(u.get("input_tokens") or 0)
        ot = int(u.get("output_tokens") or 0)
        usage = {"prompt_tokens": it, "completion_tokens": ot,
                 "total_tokens": it + ot}
        _c = cached_tokens_of(u)
        if _c is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": _c}
    return _chat_obj(obj.get("id"), obj.get("model") or dep.get("model"),
                     obj.get("created_at") or _now(), msg, finish, usage)


# ================================================================ MESSAGES
# PROMPT CACHING Anthropic: senza un marcatore `cache_control` Anthropic non
# mette in cache NULLA. (a) Quello del client (su parti di contenuto, messaggi
# o tool, forma OpenRouter/LiteLLM) viene inoltrato; (b) se il client non ne
# manda, il gateway ne mette UNO sull'ultimo blocco stabile (system, altrimenti
# l'ultimo tool) e solo verso deployment Anthropic. Massimo 4 breakpoint.
_CACHE_BREAKPOINTS_MAX = 4
_CACHE_EPHEMERAL = {"type": "ephemeral"}


def _cache_control_of(obj: Any) -> dict | None:
    cc = obj.get("cache_control") if isinstance(obj, dict) else None
    return dict(cc) if isinstance(cc, dict) and cc.get("type") else None


def _last_cache_control(m: dict) -> dict | None:
    """`cache_control` del messaggio, altrimenti l'ultimo delle sue parti."""
    cc = _cache_control_of(m)
    if cc is None and isinstance(m.get("content"), list):
        for p in m["content"]:
            cc = _cache_control_of(p) or cc
    return cc


def _mark_last_block(blocks: Any, cc: dict | None) -> bool:
    """Mette `cache_control` sull'ultimo blocco (mai su un testo vuoto:
    Anthropic lo rifiuta). True = marcato."""
    if not cc or not isinstance(blocks, list) or not blocks:
        return False
    b = blocks[-1]
    if not isinstance(b, dict) or (b.get("type") == "text"
                                   and not b.get("text")):
        return False
    b.setdefault("cache_control", cc)
    return True


def _is_anthropic_dep(dep: dict) -> bool:
    """Anthropic vero: HOST `anthropic.com`/`*.anthropic.com` oppure modello
    `claude*`. "anthropic" nel solo PERCORSO (endpoint compatibili di terzi:
    `api.z.ai/api/anthropic`, `api.moonshot.ai/anthropic`) non basta."""
    base = str(dep.get("api_base") or "").strip().lower()
    try:
        host = urllib.parse.urlsplit(
            base if "//" in base else "//" + base).hostname or ""
    except ValueError:
        host = ""
    return (host == "anthropic.com" or host.endswith(".anthropic.com")
            or "claude" in str(dep.get("model") or "").lower())


def _system_blocks(units: list[tuple[str, dict | None]]) -> list[dict]:
    """Unita' (testo, cache_control) -> blocchi `system`: il testo si
    accumula fino a un breakpoint, cosi' la concatenazione resta identica."""
    blocks: list[dict] = []
    acc = ""
    for text, cc in units:
        acc += text
        if cc and acc.strip():
            blocks.append({"type": "text", "text": acc, "cache_control": cc})
            acc = ""
    if acc:
        blocks.append({"type": "text", "text": acc})
    return blocks


def _cap_cache_breakpoints(out: dict) -> None:
    """Anthropic accetta al massimo 4 `cache_control`: restano gli ULTIMI
    (coprono il prefisso piu' lungo), gli altri vengono tolti."""
    holders: list[dict] = [t for t in (out.get("tools") or [])
                           if "cache_control" in t]
    if isinstance(out.get("system"), list):
        holders += [b for b in out["system"] if "cache_control" in b]
    for m in out.get("messages") or []:
        if isinstance(m.get("content"), list):
            holders += [b for b in m["content"]
                        if isinstance(b, dict) and "cache_control" in b]
    for h in holders[:max(0, len(holders) - _CACHE_BREAKPOINTS_MAX)]:
        h.pop("cache_control", None)


def _anthropic_tool_content(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        blocks = []
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "image_url":
                iu = p.get("image_url") or {}
                url = iu.get("url") if isinstance(iu, dict) else None
                sp = split_data_url(url or "")
                if sp:
                    blocks.append({"type": "image", "source": {
                        "type": "base64", "media_type": sp[0], "data": sp[1]}})
                    _mark_last_block(blocks, _cache_control_of(p))
                elif url:
                    blocks.append({"type": "image", "source": {
                        "type": "url", "url": url}})
                    _mark_last_block(blocks, _cache_control_of(p))
            elif p.get("type") in ("text", "input_text"):
                blocks.append({"type": "text", "text": p.get("text") or ""})
                _mark_last_block(blocks, _cache_control_of(p))
        return blocks
    return _parts_to_text(content)


# Modelli Claude 5.x: rifiutano temperature/top_p/top_k (400) e il thinking
# "enabled" con budget; accettano solo "adaptive" + output_config.effort.
_ADAPTIVE_ONLY_RE = re.compile(r"claude-(?:sonnet|opus|haiku|fable)-5(?!\d)")


def _is_adaptive_only(dep: dict) -> bool:
    return bool(_ADAPTIVE_ONLY_RE.search(str(dep.get("model") or "").lower()))


def chat_to_messages(body: dict, dep: dict) -> dict:
    """OpenAI Chat Completions -> Anthropic Messages (/messages)."""
    out: dict[str, Any] = {"model": dep.get("model") or body.get("model")}
    system_parts: list[str] = []
    system_units: list[tuple[str, dict | None]] = []
    client_cc = False        # il client ha messo almeno un cache_control
    msgs: list[dict] = []
    for m in (body.get("messages") or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            _st = _parts_to_text(m.get("content"))
            system_parts.append(_st)
            if _st:
                _sep = "\n\n" if any(u[0] for u in system_units) else ""
                if isinstance(m.get("content"), list) and any(
                        _cache_control_of(p) for p in m["content"]):
                    _units = [(_parts_to_text([p]), _cache_control_of(p))
                              for p in m["content"]]
                    if _cache_control_of(m):
                        _units.append(("", _cache_control_of(m)))
                else:
                    _units = [(_st, _cache_control_of(m))]
                _units[0] = (_sep + _units[0][0], _units[0][1])
                system_units.extend(_units)
                client_cc = client_cc or any(u[1] for u in _units)
            continue
        if role == "tool":
            msgs.append({"role": "user", "content": [{
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id") or "",
                "content": _parts_to_text(m.get("content"))}]})
            client_cc = _mark_last_block(
                msgs[-1]["content"], _last_cache_control(m)) or client_cc
            continue
        if role == "assistant":
            blocks: list[dict] = []
            if m.get("content"):
                blocks.append({"type": "text",
                               "text": _parts_to_text(m.get("content"))})
            for tc in (m.get("tool_calls") or []):
                fn = (tc or {}).get("function") or {}
                args = fn.get("arguments") or ""
                try:
                    inp = json.loads(args) if isinstance(args, str) else args
                except Exception:
                    inp = {}
                blocks.append({"type": "tool_use", "id": tc.get("id") or "",
                               "name": fn.get("name") or "", "input": inp})
            client_cc = _mark_last_block(
                blocks, _last_cache_control(m)) or client_cc
            msgs.append({"role": "assistant", "content": blocks or [
                {"type": "text", "text": ""}]})
            continue
        # user
        _uc = _anthropic_tool_content(m.get("content"))
        _ucc = _cache_control_of(m)
        if _ucc and isinstance(_uc, str) and _uc:
            _uc = [{"type": "text", "text": _uc}]
        if isinstance(_uc, list):
            _mark_last_block(_uc, _ucc)
            client_cc = client_cc or any("cache_control" in b for b in _uc)
        msgs.append({"role": "user", "content": _uc})
    if system_parts:
        out["system"] = "\n\n".join(s for s in system_parts if s)
        if any(u[1] for u in system_units):
            out["system"] = _system_blocks(system_units)
    out["messages"] = _merge_consecutive(msgs)
    tools = []
    for t in (body.get("tools") or []):
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        tools.append({"name": fn["name"],
                      "description": fn.get("description") or "",
                      "input_schema": fn.get("parameters") or {
                          "type": "object", "properties": {}}})
        _tcc = _cache_control_of(t) or _cache_control_of(fn)
        if _tcc:
            tools[-1]["cache_control"] = _tcc
            client_cc = True
    if tools:
        out["tools"] = tools
    if client_cc:
        _cap_cache_breakpoints(out)
    elif _is_anthropic_dep(dep):
        # Nessun marcatore dal client: UNO automatico sull'ultimo blocco
        # stabile. `system` segue i tool nel prefisso Anthropic, quindi un
        # breakpoint li' copre anche i tool.
        if out.get("system"):
            out["system"] = [{"type": "text", "text": out["system"],
                              "cache_control": dict(_CACHE_EPHEMERAL)}]
        elif tools:
            tools[-1]["cache_control"] = dict(_CACHE_EPHEMERAL)
    if tools:
        tc = body.get("tool_choice")
        if tc == "auto" or tc is None:
            pass
        elif tc == "required":
            out["tool_choice"] = {"type": "any"}
        elif tc == "none":
            pass
        elif isinstance(tc, dict):
            out["tool_choice"] = {"type": "tool",
                                  "name": (tc.get("function") or {}).get(
                                      "name") or tc.get("name")}
    out["max_tokens"] = int(body.get("max_completion_tokens")
                            or body.get("max_tokens") or 4096)
    eff = _reasoning_from_body(body)
    adaptive_only = _is_adaptive_only(dep)
    if eff and adaptive_only:
        out["thinking"] = {"type": "adaptive"}
        out["output_config"] = {"effort": eff}
    elif eff and out["max_tokens"] > 1024:
        # Anthropic con thinking attivo RIFIUTA temperature/top_p != 1:
        # l'effort (scelta esplicita del client) vince e non li copiamo;
        # il budget deve restare STRETTO sotto max_tokens.
        budget = min(_THINK_BUDGET.get(eff, 4096), out["max_tokens"] - 1)
        out["thinking"] = {"type": "enabled", "budget_tokens": max(1024, budget)}
    if not adaptive_only and "thinking" not in out:
        if body.get("temperature") is not None:
            out["temperature"] = body["temperature"]
        if body.get("top_p") is not None:
            out["top_p"] = body["top_p"]
    stop = body.get("stop")
    if isinstance(stop, str):
        out["stop_sequences"] = [stop]
    elif isinstance(stop, list):
        out["stop_sequences"] = stop
    if body.get("stream"):
        out["stream"] = True
    return out


def _merge_consecutive(msgs: list[dict]) -> list[dict]:
    """Anthropic pretende turni alternati: fonde user/user consecutivi."""
    out: list[dict] = []
    for m in msgs:
        if out and out[-1]["role"] == m["role"] == "user":
            prev = out[-1]["content"]
            cur = m["content"]
            pc = prev if isinstance(prev, list) else [
                {"type": "text", "text": str(prev)}]
            cc = cur if isinstance(cur, list) else [
                {"type": "text", "text": str(cur)}]
            out[-1] = {"role": "user", "content": list(pc) + list(cc)}
        else:
            out.append(m)
    return out


def messages_to_chat(obj: dict, dep: dict) -> dict:
    """Anthropic Messages -> OpenAI Chat Completion."""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict] = []
    for b in (obj.get("content") or []):
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            text_parts.append(b.get("text") or "")
        elif b.get("type") == "thinking":
            # Anthropic: il blocco thinking (o redacted_thinking) diventa
            # reasoning_content OpenAI-compat per il client.
            th = b.get("thinking") or b.get("text")
            if th:
                reasoning_parts.append(str(th))
        elif b.get("type") == "tool_use":
            tool_calls.append({
                "id": b.get("id") or "",
                "type": "function",
                "function": {"name": b.get("name") or "",
                             "arguments": json.dumps(b.get("input") or {},
                                                     ensure_ascii=False)},
            })
    sr = obj.get("stop_reason")
    finish = {"tool_use": "tool_calls", "max_tokens": "length",
              "end_turn": "stop", "stop_sequence": "stop"}.get(sr, "stop")
    msg: dict[str, Any] = {"role": "assistant",
                           "content": "".join(text_parts) or None}
    if reasoning_parts:
        msg["reasoning_content"] = "\n\n".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
    u = obj.get("usage") or {}
    usage = None
    if u:
        usage = _anthropic_usage(u)
    return _chat_obj(obj.get("id"), obj.get("model") or dep.get("model"),
                     _now(), msg, finish, usage)


# ================================================================ GOOGLE
def chat_to_gemini(body: dict, dep: dict) -> dict:
    """OpenAI Chat Completions -> Google Generative Language generateContent."""
    out: dict[str, Any] = {}
    sys_parts: list[str] = []
    contents: list[dict] = []
    for m in (body.get("messages") or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system":
            sys_parts.append(_parts_to_text(m.get("content")))
            continue
        if role == "tool":
            contents.append({"role": "user", "parts": [{
                "functionResponse": {
                    "name": m.get("name") or m.get("tool_call_id") or "",
                    "response": _tool_response_obj(m.get("content"))}}]})
            continue
        if role == "assistant":
            parts: list[dict] = []
            if m.get("content"):
                parts.append({"text": _parts_to_text(m.get("content"))})
            for tc in (m.get("tool_calls") or []):
                fn = (tc or {}).get("function") or {}
                args = fn.get("arguments") or ""
                try:
                    a = json.loads(args) if isinstance(args, str) else args
                except Exception:
                    a = {}
                parts.append({"functionCall": {"name": fn.get("name") or "",
                                               "args": a}})
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            continue
        # user
        parts = []
        content = m.get("content")
        if isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    continue
                if p.get("type") == "image_url":
                    iu = p.get("image_url") or {}
                    url = iu.get("url") if isinstance(iu, dict) else None
                    sp = split_data_url(url or "")
                    if sp:
                        parts.append({"inlineData": {"mimeType": sp[0],
                                                     "data": sp[1]}})
                elif p.get("type") in ("text", "input_text"):
                    parts.append({"text": p.get("text") or ""})
        else:
            parts.append({"text": _parts_to_text(content)})
        contents.append({"role": "user", "parts": parts})
    if sys_parts:
        out["systemInstruction"] = {"parts": [
            {"text": "\n\n".join(s for s in sys_parts if s)}]}
    out["contents"] = contents
    decls = []
    for t in (body.get("tools") or []):
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        decls.append({"name": fn["name"],
                      "description": fn.get("description") or "",
                      "parameters": fn.get("parameters") or {
                          "type": "object", "properties": {}}})
    if decls:
        out["tools"] = [{"functionDeclarations": decls}]
    gen: dict[str, Any] = {}
    mx = body.get("max_completion_tokens") or body.get("max_tokens")
    if mx:
        gen["maxOutputTokens"] = int(mx)
    if body.get("temperature") is not None:
        gen["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        gen["topP"] = body["top_p"]
    stop = body.get("stop")
    if isinstance(stop, str):
        gen["stopSequences"] = [stop]
    elif isinstance(stop, list):
        gen["stopSequences"] = stop
    eff = _reasoning_from_body(body)
    if eff:
        # Gemini: includeThoughts chiede il riepilogo dei thinking (parts con
        # thought:true) che gemini_to_chat converte in reasoning_content.
        # thinkingBudget DEVE stare STRETTO sotto maxOutputTokens, altrimenti
        # Google risponde 400 INVALID_ARGUMENT per l'INTERA chiamata (stesso
        # vincolo che chat_to_anthropic applica piu' sopra). Il clamp di
        # contesto del gateway (forwarder.clamp_max_tokens) porta spesso
        # maxOutputTokens sotto il budget assoluto del livello. Se non c'e'
        # spazio per il thinking si omette il config (risposta senza thinking)
        # invece di far fallire la richiesta.
        budget = _THINK_BUDGET.get(eff, 4096)
        _mx_out = gen.get("maxOutputTokens")
        if _mx_out is not None:
            budget = min(budget, int(_mx_out) - 1)
        if budget > 0:
            gen["thinkingConfig"] = {"includeThoughts": True,
                                     "thinkingBudget": budget}
    if gen:
        out["generationConfig"] = gen
    return out


def _tool_response_obj(content: Any) -> dict:
    if isinstance(content, (dict, list)):
        return {"result": content}
    return {"result": _parts_to_text(content)}


def gemini_to_chat(obj: dict, dep: dict) -> dict:
    """Google generateContent -> OpenAI Chat Completion."""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict] = []
    finish = "stop"
    cands = obj.get("candidates") or []
    if cands:
        c0 = cands[0] or {}
        fr = c0.get("finishReason")
        finish = {"STOP": "stop", "MAX_TOKENS": "length",
                  "SAFETY": "content_filter", "RECITATION": "content_filter",
                  "TOOL_CALLS": "tool_calls"}.get(fr, "stop")
        for p in ((c0.get("content") or {}).get("parts") or []):
            if not isinstance(p, dict):
                continue
            if "text" in p and p.get("text"):
                if p.get("thought"):
                    reasoning_parts.append(p["text"])
                else:
                    text_parts.append(p["text"])
            fc = p.get("functionCall")
            if isinstance(fc, dict):
                tool_calls.append({
                    "id": _new_id("call"),
                    "type": "function",
                    "function": {"name": fc.get("name") or "",
                                 "arguments": json.dumps(
                                     fc.get("args") or {},
                                     ensure_ascii=False)}})
    if tool_calls:
        finish = "tool_calls"
    msg: dict[str, Any] = {"role": "assistant",
                           "content": "".join(text_parts) or None}
    if reasoning_parts:
        msg["reasoning_content"] = "\n\n".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
    um = obj.get("usageMetadata") or {}
    usage = None
    if um:
        it = int(um.get("promptTokenCount") or 0)
        ot = int(um.get("candidatesTokenCount") or 0)
        usage = {"prompt_tokens": it, "completion_tokens": ot,
                 "total_tokens": int(um.get("totalTokenCount") or (it + ot))}
    return _chat_obj(obj.get("responseId"), obj.get("modelVersion")
                     or dep.get("model"), _now(), msg, finish, usage)


# ================================================================ CONVERSATIONS
# Nome funzione accettato da Mistral (400 code 3290 altrimenti): "a-z, A-Z,
# 0-9, underscores, dashes, and non consecutive dots, max length 256".
_CONV_NAME_OK = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_CONV_TC_MARK = "[TOOL_CALLS]"


def _conv_name_map(body: dict | None) -> dict[str, str]:
    """{nome client -> nome inviato} SOLO per i nomi che Mistral rifiuta.
    Deterministica (stessi tools/history -> stessa mappa): la risposta la
    ricalcola dalla stessa richiesta e la inverte."""
    names: list[str] = []
    for t in ((body or {}).get("tools") or []):
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            names.append(fn["name"])
    for m in ((body or {}).get("messages") or []):
        for tc in ((m.get("tool_calls") or []) if isinstance(m, dict)
                   else []):
            fn = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(fn, dict) and isinstance(fn.get("name"), str):
                names.append(fn["name"])
    taken = {n for n in names
             if len(n) <= 256 and _CONV_NAME_OK.fullmatch(n)}
    out: dict[str, str] = {}
    for n in names:
        if n in taken or n in out:
            continue
        s = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9_.-]", "_", n))
        s = s[:250].strip(".") or "fn"
        base, k = s, 1
        while s in taken:
            k += 1
            s = "%s_%d" % (base, k)
        taken.add(s)
        out[n] = s
    return out


def _forced_tool_name(tc: Any, tools: Any) -> str | None:
    """Nome della funzione che il client vuole FORZARE (Mistral accetta solo
    auto/none/required): oggetto OpenAI, {"type":"function","name"},
    {"name"} o stringa uguale a un tool dichiarato. None se non dichiarata."""
    name = None
    if isinstance(tc, dict):
        fn = tc.get("function")
        name = fn.get("name") if isinstance(fn, dict) else tc.get("name")
    elif isinstance(tc, str) and tc not in ("auto", "none", "required",
                                            "any"):
        name = tc
    if not isinstance(name, str) or not name:
        return None
    for t in (tools or []):
        fn = t.get("function") if isinstance(t, dict) else None
        if (isinstance(fn, dict) and t.get("type") == "function"
                and fn.get("name") == name):
            return name
    return None


def _conv_req_ctx(req: dict | None, dep: dict) -> dict:
    """Contesto della RICHIESTA che serve a tradurre la risposta: nomi da
    ripristinare, parallel_tool_calls=false, max_tokens (troncamento: Mistral
    non lo segnala), prefisso di prefill (Mistral lo ripete in testa)."""
    req = req if isinstance(req, dict) else {}
    rev = {v: k for k, v in _conv_name_map(req).items()}
    prefix = ""
    msgs = [m for m in (req.get("messages") or []) if isinstance(m, dict)]
    if msgs and msgs[-1].get("role") == "assistant":
        last = (chat_to_conversations(req, dep).get("inputs") or [{}])[-1]
        if last.get("prefix"):
            prefix = last.get("content") or ""
    try:
        mx = int(req.get("max_completion_tokens") or req.get("max_tokens")
                 or 0)
    except (TypeError, ValueError):
        mx = 0
    return {"rev": rev, "single": req.get("parallel_tool_calls") is False,
            "max_tokens": mx, "prefix": prefix}


def _conv_finish(ctx: dict, usage: dict | None, has_tools: bool) -> str:
    if (ctx.get("max_tokens") and usage
            and usage.get("completion_tokens", 0) >= ctx["max_tokens"]):
        return "length"
    return "tool_calls" if has_tools else "stop"


def _mistral_text_calls(text: str):
    """Tool call NATIVE Mistral rese come TESTO: `[TOOL_CALLS][{"name":..,
    "arguments":..}, ...]` (tokenizer v3) o `[TOOL_CALLS]nome[ARGS]{..}` /
    `[TOOL_CALLS]nome[CALL_ID]id[ARGS]{..}` (v11+), anche ripetute.
    -> (testo prima del marker, [(id|None, nome, arguments)]) o None se il
    parse non e' completo (il testo resta com'e')."""
    i = text.find(_CONV_TC_MARK) if isinstance(text, str) else -1
    if i < 0:
        return None
    dec = json.JSONDecoder()
    rest = text[i + len(_CONV_TC_MARK):]
    calls: list[tuple] = []
    while True:
        rest = rest.lstrip()
        if not rest:
            break
        if rest.startswith(_CONV_TC_MARK):
            rest = rest[len(_CONV_TC_MARK):]
            continue
        if rest[0] in "[{":
            try:
                obj, end = dec.raw_decode(rest)
            except ValueError:
                return None
            for it in (obj if isinstance(obj, list) else [obj]):
                if not (isinstance(it, dict) and isinstance(it.get("name"), str)
                        and it["name"]):
                    return None
                args = it.get("arguments", it.get("parameters", {}))
                calls.append((it.get("id"), it["name"], args))
            rest = rest[end:]
            continue
        m = re.match(r"([A-Za-z0-9_.\-]+)(?:\[CALL_ID\]([A-Za-z0-9_\-]+))?"
                     r"\[ARGS\]\s*", rest)
        if not m:
            return None
        try:
            args, end = dec.raw_decode(rest[m.end():])
        except ValueError:
            return None
        calls.append((m.group(2), m.group(1), args))
        rest = rest[m.end() + end:]
    return (text[:i], calls) if calls else None


def chat_to_conversations(body: dict, dep: dict) -> dict:
    """OpenAI Chat Completions -> Mistral Conversations (/conversations).

    WHITELIST: il body contiene SOLO model, inputs, instructions (se c'e'
    almeno un system/developer), stream, store (sempre False: Mistral di
    default salva ogni conversazione lato server), tools e completion_args
    (solo se non vuoti). Mistral rifiuta con 422 `extra_forbidden` ogni altro
    campo top-level: stream_options, n, logprobs, ... non vengono inoltrati.
    - system/developer -> `instructions` (piu' messaggi uniti con "\\n\\n");
    - user/assistant -> `inputs` con content STRINGA (blocchi testo
      concatenati; immagini/audio scartati: non supportati qui);
    - `tools` OpenAI (solo type function) inoltrati (vedi sotto);
    - assistant.tool_calls -> entry `function.call` (dopo l'eventuale testo
      dello stesso turno; arguments STRINGA JSON); messaggi `tool` -> entry
      `function.result`. Le entry non hanno id/created_at/object (422). Un
      `tool` orfano (nessun function.call precedente con lo stesso id) diventa
      un turno user testuale: Mistral rifiuterebbe il function.result;
    - completion_args: temperature, max_tokens (o max_completion_tokens),
      top_p, stop (stringa -> lista), response_format, tool_choice
      ("auto"/"none"; "required" solo con tools; vedi sotto),
      presence_penalty, random_seed (da `seed`);
    - messaggi a testo vuoto scartati; ruoli consecutivi uguali fusi (mai con
      le entry function.*).

    NORMALIZZAZIONE DIFENSIVA (vincoli REALI di Mistral, 400/422 altrimenti):
    - ogni function.call deve avere il suo function.result SUBITO dopo (prima
      di qualsiasi messaggio): le call rimaste senza risultato ricevono un
      result sintetico vuoto; un result arrivato dopo un messaggio (o per un
      id sconosciuto) e' orfano -> turno user testuale (nulla si perde);
    - tool_call_id vuoto/assente o duplicato -> id sintetico stabile
      (posizionale), i result abbinati in ordine (FIFO per id);
    - nomi funzione fuori da [A-Za-z0-9_-] (+ punti singoli, max 256) ->
      sanitizzazione deterministica e REVERSIBILE (`_conv_name_map`), anche
      nella history; ripristinati nella risposta;
    - tool senza `parameters` -> schema oggetto vuoto; tool non-function
      (web_search & co. sarebbero ESEGUITI lato Mistral) scartati;
    - tool_choice "any" -> "required"; forzare una funzione (oggetto OpenAI
      / {"name"} / nome stringa) -> emulato: tools ristretti a quella sola
      funzione + "required";
    - ultimo input assistant testuale (prefill) -> `prefix: true` (Mistral
      lo esige; l'eco del prefisso viene tolto dalla risposta).
    """
    instructions: list[str] = []
    inputs: list[dict] = []
    nmap = _conv_name_map(body)
    pending: list[list[str]] = []        # [id client, id inviato] aperte
    used_ids: set[str] = set()
    n_calls = 0
    prefill = False                      # ultimo messaggio = assistant testuale

    def _close_pending():
        # Mistral: "Not the same number of function calls and responses"
        # -> result sintetico vuoto per ogni call rimasta aperta.
        for _orig, sent in pending:
            inputs.append({"type": "function.result",
                           "tool_call_id": sent, "result": ""})
        pending.clear()

    for m in (body.get("messages") or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        text = _parts_to_text(content)
        prefill = role == "assistant" and bool(text)
        if role in ("system", "developer"):
            if text:
                instructions.append(text)
            continue
        if role == "tool":
            tcid = str(m.get("tool_call_id") or "")
            hit = next((p for p in pending if p[0] == tcid), None)
            if hit is None and not tcid and pending:
                hit = pending[0]
            if hit is not None:
                pending.remove(hit)
                if isinstance(content, list) and all(
                        isinstance(p, dict) and p.get("type") == "text"
                        for p in content):
                    res = _parts_to_text(content)
                elif isinstance(content, (dict, list)):
                    res = json.dumps(content, ensure_ascii=False)
                else:
                    res = "" if content is None else str(content)
                inputs.append({"type": "function.result",
                               "tool_call_id": hit[1], "result": res})
                continue
            role = "user"
            text = "[tool result %s]\n%s" % (tcid, text)
        calls = []
        opened: list[list[str]] = []
        if role == "assistant":
            for tc in (m.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                if args is None:
                    args = "{}"
                elif not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                tcid = str(tc.get("id") or "")
                n_calls += 1
                sent = tcid
                if not sent or sent in used_ids:
                    sent = "gwcall%d" % n_calls
                    while sent in used_ids:
                        sent += "x"
                used_ids.add(sent)
                name = str(fn.get("name") or "")
                calls.append({"type": "function.call", "tool_call_id": sent,
                              "name": nmap.get(name, name),
                              "arguments": args})
                opened.append([tcid, sent])
        elif role != "user":
            role = "user"
        if text or calls:
            _close_pending()
        if text:
            if inputs and inputs[-1].get("role") == role:
                inputs[-1]["content"] += "\n\n" + text
            else:
                inputs.append({"role": role, "content": text})
        inputs.extend(calls)
        pending.extend(opened)
    _close_pending()
    if inputs and inputs[-1].get("role") == "assistant":
        # "Expected last role User or Tool (or Assistant with prefix True)"
        if prefill:
            inputs[-1]["prefix"] = True
        else:
            # l'ULTIMO messaggio sorgente non ha prodotto input (solo
            # immagine/audio, vuoto, `system` in coda): l'assistant in coda
            # e' vecchio, NON un prefill -> segnaposto user.
            inputs.append({"role": "user",
                           "content": "[contenuto non testuale omesso]"})
    out: dict[str, Any] = {"model": dep.get("model") or body.get("model"),
                           "inputs": inputs}
    if instructions:
        out["instructions"] = "\n\n".join(instructions)
    out["stream"] = bool(body.get("stream"))
    out["store"] = False
    tools = []
    for t in (body.get("tools") or []):
        if not isinstance(t, dict) or t.get("type") != "function":
            continue
        fn = t.get("function")
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        fn = dict(fn)
        fn["name"] = nmap.get(fn["name"], fn["name"])
        if not isinstance(fn.get("parameters"), dict):
            fn["parameters"] = {"type": "object", "properties": {}}
        tools.append({**t, "function": fn})
    forced = _forced_tool_name(body.get("tool_choice"), body.get("tools"))
    if forced is not None:
        sent = nmap.get(forced, forced)
        tools = [t for t in tools if t["function"]["name"] == sent]
    if tools:
        out["tools"] = tools
    ca: dict[str, Any] = {}
    for k in ("temperature", "top_p", "response_format", "presence_penalty"):
        if body.get(k) is not None:
            ca[k] = body[k]
    mx = body.get("max_completion_tokens") or body.get("max_tokens")
    if mx:
        ca["max_tokens"] = int(mx)
    stop = body.get("stop")
    if isinstance(stop, str):
        ca["stop"] = [stop]
    elif isinstance(stop, list):
        ca["stop"] = stop
    tc = body.get("tool_choice")
    if tc == "any" or forced is not None:
        tc = "required"
    if tc in ("auto", "none") or (tc == "required" and tools):
        ca["tool_choice"] = tc
    if body.get("seed") is not None:
        ca["random_seed"] = body["seed"]
    if ca:
        out["completion_args"] = ca
    return out


def _conv_content(content: Any) -> tuple[str, str]:
    """Content Mistral (stringa, chunk o lista di chunk) -> (testo, thinking).
    I chunk `thinking` (modelli magistral) diventano reasoning_content."""
    if isinstance(content, str):
        return content, ""
    if isinstance(content, dict):
        content = [content]
    text: list[str] = []
    think: list[str] = []
    for c in (content if isinstance(content, list) else []):
        if not isinstance(c, dict):
            continue
        if c.get("type") == "thinking":
            th = c.get("thinking")
            think.append(th if isinstance(th, str) else _parts_to_text(th))
        elif isinstance(c.get("text"), str):
            text.append(c["text"])
    return "".join(text), "".join(think)


def _conv_tool_call(ctx: dict, tcid: Any, name: Any, args: Any,
                    n: int) -> dict:
    if not isinstance(args, str):
        args = json.dumps(args if args is not None else {},
                          ensure_ascii=False)
    name = str(name or "")
    return {"id": str(tcid or "") or "%s_%d" % (_new_id("call"), n),
            "type": "function",
            "function": {"name": ctx["rev"].get(name, name),
                         "arguments": args}}


def conversations_to_chat(obj: dict, dep: dict,
                          req: dict | None = None) -> dict:
    """Mistral Conversations (`conversation.response`) -> Chat Completion.
    Outputs vuoti / senza `message.output` -> content None, niente crash.
    Entry `function.call` -> message.tool_calls (ordine degli outputs) e
    finish_reason "tool_calls". Con la richiesta `req`: nomi sanitizzati
    ripristinati, parallel_tool_calls=false (tiene la prima call), eco del
    prefill tolto, "length" se completion_tokens >= max_tokens; tool call
    testuali native `[TOOL_CALLS]...` convertite in tool_calls."""
    ctx = _conv_req_ctx(req, dep)
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict] = []
    model = None
    for o in (obj.get("outputs") or []):
        if not isinstance(o, dict):
            continue
        if o.get("type") == "function.call":
            model = model or o.get("model")
            tool_calls.append(_conv_tool_call(
                ctx, o.get("tool_call_id") or o.get("id"), o.get("name"),
                o.get("arguments"), len(tool_calls)))
            continue
        if o.get("type") != "message.output":
            continue
        model = model or o.get("model")
        t, th = _conv_content(o.get("content"))
        if t:
            text_parts.append(t)
        if th:
            reasoning_parts.append(th)
    text = "".join(text_parts)
    if ctx["prefix"] and text.startswith(ctx["prefix"]):
        text = text[len(ctx["prefix"]):]
    parsed = _mistral_text_calls(text)
    if parsed:
        text = parsed[0].rstrip()
        for tcid, name, args in parsed[1]:
            tool_calls.append(_conv_tool_call(ctx, tcid, name, args,
                                              len(tool_calls)))
    if ctx["single"]:
        tool_calls = tool_calls[:1]
    msg: dict[str, Any] = {"role": "assistant", "content": text or None}
    if reasoning_parts:
        msg["reasoning_content"] = "\n\n".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
    usage = _conv_usage(obj.get("usage"))
    return _chat_obj(None, model or dep.get("model"), _now(), msg,
                     _conv_finish(ctx, usage, bool(tool_calls)), usage)


def _conv_usage(u: Any) -> dict | None:
    if not isinstance(u, dict) or not u:
        return None
    it = int(u.get("prompt_tokens") or 0)
    ot = int(u.get("completion_tokens") or 0)
    return {"prompt_tokens": it, "completion_tokens": ot,
            "total_tokens": int(u.get("total_tokens") or (it + ot))}


# ================================================================ dispatcher
def _chat_obj(cid, model, created, message, finish, usage) -> dict:
    return {
        "id": cid or _new_id("chatcmpl"),
        "object": "chat.completion",
        "created": created,
        "model": model or "",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage,
    }


def translate_request(style: str, body: dict, dep: dict) -> dict:
    style = normalize_style(style)
    if style == RESPONSES:
        return chat_to_responses(body, dep)
    if style == MESSAGES:
        return chat_to_messages(body, dep)
    if style == GOOGLE:
        return chat_to_gemini(body, dep)
    if style == CONVERSATIONS:
        return chat_to_conversations(body, dep)
    # chat e jev: nessuna traduzione. Jev (SystemOne) riceve il body nativo
    # `{state, questions}` gia' pronto: il passthrough e' intenzionale.
    return body


def translate_response(style: str, obj: dict, dep: dict,
                       req: dict | None = None) -> dict:
    """`req` (body Chat Completions inviato) serve solo a `conversations`."""
    style = normalize_style(style)
    if style == RESPONSES:
        return responses_to_chat(obj, dep)
    if style == MESSAGES:
        return messages_to_chat(obj, dep)
    if style == GOOGLE:
        return gemini_to_chat(obj, dep)
    if style == CONVERSATIONS:
        return conversations_to_chat(obj, dep, req)
    # chat e jev: la risposta nativa `{model, answers, usage}` passa intatta.
    return obj


def chat_obj_to_sse(obj: dict) -> list[bytes]:
    """Adatta una chat.completion JSON a chunk SSE OpenAI (per upstream che
    ignorano stream:true)."""
    base = {"id": obj.get("id") or _new_id("chatcmpl"),
            "object": "chat.completion.chunk",
            "created": obj.get("created") or _now(),
            "model": obj.get("model") or ""}
    choice = (obj.get("choices") or [{}])[0] or {}
    msg = choice.get("message") or {}
    tool_calls = msg.get("tool_calls")
    content = msg.get("content")
    d0: dict[str, Any] = {"role": "assistant"}
    if tool_calls:
        d0["tool_calls"] = tool_calls
    out = [_sse({**base, "choices": [{"index": 0, "delta": d0,
                                      "finish_reason": None}]})]
    rc = msg.get("reasoning_content")
    if isinstance(rc, str) and rc:
        out.append(_sse({**base, "choices": [{"index": 0,
                       "delta": {"reasoning_content": rc},
                       "finish_reason": None}]}))
    if content:
        out.append(_sse({**base, "choices": [{"index": 0,
                       "delta": {"content": content},
                       "finish_reason": None}]}))
    fr = choice.get("finish_reason") or "stop"
    out.append(_sse({**base, "choices": [{"index": 0, "delta": {},
                                          "finish_reason": fr}]}))
    if isinstance(obj.get("usage"), dict):
        out.append(_sse({**base, "choices": [], "usage": obj["usage"]}))
    out.append(b"data: [DONE]\n\n")
    return out


def _sse_objs_from_chunk(chunk) -> list[dict]:
    """Estrae gli oggetti JSON da un chunk SSE (anche multi-riga). Accetta
    bytes/str (righe `data:`) oppure direttamente un dict."""
    if isinstance(chunk, dict):
        return [chunk]
    if isinstance(chunk, str):
        chunk = chunk.encode()
    if not isinstance(chunk, (bytes, bytearray)):
        return []
    objs: list[dict] = []
    for line in bytes(chunk).split(b"\n"):
        s = line.strip()
        if not s.startswith(b"data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            o = json.loads(payload)
        except Exception:
            continue
        if isinstance(o, dict):
            objs.append(o)
    return objs


def _merge_tool_call(acc: dict, tc: dict) -> None:
    """Accorpa un delta tool_call nello slot per indice (nome una volta,
    arguments concatenati, come fa OpenAI in streaming)."""
    if not isinstance(tc, dict):
        return
    idx = tc.get("index")
    if not isinstance(idx, int):
        idx = len(acc)
    slot = acc.get(idx)
    if slot is None:
        slot = {"id": tc.get("id") or "",
                "type": tc.get("type") or "function",
                "function": {"name": "", "arguments": ""}}
        acc[idx] = slot
    if tc.get("id"):
        slot["id"] = tc["id"]
    if tc.get("type"):
        slot["type"] = tc["type"]
    fn = tc.get("function") or {}
    if isinstance(fn, dict):
        nm = fn.get("name")
        if isinstance(nm, str) and nm:
            cur = slot["function"]["name"]
            if not cur:
                slot["function"]["name"] = nm
            elif not cur.endswith(nm) and nm != cur:
                slot["function"]["name"] += nm
        args = fn.get("arguments")
        if isinstance(args, str):
            slot["function"]["arguments"] += args


def sse_to_chat_obj(chunks) -> dict:
    """Inverso di `chat_obj_to_sse`: assembla chunk SSE OpenAI Chat in una
    singola `chat.completion` JSON.

    `chunks` e' un iterabile/lista di bytes (o dict) SSE. Solleva ValueError se
    lo stream porta un evento d'errore o non produce alcuna scelta utile: cosi'
    il chiamante (redirect non-stream->stream sotto hold) puo' ruotare invece
    di consegnare un body vuoto.
    """
    out: dict | None = None
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    finish_reason = None
    usage = None
    err = None
    if isinstance(chunks, (bytes, bytearray, str, dict)):
        chunks = [chunks]
    for chunk in chunks or []:
        if not chunk:
            continue
        for obj in _sse_objs_from_chunk(chunk):
            if obj.get("error"):
                err = obj["error"]
                continue
            if out is None:
                out = {"id": obj.get("id") or _new_id("chatcmpl"),
                       "object": "chat.completion",
                       "created": obj.get("created") or _now(),
                       "model": obj.get("model") or ""}
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for ch in obj.get("choices") or []:
                if not isinstance(ch, dict):
                    continue
                d = ch.get("delta")
                if isinstance(d, dict):
                    c = d.get("content")
                    if isinstance(c, str):
                        content_parts.append(c)
                    rc = d.get("reasoning_content")
                    if rc is None:
                        rc = d.get("reasoning")
                    if isinstance(rc, str):
                        reasoning_parts.append(rc)
                    for tc in d.get("tool_calls") or []:
                        _merge_tool_call(tool_calls, tc)
                fr = ch.get("finish_reason")
                if fr:
                    finish_reason = fr
    if err is not None:
        raise ValueError("stream errore: %s" % str(err)[:200])
    if out is None:
        raise ValueError("stream senza contenuto")
    msg: dict[str, Any] = {"role": "assistant",
                           "content": "".join(content_parts)}
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = [tool_calls[k] for k in sorted(tool_calls)]
    out["choices"] = [{"index": 0, "message": msg,
                       "finish_reason": finish_reason or "stop"}]
    out["usage"] = usage if isinstance(usage, dict) else {
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return out


# ================================================================ streaming
async def _iter_data_json(source: AsyncIterator[bytes]) -> AsyncIterator[dict]:
    """Estrae gli oggetti JSON da uno stream SSE (righe `data:`), ignorando
    `event:`/commenti e `[DONE]`."""
    buf = b""
    async for chunk in source:
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]" or not payload:
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if isinstance(obj, dict):
                yield obj


class _StreamState:
    def __init__(self, dep: dict):
        self.dep = dep
        self.id = _new_id("chatcmpl")
        self.model = dep.get("model") or ""
        self.role_sent = False
        self.finish: str | None = None
        self.usage: dict | None = None
        self.tool_index = -1
        self.key_to_tool: dict[str, int] = {}

    def start(self) -> bytes:
        self.role_sent = True
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [{"index": 0, "delta": {"role": "assistant"},
                                  "finish_reason": None}]})

    def content(self, text: str) -> bytes:
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [{"index": 0, "delta": {"content": text},
                                  "finish_reason": None}]})

    def reasoning(self, text: str) -> bytes:
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [{"index": 0,
                                  "delta": {"reasoning_content": text},
                                  "finish_reason": None}]})

    def tool_start(self, key: str, call_id: str, name: str) -> bytes:
        self.tool_index += 1
        idx = self.tool_index
        if key:
            self.key_to_tool[key] = idx
        if call_id and call_id != key:
            self.key_to_tool[call_id] = idx
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [{"index": 0, "delta": {"tool_calls": [{
                         "index": idx, "id": call_id, "type": "function",
                         "function": {"name": name, "arguments": ""}}]},
                         "finish_reason": None}]})

    def tool_frag_idx(self, idx: int, frag: str) -> bytes:
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [{"index": 0, "delta": {"tool_calls": [{
                         "index": idx, "function": {"arguments": frag}}]},
                         "finish_reason": None}]})

    def tool_frag(self, key: str, frag: str) -> bytes:
        idx = self.key_to_tool.get(key)
        if idx is None:
            self.tool_index += 1
            idx = self.tool_index
            if key:
                self.key_to_tool[key] = idx
        return self.tool_frag_idx(idx, frag)

    def final(self) -> bytes:
        fr = self.finish or ("tool_calls" if self.tool_index >= 0 else "stop")
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [{"index": 0, "delta": {},
                                  "finish_reason": fr}]})

    def usage_chunk(self) -> bytes | None:
        if not self.usage:
            return None
        return _sse({"id": self.id, "object": "chat.completion.chunk",
                     "created": _now(), "model": self.model,
                     "choices": [], "usage": self.usage})


def _resp_usage(u: dict) -> dict | None:
    if not u:
        return None
    it = int(u.get("input_tokens") or 0)
    ot = int(u.get("output_tokens") or 0)
    out = {"prompt_tokens": it, "completion_tokens": ot,
           "total_tokens": it + ot}
    _c = cached_tokens_of(u)
    if _c is not None:
        out["prompt_tokens_details"] = {"cached_tokens": _c}
    return out


async def _stream_responses(source: AsyncIterator[bytes],
                            dep: dict) -> AsyncIterator[bytes]:
    st = _StreamState(dep)
    async for ev in _iter_data_json(source):
        t = ev.get("type")
        if t == "response.created":
            r = ev.get("response") or {}
            st.id = r.get("id") or st.id
            st.model = r.get("model") or st.model
        elif t == "response.output_text.delta":
            if not st.role_sent:
                yield st.start()
            d = ev.get("delta")
            if d:
                yield st.content(d)
        elif t in ("response.reasoning_summary_text.delta",
                   "response.reasoning_text.delta"):
            # Riepilogo del thinking (o corpo reasoning): delta
            # reasoning_content come dai provider OpenAI-compat. Il peek li
            # conta solo per il verdetto di commit, non per i caratteri di
            # risposta.
            if not st.role_sent:
                yield st.start()
            d = ev.get("delta")
            if d:
                yield st.reasoning(d)
        elif t == "response.output_item.added":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                if not st.role_sent:
                    yield st.start()
                yield st.tool_start(
                    item.get("id") or item.get("call_id") or "",
                    item.get("call_id") or item.get("id") or "",
                    item.get("name") or "")
        elif t == "response.function_call_arguments.delta":
            if not st.role_sent:
                yield st.start()
            yield st.tool_frag(ev.get("item_id") or "", ev.get("delta") or "")
        elif t in ("response.completed", "response.incomplete"):
            r = ev.get("response") or {}
            st.usage = _resp_usage(r.get("usage") or {})
            if r.get("status") == "incomplete":
                st.finish = "length"
            if not st.role_sent:
                yield st.start()
    yield st.final()
    uc = st.usage_chunk()
    if uc:
        yield uc
    yield b"data: [DONE]\n\n"


async def _stream_messages(source: AsyncIterator[bytes],
                           dep: dict) -> AsyncIterator[bytes]:
    st = _StreamState(dep)
    async for ev in _iter_data_json(source):
        t = ev.get("type")
        if t == "message_start":
            m = ev.get("message") or {}
            st.id = m.get("id") or st.id
            st.model = m.get("model") or st.model
            u = m.get("usage") or {}
            if u:
                st.usage = {**_anthropic_usage(u),
                            "completion_tokens": 0, "total_tokens": 0}
        elif t == "content_block_start":
            cb = ev.get("content_block") or {}
            if cb.get("type") == "tool_use":
                if not st.role_sent:
                    yield st.start()
                yield st.tool_start(str(ev.get("index")), cb.get("id") or "",
                                    cb.get("name") or "")
        elif t == "content_block_delta":
            d = ev.get("delta") or {}
            if d.get("type") == "text_delta":
                if not st.role_sent:
                    yield st.start()
                if d.get("text"):
                    yield st.content(d["text"])
            elif d.get("type") == "thinking_delta":
                # Anthropic streaming: i block thinking diventano
                # delta.reasoning_content verso il client.
                if not st.role_sent:
                    yield st.start()
                if d.get("thinking"):
                    yield st.reasoning(d["thinking"])
            elif d.get("type") == "input_json_delta":
                if not st.role_sent:
                    yield st.start()
                yield st.tool_frag(str(ev.get("index")),
                                   d.get("partial_json") or "")
        elif t == "message_delta":
            d = ev.get("delta") or {}
            sr = d.get("stop_reason")
            if sr:
                st.finish = {"tool_use": "tool_calls",
                             "max_tokens": "length"}.get(sr, "stop")
            u = ev.get("usage") or {}
            if u and st.usage is not None:
                st.usage["completion_tokens"] = int(u.get("output_tokens") or 0)
                st.usage["total_tokens"] = (st.usage["prompt_tokens"]
                                            + st.usage["completion_tokens"])
    if not st.role_sent:
        yield st.start()
    yield st.final()
    uc = st.usage_chunk()
    if uc:
        yield uc
    yield b"data: [DONE]\n\n"


async def _stream_google(source: AsyncIterator[bytes],
                         dep: dict) -> AsyncIterator[bytes]:
    st = _StreamState(dep)
    async for ev in _iter_data_json(source):
        um = ev.get("usageMetadata")
        if um:
            it = int(um.get("promptTokenCount") or 0)
            ot = int(um.get("candidatesTokenCount") or 0)
            st.usage = {"prompt_tokens": it, "completion_tokens": ot,
                        "total_tokens": int(um.get("totalTokenCount")
                                            or (it + ot))}
        for c in (ev.get("candidates") or []):
            if not isinstance(c, dict):
                continue
            fr = c.get("finishReason")
            if fr:
                st.finish = {"STOP": "stop", "MAX_TOKENS": "length",
                             "SAFETY": "content_filter",
                             "TOOL_CALLS": "tool_calls"}.get(fr, "stop")
            for p in ((c.get("content") or {}).get("parts") or []):
                if not isinstance(p, dict):
                    continue
                if p.get("text"):
                    if not st.role_sent:
                        yield st.start()
                    if p.get("thought"):
                        yield st.reasoning(p["text"])
                    else:
                        yield st.content(p["text"])
                fc = p.get("functionCall")
                if isinstance(fc, dict):
                    if not st.role_sent:
                        yield st.start()
                    yield st.tool_start("", _new_id("call"),
                                        fc.get("name") or "")
                    args = json.dumps(fc.get("args") or {}, ensure_ascii=False)
                    if args:
                        yield st.tool_frag_idx(st.tool_index, args)
    if not st.role_sent:
        yield st.start()
    yield st.final()
    uc = st.usage_chunk()
    if uc:
        yield uc
    yield b"data: [DONE]\n\n"


async def _iter_sse_events(source: AsyncIterator[bytes]
                           ) -> AsyncIterator[tuple[str, dict]]:
    """Come `_iter_data_json` ma conserva il nome dell'evento SSE (righe
    `event:`): yield (event, obj). Righe spezzate tra chunk ricomposte."""
    buf = b""
    event = ""
    async for chunk in source:
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.strip()
            if not line:
                event = ""
                continue
            if line.startswith(b"event:"):
                event = line[6:].strip().decode(errors="replace")
                continue
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]" or not payload:
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if isinstance(obj, dict):
                yield event, obj


async def _stream_conversations(source: AsyncIterator[bytes],
                                dep: dict, req: dict | None = None
                                ) -> AsyncIterator[bytes]:
    """SSE Mistral Conversations -> SSE OpenAI. Tipo evento dal campo `type`
    del JSON, altrimenti dalla riga `event:`. Un `conversation.response.error`
    diventa un chunk `{"error":...}` (il peek a valle lo vede come errore e
    ruota, come per i provider chat che segnalano errori in-band).
    Eventi sconosciuti (tool.execution.*, agent.handoff.*, ...) ignorati.
    Con `req` come `conversations_to_chat`: nomi ripristinati, una sola call
    se parallel_tool_calls=false, eco del prefill tolto, "length" se
    completion_tokens >= max_tokens, `[TOOL_CALLS]...` testuale trattenuto e
    convertito in tool_calls a fine stream (se non parsabile: testo)."""
    st = _StreamState(dep)
    ctx = _conv_req_ctx(req, dep)
    rev = ctx["rev"]
    tx = {"pre": ctx["prefix"], "tail": "", "held": None}
    named: dict[int, bool] = {}

    def _text_out(text: str) -> str:
        if tx["held"] is not None:
            tx["held"] += text
            return ""
        s, tx["tail"] = tx["tail"] + text, ""
        pre = tx["pre"]
        if pre:
            if len(s) < len(pre) and pre.startswith(s):
                tx["tail"] = s
                return ""
            if s.startswith(pre):
                s = s[len(pre):]
            tx["pre"] = ""
        i = s.find(_CONV_TC_MARK)
        if i >= 0:
            tx["held"] = s[i:]
            return s[:i]
        for k in range(min(len(_CONV_TC_MARK) - 1, len(s)), 0, -1):
            if _CONV_TC_MARK.startswith(s[-k:]):
                tx["tail"] = s[-k:]
                return s[:-k]
        return s

    def _start_tool(key: str, tcid: str, name: str) -> bytes | None:
        if ctx["single"] and st.tool_index >= 0:
            return None
        out = st.tool_start(key, tcid or "%s_%d" % (_new_id("call"),
                                                    st.tool_index + 1),
                            rev.get(name, name))
        named[st.tool_index] = bool(name)
        return out

    async for event, ev in _iter_sse_events(source):
        t = ev.get("type") or event
        if t == "message.output.delta":
            st.model = ev.get("model") or st.model
            text, think = _conv_content(ev.get("content"))
            if not st.role_sent:
                yield st.start()
            if think:
                yield st.reasoning(think)
            text = _text_out(text) if text else ""
            if text:
                yield st.content(text)
        elif t == "function.call.delta":
            # Tool call a frammenti (nessun evento "done"): index OpenAI
            # progressivo per output_index (stabile anche se tool_call_id
            # manca o cambia fra i delta; poi id entry, poi tool_call_id),
            # id/name sul primo chunk, arguments concatenati dal client.
            st.model = ev.get("model") or st.model
            tcid = str(ev.get("tool_call_id") or "")
            if ev.get("output_index") is not None:
                key = "oi:%s" % ev.get("output_index")
            else:
                key = "id:%s" % ev["id"] if ev.get("id") else "tc:" + tcid
            idx = st.key_to_tool.get(key)
            if not st.role_sent:
                yield st.start()
            name = str(ev.get("name") or "")
            if idx is None:
                b = _start_tool(key, tcid or str(ev.get("id") or ""), name)
                if b is None:
                    continue
                yield b
                idx = st.tool_index
            elif name and not named.get(idx):
                named[idx] = True
                yield _sse({"id": st.id, "object": "chat.completion.chunk",
                            "created": _now(), "model": st.model,
                            "choices": [{"index": 0, "delta": {"tool_calls": [{
                                "index": idx, "function": {
                                    "name": rev.get(name, name)}}]},
                                "finish_reason": None}]})
            frag = ev.get("arguments")
            if not isinstance(frag, str):
                frag = "" if frag is None else json.dumps(frag,
                                                          ensure_ascii=False)
            if frag:
                yield st.tool_frag_idx(idx, frag)
        elif t == "conversation.response.done":
            st.usage = _conv_usage(ev.get("usage")) or st.usage
            if _conv_finish(ctx, st.usage, False) == "length":
                st.finish = "length"
        elif t == "conversation.response.error":
            yield _sse({"error": {
                "message": str(ev.get("message") or "upstream stream error"),
                "type": "upstream_error", "code": ev.get("code")}})
            yield b"data: [DONE]\n\n"
            return
    if not st.role_sent:
        yield st.start()
    rest = "" if tx["pre"] else tx["tail"]   # solo eco del prefill: scartato
    held, tx["held"] = tx["held"], None
    parsed = _mistral_text_calls(held) if held is not None else None
    if held is not None and not parsed:
        rest += held
    if rest:
        yield st.content(rest)
    for n, (tcid, name, args) in enumerate((parsed or ("", []))[1]):
        b = _start_tool("txt:%d" % n, str(tcid or ""), str(name))
        if b is None:
            break
        yield b
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        if args:
            yield st.tool_frag_idx(st.tool_index, args)
    yield st.final()
    uc = st.usage_chunk()
    if uc:
        yield uc
    yield b"data: [DONE]\n\n"


def stream_translator(style: str, source: AsyncIterator[bytes],
                      dep: dict, req: dict | None = None
                      ) -> AsyncIterator[bytes]:
    """Ritorna un async iterator di SSE OpenAI tradotto dallo stile nativo."""
    style = normalize_style(style)
    if style == RESPONSES:
        return _stream_responses(source, dep)
    if style == MESSAGES:
        return _stream_messages(source, dep)
    if style == GOOGLE:
        return _stream_google(source, dep)
    if style == CONVERSATIONS:
        return _stream_conversations(source, dep, req)
    return source
