"""Correzioni dalla revisione dei pacchetti cache A+B.

1 prompt_cache_key: rifiuto GENERICO (400/422 che non cita il campo)
2 migrazione unique una tantum: voci orfane scartate, stato salvato subito
3 guardia di sessione coerente fra worker (detentore replicato)
4 policy `ctx_growth_keep_dep` dichiarata
5 crescita del contesto: rispetta circuit breaker e breaker di modello
6 `_is_anthropic_dep`: conta l'host, non il percorso
7 audit del prefisso sul payload inviato: registro a parte + tetto di costo
8 `inject_identity: false`: lista messages sempre nuova
"""
import asyncio
import json
import time

import httpx
import pytest

from app import cluster, metrics
from app import forwarder as F
from app import protocols as P
from app import state as gw_state
from app.cluster import Replicator
from app.config import GatewayConfig, drop_legacy_uniques, remap_legacy_uniques
from app.forwarder import Forwarder, UpstreamError
from app.policy import Policy
from app.router import Router
from app.routing import estimate as E
from app.routing import sessions as S
from app.session_ctx import set_current_session

HEAD = "commento,modello,provider,endpoint,data,context,max_input,priority,scrocco-llm-test,caps\n"
ROWS = [
    "t,m-a,groq,https://a.test/v1,free,64,200000,0,K-ONE,text\n",
    "t,m-a,groq,https://a.test/v1,free,64,200000,0,K-TWO,text\n",
    "t,m-b,nvidia,https://b.test/v1,free,64,64000,0,K-THREE,text\n",
    "t,m-big,nvidia,https://b.test/v1,free,200,400000,0,K-BIG,text\n",
]
G64 = "scrocco-llm-test-64k"
G200 = "scrocco-llm-test-200k"
NEED = frozenset({"text"})


def _cfg(tmp_path, rows=ROWS, name="k.csv"):
    p = tmp_path / name
    p.write_text(HEAD + "".join(rows))
    return GatewayConfig(str(p), proxy_prefix="scrocco-llm-")


def _router(tmp_path, rows=ROWS, policy=None):
    return Router(_cfg(tmp_path, rows), Policy.from_dict(policy or {}))


def _u(r, key, group=G64):
    return next(d["unique"] for d in r.config.groups[group] if d["api_key"] == key)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _dep(unique="g__m__0", **kw):
    d = {"unique": unique, "group": "g", "model": "m", "provider": "p",
         "api_base": "https://api.test/v1", "api_key": "sk-test"}
    d.update(kw)
    return d


