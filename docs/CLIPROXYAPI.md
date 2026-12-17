# CLIProxyAPI + scrocco-llm — guida di replica

Questa guida spiega come collegare **CLIProxyAPI** a **scrocco-llm** per usare i
propri abbonamenti (ChatGPT/Codex e Google Antigravity) come modelli normali del
gateway: chat, ragionamento, immagini. Descrive la configurazione reale di
questo server e come riprodurla.

È scritta per due lettori:

- **la persona** che vuole replicare il setup;
- **un agente di codice** (Claude Code, opencode o simili) che la aiuta. Le
  sezioni marcate **[AGENTE]** sono istruzioni operative per l'agente.

Ultima verifica sul server di riferimento: 2026-12-16, CLIProxyAPI v7.3.15.

---

## 1. Cos'è CLIProxyAPI e perché serve

- Repository: <https://github.com/router-for-me/CLIProxyAPI> (Go, open source).
  Guida e pannello web: <https://help.router-for.me> e
  <https://github.com/router-for-me/Cli-Proxy-API-Management-Center>.
  Esistono molti fork: usa l'upstream come riferimento.
- Cosa fa: si autentica con **OAuth** sugli account in abbonamento (ChatGPT
  Plus/Pro per Codex, Google Antigravity, Claude Code, e altri) ed espone i
  loro modelli come una normale **API OpenAI-compatibile** su `/v1`.
- Perché serve a scrocco-llm: scrocco-llm parla solo con endpoint
  OpenAI-compatibili con una chiave API. Un abbonamento non ha né endpoint né
  chiave. CLIProxyAPI fa da traduttore. Il risultato è che i modelli
  dell'abbonamento entrano nel pool di rotazione come qualunque altro provider,
  con priorità, fallback e bilanciamento.
- Cosa NON fa: non fa speech-to-text né text-to-speech. Per STT/TTS si usano
  altri provider (sezione 7).

> **Avviso sui termini di servizio.** Usare un abbonamento consumer tramite un
> proxy può violare i termini del fornitore e portare a limiti o sospensione
> dell'account. Usa account dedicati e non tenere sui tuoi account personali
> principali nulla che non puoi perdere. La responsabilità è dell'utente.

### Componenti sul server di riferimento

