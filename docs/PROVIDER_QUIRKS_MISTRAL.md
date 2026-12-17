# Mistral Conversations (`api_style: conversations`): comportamenti reali

Probe dal vivo su `POST /v1/conversations` (`store:false`; mistral-small,
ministral-3b, codestral, magistral-small; 2026-12-17). Adapter:
`app/protocols.py` (`chat_to_conversations`, `conversations_to_chat`,
`_stream_conversations`); test: `tests/test_conversations_toolcalls.py`.

## Richiesta

| Caso | Mistral | Gateway |
|---|---|---|
| call senza result / call come ultimo input | 400 (3230) | result sintetico `""` |
| result dopo un messaggio user, o id sconosciuto | 400 "Unexpected role 'tool'" | la call viene chiusa prima; result -> testo user `[tool result id]` |
| result senza call (orfano) | 400 | testo user (histnorm lo toglie gia' dalla coda) |
| tool_call_id duplicato | 400 "Duplicate tool call id" | id sintetico `gwcallN`, result abbinati FIFO |
| tool_call_id assente / vuoto | 422 / 200 | id sintetico posizionale (stabile) |
| tool_call_id lungo o con caratteri strani | 200 | invariato |
| result oggetto | 422 | JSON string; lista di blocchi testo -> testo |
| arguments non-JSON, vuoti, unicode, 20k char | 200 | invariati (oggetto -> JSON string) |
| tool senza `parameters` | 422 | `{"type":"object","properties":{}}` |
| nome tool con `:` `/` spazi | 400 (3290) | sanitizzato, mappa reversibile ripristinata in risposta |
| nome con punti/trattini, 80 char, duplicati, 60 tool, schema `$ref`/enum/strict | 200 | invariati |
| tool `web_search` | 200, ESEGUITO lato Mistral (`tool.execution.*`) | scartato (non e' un tool del client) |
| tool `custom` | 422 | scartato |
| tool_choice `auto`/`none`/`required` | 200 | invariato |
| tool_choice `any`, oggetto, `{"name"}`, nome | 422 | `any` -> `required`; funzione forzata -> tools ristretti + `required` (verificato: 200) |
| `parallel_tool_calls` (top-level o completion_args) | 422 | mai inviato; con `false` si tiene la prima call |
| `system` in mezzo agli inputs | 422 | sempre in `instructions` |
| assistant testuale come ultimo input (prefill) | 400 | `prefix: true`; l'eco del prefisso e' tolto dalla risposta |
| assistant testo + call; call/result consecutivi; history con tool non piu' dichiarati | 200 | invariato |
| user con `image_url` (stringa o `{url}`) | 200 (immagine 1x1 non vista) | testo solo (immagini non inoltrate) |
| user con `input_audio` | 422 (chunk ammessi: text, image_url, tool_file, document_url, thinking) | testo solo |

## Risposta

| Caso | Mistral | Gateway |
|---|---|---|
| piu' function.call (tutti i modelli testati) | entry separate / delta con `output_index` distinti | tool_calls con index progressivo |
| stream `function.call.delta` | `name` e `tool_call_id` su OGNI delta, arguments a frammenti, nessun evento done | chiave per `output_index` (robusto a id mancanti/variabili), name tardivo emesso |
| testo + call | message.output poi function.call | content + tool_calls |
| max_tokens raggiunto | arguments troncati, nessun segnale | `finish_reason: length` se completion_tokens >= max_tokens |
| prefill (`prefix:true`) | content RIPETE il prefisso | eco tolto (anche in stream) |
| magistral-small | nessun chunk `thinking` osservato | chunk thinking -> `reasoning_content` (se arrivano) |
| `[TOOL_CALLS][{...}]` / `[TOOL_CALLS]nome[ARGS]{...}` nel testo | non osservato (formato nativo storico) | convertito in tool_calls (stream: trattenuto fino a fine) |
| eventi `tool.execution.*`, `agent.handoff.*`, chunk `tool_reference` | presenti solo con tool builtin | ignorati |
| arguments oggetto / id mancante | non osservati | JSON string / id sintetico |
| errori di validazione con `stream:true` | HTTP 400 prima dello stream | rotazione come gli altri stili |

Tool repair, texttoolparse, fakecall e histnorm lavorano sul formato Chat
Completions gia' tradotto (forwarder `call`/`stream_response`): valgono come
per ogni altro `api_style`.