def _fwd(handler):
    return Forwarder(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


OK = {"id": "x", "object": "chat.completion", "choices": [{
    "index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}}
BODY = {"model": "g", "messages": [{"role": "user", "content": "ciao"}]}
SSE = b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
GENERIC = [(400, {"error": {"message": "Bad Request"}}),
           (422, {"detail": "Extra inputs are not permitted"})]


@pytest.fixture(autouse=True)
def _clean():
    F._PCK_DISABLED.clear()
    F._PCK_OK.clear()
    set_current_session(None)
    yield
    F._PCK_DISABLED.clear()
    F._PCK_OK.clear()
    set_current_session(None)


# ------------------------------------------------------- 1 prompt_cache_key
@pytest.mark.parametrize("status,err", GENERIC)
def test_call_rifiuto_generico_ritenta_e_disattiva_solo_se_passa(status, err):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if "prompt_cache_key" in body:
            return httpx.Response(status, json=err)
        return httpx.Response(200, json=OK)

    fwd, dep = _fwd(handler), _dep()
    out = _run(fwd.call(dep, dict(BODY), session="fq_1"))
    assert out["choices"][0]["message"]["content"] == "ok"
    assert [("prompt_cache_key" in b) for b in seen] == [True, False]
    assert dep["unique"] in F._PCK_DISABLED
    _run(fwd.call(dep, dict(BODY), session="fq_1"))          # ora parte gia' senza
    assert len(seen) == 3 and "prompt_cache_key" not in seen[2]


@pytest.mark.parametrize("status,err", GENERIC)
def test_call_400_legittimo_un_solo_ritento_errore_originale(status, err):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if "prompt_cache_key" in body:
            return httpx.Response(status, json=err)
        return httpx.Response(status, json={"error": {"message": "ALTRO errore"}})

    with pytest.raises(UpstreamError) as ei:
        _run(_fwd(handler).call(_dep(), dict(BODY), session="fq_1"))
    assert len(seen) == 2                                    # una prova, niente loop
    assert ei.value.status == -status
    assert "ALTRO" not in ei.value.detail                    # torna l'errore ORIGINALE
    assert ("Bad Request" if status == 400 else "Extra inputs") in ei.value.detail
    assert not F._PCK_DISABLED


@pytest.mark.parametrize("retry", ["503", "rete"])
def test_call_ritento_non_conclusivo_non_disattiva(retry):
    """Il ritento senza campo risponde 5xx o cade (rete): nessuna conclusione,
    resta l'errore originale."""
    n = {"c": 0}

    def handler(req):
        n["c"] += 1
        if n["c"] == 1:
            return httpx.Response(400, json={"error": {"message": "Bad Request"}})
        if retry == "503":
            return httpx.Response(503, json={"error": {"message": "giu'"}})
        raise httpx.ConnectError("boom")

    with pytest.raises(UpstreamError) as ei:
        _run(_fwd(handler).call(_dep(), dict(BODY), session="fq_1"))
    assert ei.value.status == -400 and "Bad Request" in ei.value.detail
    assert n["c"] == 2 and not F._PCK_DISABLED


def test_call_campo_gia_accettato_niente_prova_sul_400_generico():
    seen = []
    mode = {"fail": False}

    def handler(req):
        seen.append(json.loads(req.content))
        if mode["fail"]:
            return httpx.Response(400, json={"error": {"message": "Bad Request"}})
        return httpx.Response(200, json=OK)

    fwd, dep = _fwd(handler), _dep()
    _run(fwd.call(dep, dict(BODY), session="fq_1"))
    assert dep["unique"] in F._PCK_OK
    mode["fail"] = True
    with pytest.raises(UpstreamError):
        _run(fwd.call(dep, dict(BODY), session="fq_1"))
    assert len(seen) == 2                                    # nessuna richiesta in piu'
    assert not F._PCK_DISABLED


def test_call_chiave_del_client_mai_ritentata_su_400_generico():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(400, json={"error": {"message": "Bad Request"}})

    with pytest.raises(UpstreamError):
        _run(_fwd(handler).call(_dep(), dict(BODY, prompt_cache_key="mia"), session="fq_1"))
    assert len(seen) == 1 and seen[0]["prompt_cache_key"] == "mia"


def test_call_altri_4xx_generici_non_provano():
    seen = []

    def handler(req):
        seen.append(1)
        return httpx.Response(404, json={"error": {"message": "no"}})

    with pytest.raises(UpstreamError):
        _run(_fwd(handler).call(_dep(), dict(BODY), session="fq_1"))
    assert len(seen) == 1


def _stream(fwd, dep):
    async def go():
        gen = await fwd.stream_response(dep, dict(BODY, stream=True), session="fq_1")
        out = b""
        async for c in gen:
            out += c
        return out
    return _run(go())


@pytest.mark.parametrize("status,err", GENERIC)
def test_stream_rifiuto_generico_ritenta_prima_del_primo_chunk(status, err):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if "prompt_cache_key" in body:
            return httpx.Response(status, json=err)
        return httpx.Response(200, content=SSE, headers={"content-type": "text/event-stream"})

    dep = _dep()
    assert b'"ok"' in _stream(_fwd(handler), dep)
    assert [("prompt_cache_key" in b) for b in seen] == [True, False]
    assert dep["unique"] in F._PCK_DISABLED


@pytest.mark.parametrize("status,err", GENERIC)
def test_stream_400_legittimo_errore_originale_senza_disattivare(status, err):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body)
        if "prompt_cache_key" in body:
            return httpx.Response(status, json=err)
        return httpx.Response(status, json={"error": {"message": "ALTRO errore"}})

    with pytest.raises(UpstreamError) as ei:
        _stream(_fwd(handler), _dep())
    assert len(seen) == 2
    assert ei.value.status == -status and "ALTRO" not in ei.value.detail
    assert not F._PCK_DISABLED


def test_stream_ok_segna_il_campo_come_accettato():
    def handler(req):
        return httpx.Response(200, content=SSE, headers={"content-type": "text/event-stream"})

    dep = _dep()
    _stream(_fwd(handler), dep)
    assert dep["unique"] in F._PCK_OK and not F.prompt_cache_key_probe(dep, 400)


# --------------------------------------------------- 2 migrazione una tantum
def test_drop_legacy_scarta_solo_i_vecchi_nomi_non_mappati(tmp_path):
    cfg = _cfg(tmp_path)
    deps = cfg.groups[G64]
    slug = deps[0]["unique"].split("__")[1]
    old0 = "%s__%s__0" % (G64, slug)
    orphan = "%s__%s__97" % (G64, slug)
    new0 = cfg.legacy_uniques[old0]
    data = {"stats": {old0: {"ok_count": 3}, orphan: {"ok_count": 9}, "altro": {"x": 1}},
            "sticky_dep": {"S": [old0, 1.0], "T": [orphan, 2.0]},
            "session_deps": {"S": [old0, orphan]},
            "holder": {"S": orphan}, orphan: {"state": "retired"}, new0: {"state": "ok"}}
    out = drop_legacy_uniques(remap_legacy_uniques(data, cfg.legacy_uniques), cfg.legacy_uniques)
    assert out["stats"] == {new0: {"ok_count": 3}, "altro": {"x": 1}}
    assert out["sticky_dep"] == {"S": [new0, 1.0], "T": [2.0]}
    assert out["session_deps"] == {"S": [new0]}
    assert out["holder"] == {} and orphan not in out and out[new0] == {"state": "ok"}
    assert orphan not in json.dumps(out)
    # gia' migrato: nessun effetto; senza mappa: nessun effetto
    assert drop_legacy_uniques(out, cfg.legacy_uniques) == out
    assert drop_legacy_uniques(data, {}) is data
    # un unique VIVO non viene mai scartato, nemmeno se sembra posizionale
    assert drop_legacy_uniques({"a__b__3": 1}, {"x": "a__b__3"}) == {"a__b__3": 1}


def test_orfano_non_cade_su_chiave_sana_a_un_boot_futuro(tmp_path, monkeypatch):
    """Scenario della revisione: la voce `retired` col vecchio indice restava
    nel file e, cambiato il gruppo, finiva su un'altra chiave."""
    from app import runtime_persistence as rp

    cfg = _cfg(tmp_path, ROWS[:1])
    slug = cfg.groups[G64][0]["unique"].split("__")[1]
    orphan = "%s__%s__1" % (G64, slug)               # oggi l'indice 1 non esiste
    assert orphan not in cfg.legacy_uniques
    monkeypatch.setattr(gw_state, "config", cfg, raising=False)
    monkeypatch.setattr(rp, "_legacy_migrated", False)
    boot1 = rp._legacy_remap({orphan: {"state": "retired"}})
    assert boot1 == {} and rp._legacy_migrated is True
    cfg2 = _cfg(tmp_path, ROWS[:2], "k2.csv")        # domani l'indice 1 esiste
    assert orphan in cfg2.legacy_uniques
    monkeypatch.setattr(gw_state, "config", cfg2, raising=False)
    assert rp._legacy_remap(boot1) == {}


def test_stato_migrato_salvato_subito_e_una_volta_sola(tmp_path, monkeypatch):
    from app import runtime_persistence as rp

    cfg = _cfg(tmp_path)
    r = Router(cfg, Policy.from_dict({}))
    old0 = next(k for k, v in cfg.legacy_uniques.items() if v == cfg.groups[G64][0]["unique"])
    new0 = cfg.legacy_uniques[old0]
    orphan = old0.rsplit("__", 1)[0] + "__97"

    class _KH:
        saved = 0
        data = {old0: {"state": "retired"}, orphan: {"state": "retired"}}

        def save(self):
            self.saved += 1

    kh = _KH()
    cdf = tmp_path / "cooldown_state.json"
    exp = time.time() + 600
    cdf.write_text(json.dumps({old0: {"expires": exp, "since": 1.0, "full": 600.0},
                               orphan: {"expires": exp, "since": 1.0, "full": 600.0}}))
    monkeypatch.setattr(gw_state, "config", cfg, raising=False)
    monkeypatch.setattr(gw_state, "router", r, raising=False)
    monkeypatch.setattr(gw_state, "KEYHEALTH", kh, raising=False)
    monkeypatch.setattr(gw_state, "PERSIST_STATS", True, raising=False)
    monkeypatch.setattr(gw_state, "PERSIST_ROUTING", True, raising=False)
    monkeypatch.setattr(gw_state, "_cooldown_file", cdf, raising=False)
    monkeypatch.setattr(gw_state, "_stats_file", tmp_path / "adaptive_stats.json", raising=False)
    monkeypatch.setattr(gw_state, "_routing_file", tmp_path / "routing_state.json", raising=False)
    monkeypatch.setattr(rp, "_legacy_migrated", False)

    rp._migrate_keyhealth_uniques()
    assert kh.data == {new0: {"state": "retired"}}
    rp._load_cooldowns()
    assert set(r._cooldown) == {new0}
    rp._save_migrated_state()
    assert kh.saved == 1
    assert set(json.loads(cdf.read_text())) == {new0}        # file gia' nel nuovo formato
    assert (tmp_path / "routing_state.json").exists()
    assert (tmp_path / "adaptive_stats.json").exists()
    # boot successivo: niente da migrare -> nessun salvataggio forzato
    rp._load_cooldowns()
    rp._save_migrated_state()
    assert kh.saved == 1 and rp._legacy_migrated is False


# ------------------------------------------- 3 guardia coerente fra worker
def test_detentore_replicato_guardia_coerente_fra_worker(tmp_path):
    w1, w2 = _router(tmp_path), _router(tmp_path)
    assert "_note_holder" in cluster.ROUTER_METHODS
    rep1 = Replicator(w1, None, send=lambda m: rep2.handle(json.loads(json.dumps({**m, "o": "w1"}))), origin="w1")
    rep2 = Replicator(w2, None, send=lambda m: rep1.handle(json.loads(json.dumps({**m, "o": "w2"}))), origin="w2")
    rep1.install()
    rep2.install()
    try:
        x = _u(w1, "K-ONE")
        w1.note_session_success("A", x)                      # A vive su w1
        w1.note_start(x, 100)
        w2.note_session_success("B", x)                      # B vive su w2, stesso dep
        assert w1._dep_sess()[x][0] == "A"
        assert w2._dep_sess()[x][0] == "A"                   # prima: w2 concludeva "B"
        # il detentore replicato NON entra nello stato per-sessione dell'altro
        assert "A" not in w2._cache_ok() and "B" not in w1._cache_ok()
        assert "A" not in w2.dump_routing_state()["session_last_ok"]
        # la pulizia per sessione (replicata) lo toglie ovunque
        w1.purge_sessions("A")
        assert "A" not in w1._holder_seen and "A" not in w2._holder_seen
    finally:
        rep1.uninstall()
        rep2.uninstall()


def test_processo_singolo_guardia_invariata(tmp_path):
    r = _router(tmp_path)
    x = _u(r, "K-ONE")
    r.note_session_success("A", x)
    r.note_session_success("B", x)
    assert r._dep_sess()[x][0] == "A"
    # detentore di A altrove -> B prende la proprieta' (come prima)
    r.note_session_success("A", _u(r, "K-TWO"))
    r.note_session_success("B", x)
    assert r._dep_sess()[x][0] == "B"


# ------------------------------------------------ 4 policy ctx_growth_keep_dep
def test_policy_ctx_growth_keep_dep_dichiarata_e_impostabile(tmp_path):
    assert Policy.from_dict({}).ctx_growth_keep_dep is True
    assert Policy.from_dict({"ctx_growth_keep_dep": False}).ctx_growth_keep_dep is False
    r = _router(tmp_path, policy={"ctx_growth_keep_dep": False})
    x = _u(r, "K-ONE")
    r.note_session_success("S", x)
    r.dep_sticky_set("S", x)
    assert r.initial_pick("test", G200, NEED, 150000, session_id="S", ctx_growth=True)["unique"] != x


# ------------------------------------------------- 5 crescita e breaker
@pytest.mark.parametrize("which", ["nessuno", "circuit", "circuit_off", "model"])
def test_crescita_rispetta_circuit_breaker_e_breaker_di_modello(tmp_path, which):
    r = _router(tmp_path)
    x = _u(r, "K-ONE")
    set_current_session("S")
    r.note_session_success("S", x)
    r.dep_sticky_set("S", x)
    if which in ("circuit", "circuit_off"):
        r._is_circuit_open = lambda u, _x=x: u == _x
        r.policy.circuit_breaker_enabled = which == "circuit"
    elif which == "model":
        r._model_blocked = lambda d, _x=x: d["unique"] == _x
    got = r.initial_pick("test", G200, NEED, 150000, session_id="S", ctx_growth=True)["unique"]
    assert (got == x) == (which in ("nessuno", "circuit_off"))


# ----------------------------------------------------- 6 _is_anthropic_dep
@pytest.mark.parametrize("base,model,exp", [
    ("https://api.anthropic.com/v1", "claude-test", True),
    ("https://api.anthropic.com", "qualcosa", True),
    ("api.anthropic.com/v1", "qualcosa", True),
    ("https://anthropic.com/v1", "qualcosa", True),
    ("https://proxy.test/v1", "claude-sonnet", True),
    ("https://api.z.ai/api/anthropic", "glm-4.6", False),
    ("https://api.moonshot.ai/anthropic", "kimi-k2", False),
    ("https://notanthropic.com/v1", "m", False),
    ("https://anthropic.com.evil.test/v1", "m", False),
    ("", "m", False),
])
def test_is_anthropic_dep_guarda_host_e_modello(base, model, exp):
    assert P._is_anthropic_dep({"api_base": base, "model": model}) is exp


def test_cache_control_automatico_non_su_compatibili_di_terzi():
    body = {"model": "x", "messages": [{"role": "system", "content": "S" * 50},
                                       {"role": "user", "content": "ciao"}]}
    zai = {"model": "glm-4.6", "api_base": "https://api.z.ai/api/anthropic",
           "api_key": "k", "api_style": "messages"}
    ant = dict(zai, model="claude-test", api_base="https://api.anthropic.com/v1")
    assert isinstance(P.translate_request("messages", dict(body), zai)["system"], str)
    out = P.translate_request("messages", dict(body), ant)
    assert out["system"][0]["cache_control"] == {"type": "ephemeral"}


# ------------------------------------------------- 7 audit sul payload inviato
def _msgs(sys="SYS", n_turns=4):
    out = [{"role": "system", "content": sys}]
    for i in range(n_turns):
        out.append({"role": "user", "content": f"u{i}"})
        out.append({"role": "assistant", "content": f"a{i}"})
    return out


def test_audit_inviato_registro_separato_e_pulizia_per_sessione(tmp_path):
    r = _router(tmp_path)
    assert r.audit_prefix_ex("S", _msgs()) == ("new", None)
    assert r.audit_prefix_sent("S", _msgs(sys="A"), "U-A") == ("new", None)
    assert r.audit_prefix_sent("S", _msgs(sys="B"), "U-B") == ("new", None)
    assert r.audit_prefix_sent("S", _msgs(sys="A", n_turns=5), "U-A") == ("ok", None)
    # il registro per-sessione non e' toccato (ne' chiavi composte ne' sfratti)
    assert set(r._prefix_fp) == {"S"}
    assert set(r._prefix_fp_sent) == {"S"} and set(r._prefix_fp_sent["S"]) == {"U-A", "U-B"}
    assert r.audit_prefix_ex("S", _msgs(n_turns=5)) == ("ok", None)
    assert {x.get("deployment") for x in r.prefix_fp_view("S")} == {None, "U-A", "U-B"}
    r.purge_sessions("S")
    assert "S" not in r._prefix_fp and "S" not in r._prefix_fp_sent
    assert r.prefix_fp_view("S") == []
    assert r.audit_prefix_sent("S", _msgs(), None) == ("skip", None)
    assert r.audit_prefix_sent(None, _msgs(), "U-A") == ("skip", None)
    assert not getattr(r, "_prefix_fp_sent", {}) and "S" not in r._prefix_fp


def test_audit_inviato_tetti_propri(tmp_path, monkeypatch):
    r = _router(tmp_path)
    monkeypatch.setattr(S, "PREFIX_SENT_SESS_CAP", 3)
    for i in range(S.PREFIX_SENT_DEPS_CAP + 3):
        r.audit_prefix_sent("S0", _msgs(), f"U-{i}")
    assert len(r._prefix_fp_sent["S0"]) == S.PREFIX_SENT_DEPS_CAP
    assert f"U-{S.PREFIX_SENT_DEPS_CAP + 2}" in r._prefix_fp_sent["S0"]     # restano i recenti
    for i in range(1, 6):
        r.audit_prefix_sent(f"S{i}", _msgs(), "U-A")
    assert len(r._prefix_fp_sent) == 3 and "S5" in r._prefix_fp_sent
    assert not r._prefix_fp                                  # per-sessione mai coinvolto
    # purge periodico: sessioni ferme oltre la finestra
    r._prefix_fp_sent["S5"]["U-A"] = (b"", "h", time.time() - 99999)
    r.purge_expired()
    assert "S5" not in r._prefix_fp_sent and "S4" in r._prefix_fp_sent


def test_audit_inviato_tetto_di_costo(tmp_path):
    r = _router(tmp_path)
    assert r.audit_prefix_sent("S", _msgs(), "U-A") == ("new", None)
    r._prefix_sent_ready = time.monotonic() + S.PREFIX_SENT_BURST_SEC + 5
    before = dict(r._prefix_fp_sent["S"])
    assert r.audit_prefix_sent("S", _msgs(sys="ALTRO"), "U-A") == ("throttled", None)
    assert r._prefix_fp_sent["S"] == before                  # saltato: registro intatto
    r._prefix_sent_ready = 0.0
    assert r.audit_prefix_sent("S", _msgs(sys="ALTRO", n_turns=5), "U-A") == ("identity", 0)
    assert r._prefix_sent_ready > 0.0


def _sent(name="nx_cache_audit_sent_total"):
    return dict(metrics.snapshot((name,)).get(name) or {})


def test_forwarder_audita_il_payload_inviato_per_tentativo(tmp_path, monkeypatch):
    r = _router(tmp_path)
    monkeypatch.setattr(gw_state, "router", r, raising=False)
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json=OK)

    fwd, dep = _fwd(handler), _dep()
    base, base_req = _sent(), _sent("nx_cache_audit_total")
    body = {"model": "g", "messages": _msgs()}
    _run(fwd.call(dep, dict(body), session="fq_1"))
    _run(fwd.call(dep, dict(body, messages=_msgs(n_turns=5)), session="fq_1"))
    m = _msgs(n_turns=6)
    m[3] = {"role": "user", "content": "riscritto"}
    _run(fwd.call(dep, dict(body, messages=m), session="fq_1"))
    now = _sent()
    delta = {k[0]: now[k] - base.get(k, 0) for k in now if now[k] - base.get(k, 0)}
    assert delta == {"new": 1, "ok": 1, "prefix": 1}
    assert _sent("nx_cache_audit_total") == base_req         # metrica distinta
    assert set(r._prefix_fp_sent["fq_1"]) == {dep["unique"]} and not r._prefix_fp
    assert seen[2]["messages"] == m                          # body mai toccato
    # senza sessione, o con l'audit spento da policy: niente
    r.policy.cache_prefix_audit = False
    _run(fwd.call(dep, dict(body), session="fq_2"))
    r.policy.cache_prefix_audit = True
    _run(fwd.call(dep, dict(body), session=None))
    assert _sent() == now and set(r._prefix_fp_sent) == {"fq_1"}


def test_forwarder_audit_non_solleva_mai(tmp_path, monkeypatch):
    class _Rotto:
        policy = Policy.from_dict({})

        def audit_prefix_sent(self, *a, **k):
            raise RuntimeError("boom")

    for router in (_Rotto(), None, object()):
        monkeypatch.setattr(gw_state, "router", router, raising=False)
        out = _run(_fwd(lambda req: httpx.Response(200, json=OK)).call(
            _dep(), {"model": "g", "messages": _msgs()}, session="fq_1"))
        assert out["choices"][0]["message"]["content"] == "ok"


def test_stream_audita_il_payload_inviato(tmp_path, monkeypatch):
    r = _router(tmp_path)
    monkeypatch.setattr(gw_state, "router", r, raising=False)

    def handler(req):
        return httpx.Response(200, content=SSE, headers={"content-type": "text/event-stream"})

    async def go():
        gen = await _fwd(handler).stream_response(
            _dep(), {"model": "g", "stream": True, "messages": _msgs()}, session="fq_1")
        async for _c in gen:
            pass

    _run(go())
    assert set(r._prefix_fp_sent["fq_1"]) == {"g__m__0"}


# ------------------------------------------------ 8 inject_identity: false
def test_inject_identity_false_restituisce_una_lista_nuova():
    msgs = [{"role": "system", "content": "mio"}, {"role": "user", "content": "ciao"}]
    data = {"messages": msgs}
    E.configure_estimate(adaptive=E._ESTIMATE_ADAPTIVE, shadow=E._ESTIMATE_SHADOW, identity=False)
    try:
        E.inject_identity(data, _dep())
        assert data["messages"] == msgs and data["messages"] is not msgs
        p2 = dict(data)                                      # copia superficiale (canary/gara)
        E.inject_identity(p2, _dep("g__m__1"))
        p2["messages"].append({"role": "user", "content": "solo qui"})
        assert len(data["messages"]) == 2
        vuoto = {}
        E.inject_identity(vuoto, _dep())
        assert "messages" not in vuoto
    finally:
        E.configure_estimate(adaptive=E._ESTIMATE_ADAPTIVE, shadow=E._ESTIMATE_SHADOW, identity=True)