| Container | Immagine | Porta | Ruolo |
|---|---|---|---|
| `cli-proxy-api` | `eceasy/cli-proxy-api:latest` | `127.0.0.1:8317` | Codex + Antigravity → API OpenAI |
| `codex-lb` | `ghcr.io/soju06/codex-lb:latest` | `2455` (API), `1455` (login) | Alternativa solo-Codex con più account (<https://github.com/Soju06/codex-lb>) |
| `scrocco-llm` | `scrocco-llm:latest` | `127.0.0.1:4001` | Gateway |

`codex-lb` è opzionale. Per replicare basta `cli-proxy-api`.

---

## 2. Architettura

```
client (opencode, app, curl)
        │  chiave di profilo scrocco
        ▼
   scrocco-llm  :4001   ── sceglie riga CSV: provider, priorità, bucket, fallback
        │  Authorization: Bearer cpa-…   (chiave di CLIProxyAPI)
        ▼
 cli-proxy-api  :8317   ── round-robin tra gli account OAuth caricati
        │  OAuth
        ▼
 ChatGPT/Codex  ·  Google Antigravity
```

Punti chiave:

1. **Due tipi di chiave diversi.** La chiave `cpa-…` autorizza scrocco verso
   CLIProxyAPI (campo `api-keys` in `config.yaml`). Non è un account: gli account
   sono i file OAuth in `data/`. Metti una riga CSV per ogni chiave `cpa-…`:
   scrocco le ruota (fair-share) e vede più "chiavi gemelle" dello stesso modello.
2. **Stessa rete Docker.** Il container `cli-proxy-api` entra nella rete
   `scrocco-llm_default` con alias `cli-proxy-api`. Scrocco lo raggiunge come
   `http://cli-proxy-api:8317/v1`, senza IP dell'host.
3. **La porta 8317 è solo su loopback.** Serve per login OAuth e management API
   dall'host. Non esporla su Internet.

---

## 3. Installare CLIProxyAPI

Prerequisito: scrocco-llm già avviato (rete `scrocco-llm_default` esistente).
Verifica con `docker network ls | grep scrocco-llm_default`.

Crea una cartella separata, ad esempio `~/CLIProxyAPI/`, con questi file.

`docker-compose.yml`:

```yaml
services:
  cli-proxy-api:
    image: eceasy/cli-proxy-api:latest
    container_name: cli-proxy-api
    restart: unless-stopped
    networks:
      scrocco-net:
        aliases:
          - cli-proxy-api
    ports:
      - "127.0.0.1:8317:8317"   # solo loopback
    volumes:
      - ./config.yaml:/CLIProxyAPI/config.yaml:ro
      - ./data:/CLIProxyAPI/auth
    environment:
      TZ: Europe/Rome
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"

networks:
  scrocco-net:
    external: true
    name: scrocco-llm_default
```

`config.yaml` (valori reali del server di riferimento, segreti rimossi):

```yaml
host: ""
port: 8317
remote-management:
  allow-remote: true          # vedi nota di sicurezza sotto
  secret-key: "<GENERA-UNA-CHIAVE-LUNGA>"
auth-dir: "/CLIProxyAPI/auth"
api-keys:                     # una per riga CSV che userai in scrocco
  - "cpa-<chiave-1>"
  - "cpa-<chiave-2>"
proxy-url: ""
debug: false
logging-to-file: true
logs-max-total-size-mb: 128
usage-statistics-enabled: false
routing:
  strategy: "round-robin"     # ruota tra gli account OAuth
  session-affinity: true      # stessa sessione → stesso account (cache prompt)
request-retry: 3
openai-compatibility: []
codex:
  identity-confuse: true
  disable-codex-cloaking: false
```

Genera le chiavi con `openssl rand -hex 24` e prefissale con `cpa-`.
Riferimento completo delle opzioni: `config.example.yaml` dentro il container
(`docker exec cli-proxy-api cat /CLIProxyAPI/config.example.yaml`).

> **Sicurezza.** `allow-remote: true` apre la management API a chi raggiunge la
> porta. Qui la porta è su `127.0.0.1`, quindi resta locale. Se la esponi
> altrove, imposta `allow-remote: false` oppure metti un reverse proxy con
> autenticazione. Non committare mai `config.yaml` né `data/`: contengono chiavi
> e token OAuth.

Avvio:

```bash
cd ~/CLIProxyAPI && docker compose up -d
docker logs --tail 20 cli-proxy-api
```

---

## 4. Login OAuth degli account

I login scrivono un file JSON per account in `data/`
(es. `codex-<id>-<email>-plus.json`, `antigravity-<email>.json`). Sul server di
riferimento ce n'è uno per tipo.

Opzioni del binario utili (verificate con `./CLIProxyAPI -help`):
`-codex-login`, `-codex-device-login`, `-antigravity-login`, `-claude-login`,
`-no-browser`, `-oauth-callback-port`.

Il server è senza browser, quindi usa `-no-browser`: il comando stampa un URL da
aprire sul tuo PC, poi l'OAuth rimanda a una porta di callback locale.

```bash
# Codex (ChatGPT). Preferisci il device flow su un server senza browser:
docker exec -it cli-proxy-api ./CLIProxyAPI -config /CLIProxyAPI/config.yaml -codex-device-login

# Antigravity (Google):
docker exec -it cli-proxy-api ./CLIProxyAPI -config /CLIProxyAPI/config.yaml -antigravity-login -no-browser
```

Note da verificare nel tuo ambiente (non provate in questa sessione):

- Il login OAuth con callback richiede che il browser raggiunga la porta di
  callback del container. Su un server remoto usa un tunnel SSH
  (`ssh -L <porta>:127.0.0.1:<porta> utente@server`) e pubblica quella porta nel
  compose, oppure usa `-oauth-callback-port` per sceglierla.
- La porta di callback di Codex è `1455`. Se sullo stesso host gira anche
  `codex-lb`, che pubblica `1455`, c'è conflitto: ferma `codex-lb` durante il
  login oppure cambia porta con `-oauth-callback-port`.
- Dopo il login i file compaiono in `data/`. Riavvia solo se i modelli non
  appaiono: `docker restart cli-proxy-api`.

Verifica che i modelli siano visibili (sostituisci la chiave):

```bash
docker exec scrocco-llm python -c "
import urllib.request,json
r=urllib.request.Request('http://cli-proxy-api:8317/v1/models',headers={'Authorization':'Bearer cpa-<chiave-1>'})
print(sorted(m['id'] for m in json.load(urllib.request.urlopen(r))['data']))"
```

Sul server di riferimento l'elenco include, tra gli altri: `gpt-6-luna`,
`gpt-5.6-luna`, `gpt-image-2`, `gpt-image-2.5`, `gemini-3.8-flash-high`,
`gemini-3.1-flash-image`, `claude-opus-5-5-high`, `claude-sonnet-5-5-high`.
L'elenco dipende dagli account e cambia nel tempo: usa sempre `/v1/models`,
non copiare nomi a memoria.

**[AGENTE]** Non puoi completare tu il login OAuth: serve il browser
dell'utente. Fornisci il comando, aspetta che l'utente confermi, poi verifica
con `/v1/models`. Non leggere né stampare i file in `data/` né le chiavi `cpa-…`.

---

## 5. Collegare CLIProxyAPI a scrocco-llm

Tutta la configurazione sta in `var/keys_rotation.csv`: **una riga per
combinazione modello × chiave × endpoint**. Colonne complete in
`docs/CONFIGURATION.md`. Qui quelle che contano per CLIProxyAPI:

| Colonna | Valore per CLIProxyAPI |
|---|---|
| `commento` | etichetta libera (qui: email dell'account o `antigravity`) |
| `modello` | id esatto restituito da `/v1/models` |
| `provider` | `codex-chatgpt` oppure `antigravity` (serve a raggruppare e a regole specifiche) |
| `endpoint` | `http://cli-proxy-api:8317/v1` |
| `data` | `free`/`priority` = scelta preferita; un numero (giorno del mese) = abbonamento a rinnovo, finisce nel bucket `-go`; `fallback`/`paid` = ultima scelta |
| `context` / `max_input` | finestra in k token e tetto in ingresso (es. `1000` / `250000`) |
| `scrocco-llm-<profilo>` | la chiave `cpa-…` (il nome colonna è il tuo profilo) |
| `caps` | capacità: vuoto = solo testo; `image_gen`, `image_edit`, `image_multi_ref` per immagini |
| `effort_capable` | `true` se il modello accetta lo sforzo di ragionamento |
| `intelligence_score`, `model_preference`, `order` | ordinamento e preferenza (più alto = preferito, vedi `docs/ROUTING.md`) |
| `enabled` | `true`/`false` per spegnere una riga senza cancellarla |
| `alias` | nomi chiamabili: `model=<alias>` usa solo le righe con quell'alias |
| `image_via` | come l'upstream espone le immagini: `chat`, `images` o `both` |

### Esempio testo: Codex (abbonamento a rinnovo il giorno 23)

Una riga per ogni chiave `cpa-…`. Le chiavi sono finte:

```csv
commento,modello,provider,endpoint,data,context,max_input,priority,caps,scrocco-llm-myteam,effort_capable,intelligence_score,model_preference,media_defer,order,enabled,hold_until_finish,api_style,thinking_replay,strip_reasoning,content_string,alias,image_via,no_thinking
account-codex,gpt-6-luna,codex-chatgpt,http://cli-proxy-api:8317/v1,23,1000,250000,0,,cpa-AAAA,true,8,100,,10,true,true,,,,,"codex,gpt-6,gpt-6-luna",both,
account-codex,gpt-6-luna,codex-chatgpt,http://cli-proxy-api:8317/v1,23,1000,250000,0,,cpa-BBBB,true,8,100,,10,true,true,,,,,"codex,gpt-6,gpt-6-luna",both,
```

Effetto: `model=codex` o `model=gpt-6-luna` instrada su Codex. Con più righe
gemelle la richiesta si distribuisce tra le chiavi.

### Esempio testo: Antigravity (Gemini e Claude)

```csv
antigravity,gemini-3.8-flash-high,antigravity,http://cli-proxy-api:8317/v1,20,1000,500000,0,,cpa-CCCC,true,8,100,,,true,true,,,,,"gemini,gemini-3,gemini-3-8,gemini-3-8-flash-high",chat,
antigravity,claude-opus-5-5-high,antigravity,http://cli-proxy-api:8317/v1,20,1000,200000,0,,cpa-CCCC,true,8,100,,,true,true,,,,,"claude,claude-opus,claude-opus-5-5-high",both,
```

L'alias `gemini` può raggruppare righe di provider diversi (ad esempio lo stesso
Gemini su Antigravity e su un altro provider): scrocco prova prima le righe
dell'alias in ordine di priorità, poi ricade sul normale ladder di profilo.

### Applicare e verificare

Il gateway rilegge il CSV; se non lo fa, riavvia il container:

```bash
docker restart scrocco-llm
curl -s localhost:4001/healthz | head -c 80
curl -s localhost:4001/v1/chat/completions \
  -H "Authorization: Bearer <chiave-profilo-scrocco>" -H "Content-Type: application/json" \
  -d '{"model":"codex","messages":[{"role":"user","content":"rispondi: ok"}]}'
```

**[AGENTE]** Regole operative:

1. Prima di modificare `var/keys_rotation.csv`, fai una copia datata
   (`cp var/keys_rotation.csv var/keys_rotation.csv.bak-<motivo>-$(date +%Y%m%d-%H%M%S)`).
2. Modifica solo le righe richieste. Non riformattare il resto del file. Gli
   script esistenti (`scripts/sync_csv_from.py`, `scripts/add_rows_spec.py`)
   sono preferibili alla modifica a mano.
3. Usa solo id modello presenti in `/v1/models`. Non inventarli.
4. Non stampare mai la colonna delle chiavi né il contenuto di `config.yaml`.
   Quando mostri righe CSV, oscura le chiavi.
5. Dopo ogni modifica: riavvia, `/healthz`, una chiamata di prova per alias.

---

## 6. Immagini (generazione, editing, riferimenti multipli)

Scrocco accetta sempre il body OpenAI, sia su `/v1/images/*` sia su
`/v1/chat/completions` con `modalities:["image"]`, e traduce nel formato che
l'upstream capisce. Per evitare tentativi inutili si dichiara nella colonna
`image_via` cosa supporta ciascun upstream. Valori misurati sul server di
riferimento (vedi `scripts/set_image_via.py` e il commento in `app/config.py`):

| Modello | Provider | `image_via` | Perché |
|---|---|---|---|
| `gpt-image-2`, `gpt-image-2.5` | `codex-chatgpt` | `images` | su `/chat/completions` rispondono 503 "only supported on /v1/images/generations" |
| `gemini-3.1-flash-image` | `antigravity` | `chat` | su `/images/*` rispondono 400 "not supported on /v1/images/generations" |

`caps` per le righe immagine:

- `image_gen` — genera da testo;
- `image_edit` — modifica un'immagine fornita;
- `image_multi_ref` — accetta più immagini di riferimento (`gpt-image-2.5`).

Esempio:

```csv
account-codex,gpt-image-2.5,codex-chatgpt,http://cli-proxy-api:8317/v1,23,1000,250000,0,"image_gen,image_edit,image_multi_ref",cpa-AAAA,false,8,0,,20,true,true,,,,,"gpt-image,gpt-image-2-5,gpt-image-2-series",images,
antigravity,gemini-3.1-flash-image,antigravity,http://cli-proxy-api:8317/v1,free,128,0,5,"image_gen,image_edit",cpa-CCCC,,8,0,,,true,,,,,,"gemini31-image,gemini-3-1-flash-image",chat,
```

Prova:

```bash
curl -s localhost:4001/v1/images/generations \
  -H "Authorization: Bearer <chiave-profilo>" -H "Content-Type: application/json" \
  -d '{"model":"gpt-image-2.5","prompt":"un gatto astronauta","size":"1024x1024"}'
```

Il gateway salva i file e li serve su `GET /v1/images/files/{id}`.

**[AGENTE]** Se un modello immagine risponde 400/503 con un messaggio di
endpoint o modalità non supportata, il problema è quasi sempre `image_via`
sbagliato. Controlla la colonna prima di cercare altre cause. Nota: sul server
di riferimento le righe `gpt-image-*` e `gemini-3.1-flash-image` sono marcate
`enabled=False` in questo momento: verifica lo stato reale prima di promettere
che funzionano.

---

## 7. STT, TTS e il resto (fuori da CLIProxyAPI)

CLIProxyAPI copre solo i modelli degli abbonamenti. Il resto di scrocco-llm si
estende con altre righe CSV, nello stesso identico formato.

### Speech-to-text (STT)

Il server di riferimento usa tre sorgenti con `caps=stt`:

- **Groq** (`provider=groq`, endpoint `https://api.groq.com/openai/v1`):
  `whisper-large-v3-turbo` e `whisper-large-v3`, bucket `free`, con più chiavi
  gemelle per distribuire il rate limit. Alias: `groq-stt`, `whisper`.
- **Speaches su CPU** (`provider=speaches`, `http://speaches:8000/v1`):
  `Systran/faster-whisper-small`, bucket `fallback`. Alias `whisper-cpu`.
- **Speaches su GPU** (`http://speaches-gpu:8000/v1`): `whisper-large-v3-turbo`,
  alias `whisper-gpu`. Riga presente ma `enabled=false` al momento.

Per avviare Speaches locale ci sono i compose già nel repo:

```bash
docker compose -f docker-compose.stt-cpu.yml up -d     # CPU (fallback)
docker compose -f docker-compose.stt-gpu.yml up -d     # GPU (richiede CUDA)
```

oppure il profilo del compose principale
(`docker compose -f docker-compose.yml -f docker-compose.stt.yml up -d`). Vedi
`README-stt.md`. Il gateway espone poi `/v1/audio/transcriptions` come API
OpenAI standard.

### Text-to-speech (TTS)

Stessa logica con `caps=tts`. Sul server di riferimento: Speaches con
`speaches-ai/piper-it_IT-paola-medium` (alias `piper`).

### Altri provider

Il CSV di riferimento mescola molti provider (OpenCode Zen/Go, OpenRouter,
Cloudflare, Google, Mistral, Groq, NVIDIA e altri). Per ognuno basta: provider,
endpoint OpenAI-compatibile, chiave, id modello, bucket `data`. Le capacità
speciali (`vision`, `video_gen`, `tts`, `stt`, `decision`, ...) si dichiarano in
`caps`. Gli alias raggruppano più upstream sotto un nome corto.

### Bilanciamento tra abbonamenti

In `var/gateway.yaml` la sezione `go_balance` (vedi `var/gateway.yaml.example`)
con `flat_pool: true` fa dividere il carico tra gli abbonamenti a rinnovo
(Codex, Antigravity, DeepSeek) in base ai **token di output** consumati nella
finestra di 5 ore (`window_sec: 18000`). Così nessun abbonamento si esaurisce
prima degli altri.

---

## 8. Piano di replica passo-passo

**[AGENTE]** Segui le fasi in ordine. Fermati e chiedi se un percorso, un id
modello o un requisito non è chiaro. Non dedurre.

1. **Scrocco funzionante.** Clone di <https://github.com/BravoRicDev/scrocco-llm>,
   `docker compose up -d`, `curl localhost:4001/healthz`. Segui `GET /bootstrap`
   per il playbook generale. Se il repo è privato, l'amico deve avere accesso.
2. **CLIProxyAPI su.** Sezione 3. Verifica `docker ps` e che la rete
   `scrocco-llm_default` contenga `cli-proxy-api`.
3. **Account collegati.** Sezione 4, con l'utente al browser. Verifica
   `/v1/models`.
4. **Righe CSV.** Sezione 5, una per modello × chiave `cpa-…`. Backup prima.
5. **Immagini.** Sezione 6, con `image_via` corretto.
6. **STT/TTS/altro.** Sezione 7, solo se richiesti.
7. **Prove.** Una chiamata per ogni alias creato (`codex`, `gemini`, `claude`,
   `gpt-image`, `whisper`) e lettura di `docker logs scrocco-llm`.

---

## 9. Problemi comuni

| Sintomo | Causa probabile | Azione |
|---|---|---|
| `401` da CLIProxyAPI | chiave `cpa-…` non presente in `api-keys` | aggiungila a `config.yaml`, `docker restart cli-proxy-api` |
| Scrocco non raggiunge `cli-proxy-api` | container fuori dalla rete `scrocco-llm_default` | `docker network inspect scrocco-llm_default` |
| Modello non in `/v1/models` | login mancante o scaduto | rifai il login (sezione 4) |
| Immagini `400`/`503` "not supported on…" | `image_via` sbagliato | tabella sezione 6 |
| Login Codex fallisce | porta `1455` occupata da `codex-lb` | ferma `codex-lb` o cambia porta di callback |
| Una riga non viene mai scelta | `enabled=false`, `order` troppo alto o alias diverso | controlla le colonne della riga |
| Quota esaurita presto | molte chiavi `cpa-…` ma un solo account OAuth | le chiavi non moltiplicano la quota: aggiungi account veri |

## 10. Riferimenti

- CLIProxyAPI: <https://github.com/router-for-me/CLIProxyAPI>
- Pannello di gestione: <https://github.com/router-for-me/Cli-Proxy-API-Management-Center>
- codex-lb: <https://github.com/Soju06/codex-lb>
- scrocco-llm: <https://github.com/BravoRicDev/scrocco-llm>
- Nel repo: `docs/CONFIGURATION.md` (colonne CSV e policy), `docs/ROUTING.md`
  (bucket e priorità), `docs/OPERATIONS.md`, `README-stt.md`,
  `scripts/set_image_via.py`.
