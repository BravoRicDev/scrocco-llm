"""Cache del provider e routing (pacchetto A).

A1 unique STABILE (hash di modello+provider+endpoint+chiave, non posizionale)
A2 guardia di sessione: la sessione attiva con cache calda tiene il dep
A3 crescita del contesto: si resta sul dep caldo finche' la sua finestra basta
A4 audit del prefisso: hash cumulativo per messaggio, solo prefisso comune
"""
import re
import time

import pytest

from app.config import GatewayConfig, remap_legacy_uniques, stable_dep_id
from app.policy import Policy
from app.router import Router
from app.session_ctx import set_current_session

HEAD = "commento,modello,provider,endpoint,data,context,max_input,priority,scrocco-llm-test,caps\n"
ROWS = [
    "t,m-a,groq,https://a.test/v1,free,64,200000,0,K-ONE,text\n",
    "t,m-a,groq,https://a.test/v1,free,64,200000,0,K-TWO,text\n",
    "t,m-b,nvidia,https://b.test/v1,free,64,64000,0,K-THREE,text\n",
    "t,m-big,nvidia,https://b.test/v1,free,200,400000,0,K-BIG,text\n",
    "t,m-go,groq,https://a.test/v1,,64,64000,0,K-ONE,text\n",
]
G64 = "scrocco-llm-test-64k"
G200 = "scrocco-llm-test-200k"


def _cfg(tmp_path, rows=ROWS, name="k.csv"):
    p = tmp_path / name
    p.write_text(HEAD + "".join(rows))
    return GatewayConfig(str(p), proxy_prefix="scrocco-llm-")


def _router(tmp_path, rows=ROWS, policy=None):
    return Router(_cfg(tmp_path, rows), Policy.from_dict(policy or {}))


def _by_key(cfg, group):
    return {d["api_key"]: d["unique"] for d in cfg.groups[group]}


def _u(r, key, group=G64, model=None):
    return next(d["unique"] for d in r.config.groups[group]
                if d["api_key"] == key and (model is None or d["model"].endswith(model)))


@pytest.fixture(autouse=True)
def _no_session():
    set_current_session(None)
    yield
    set_current_session(None)


# ------------------------------------------------------------------ A1
def test_unique_is_stable_hash_not_positional(tmp_path):
    cfg = _cfg(tmp_path)
    for deps in cfg.groups.values():
        for d in deps:
            assert re.fullmatch(r"k[0-9a-f]{8}(-\d+)?", d["unique"].rsplit("__", 1)[1])
            assert d["api_key"] not in d["unique"]          # mai la chiave in chiaro
    u = _by_key(cfg, G64)
    assert u["K-ONE"] != u["K-TWO"]                          # stesso modello, chiavi diverse
    assert u["K-ONE"].rsplit("__", 1)[1] == stable_dep_id("m-a", "groq", "https://a.test/v1/", "K-ONE")


def test_unique_survives_csv_changes(tmp_path):
    """Righe aggiunte/tolte spostano le POSIZIONI nel gruppo, non gli unique."""
    base = _by_key(_cfg(tmp_path), G64)
    extra = ["t,m-a,groq,https://a.test/v1,free,64,200000,0,K-%d,text\n" % i for i in range(9)]
    grown = _by_key(_cfg(tmp_path, extra + ROWS, "k2.csv"), G64)
    assert {k: grown[k] for k in base} == base
    shrunk = _by_key(_cfg(tmp_path, ROWS[1:], "k3.csv"), G64)
    assert shrunk == {k: v for k, v in base.items() if k != "K-ONE"}


def test_reload_keeps_session_state_on_the_same_key(tmp_path):
    r = _router(tmp_path)
    u = _u(r, "K-TWO")
    r.dep_sticky_set("S", u)
    extra = ["t,m-a,groq,https://a.test/v1,free,64,200000,0,K-%d,text\n" % i for i in range(9)]
    (tmp_path / "k.csv").write_text(HEAD + "".join(extra + ROWS))
    r.config.reload()
    assert len(r.config.groups[G64]) == len(ROWS) - 2 + 9
    assert r.config.deployment_by_unique(r.dep_sticky_get("S"))["api_key"] == "K-TWO"


def test_twin_rows_get_distinct_uniques(tmp_path):
    cfg = _cfg(tmp_path, [ROWS[0], ROWS[0]])
    us = [d["unique"] for d in cfg.groups[G64]]
    assert len(set(us)) == 2 and us[1] == us[0] + "-2"


def test_legacy_positional_state_is_remapped(tmp_path):
    cfg = _cfg(tmp_path)
    deps = cfg.groups[G64]
    old0 = "%s__%s__0" % (G64, deps[0]["unique"].split("__")[1])
    assert cfg.legacy_uniques[old0] == deps[0]["unique"]
    assert all(v.rsplit("__", 1)[1].startswith("k") for v in cfg.legacy_uniques.values())
    data = {"stats": {old0: {"ok_count": 3}, "altro": {"x": 1}},
            "sticky_dep": {"S": [old0, 1.0]}, "session_deps": {"S": [old0]}}
    out = remap_legacy_uniques(data, cfg.legacy_uniques)
    new0 = deps[0]["unique"]
    assert out["stats"] == {new0: {"ok_count": 3}, "altro": {"x": 1}}
    assert out["sticky_dep"]["S"] == [new0, 1.0] and out["session_deps"]["S"] == [new0]
    # gia' migrato: no-op; la voce col nome nuovo vince su quella vecchia
    assert remap_legacy_uniques(out, cfg.legacy_uniques) == out
    both = remap_legacy_uniques({new0: "nuovo", old0: "vecchio"}, cfg.legacy_uniques)
    assert both == {new0: "nuovo"}


# ------------------------------------------------------------------ A2
def test_active_session_keeps_its_warm_dep(tmp_path):
    r = _router(tmp_path)
    x = _u(r, "K-ONE")
    r.note_session_success("A", x)
    r.dep_sticky_set("A", x)
    # B ci arriva comunque (ultima spiaggia/gara) e ha successo: NON usurpa
    r.note_session_success("B", x)
    assert r._dep_sess()[x][0] == "A"
    assert x not in r._sess_deps().get("B", set())
    set_current_session("A")
    assert r.other_session_recent(x) is False               # A tiene lo sticky
    assert r.initial_pick("test", G64, frozenset({"text"}), 1000, session_id="A")["unique"] == x
    set_current_session("B")
    assert r.other_session_recent(x) is True                # B va altrove
    assert r.initial_pick("test", G64, frozenset({"text"}), 1000, session_id="B")["unique"] != x


def test_idle_owner_still_hands_over(tmp_path):
    """Proprietaria ferma oltre `warm_borrow_idle_sec`: trasferimento come prima."""
    r = _router(tmp_path)
    x = _u(r, "K-ONE")
    r.note_session_success("A", x)
    r._cache_ok()["A"] = (x, time.time() - 600)
    r.note_session_success("B", x)
    assert r._dep_sess()[x][0] == "B"


def test_owner_warm_elsewhere_hands_over(tmp_path):
    """La proprietaria ha la cache calda su un ALTRO dep: nessuna protezione."""
    r = _router(tmp_path)
    x, y = _u(r, "K-ONE"), _u(r, "K-TWO")
    r.note_session_success("A", x)
    r.note_session_success("A", y)
    r.note_session_success("B", x)
    assert r._dep_sess()[x][0] == "B" and r._dep_sess()[y][0] == "A"


# ------------------------------------------------------------------ A3
NEED = frozenset({"text"})


def test_growth_stays_on_warm_dep_while_window_fits(tmp_path):
    r = _router(tmp_path)
    x = _u(r, "K-ONE")                       # gruppo -64k, finestra 200000
    r.note_session_success("S", x)
    r.dep_sticky_set("S", x)
    # il contesto supera la dim 64k -> gruppo -200k, ma il modello regge
    assert r.initial_pick("test", G200, NEED, 150000, session_id="S", ctx_growth=True)["unique"] == x
    assert r.dep_sticky_get("S") == x
    # finestra non piu' sufficiente: si cambia
    got = r.initial_pick("test", G200, NEED, 250000, session_id="S", ctx_growth=True)
    assert got["api_key"] == "K-BIG"


def test_growth_not_applied_to_explicit_or_when_disabled(tmp_path):
    r = _router(tmp_path)
    x = _u(r, "K-ONE")
    r.note_session_success("S", x)
    r.dep_sticky_set("S", x)
    assert r.initial_pick("test", G200, NEED, 150000, session_id="S")["unique"] != x
    r2 = _router(tmp_path)
    r2.policy.ctx_growth_keep_dep = False
    r2.note_session_success("S", x)
    r2.dep_sticky_set("S", x)
    assert r2.initial_pick("test", G200, NEED, 150000, session_id="S", ctx_growth=True)["unique"] != x


def test_growth_skips_dead_or_foreign_dep(tmp_path):
    r = _router(tmp_path)
    x = _u(r, "K-ONE")
    r.note_session_success("S", x)
    r.dep_sticky_set("S", x)
    r._cooldown[x] = time.time() + 600
    assert r.initial_pick("test", G200, NEED, 150000, session_id="S", ctx_growth=True)["unique"] != x


def test_growth_moves_to_same_model_and_key_in_bigger_group(tmp_path):
    rows = [
        "t,m-a,groq,https://a.test/v1,free,64,64000,0,K-ONE,text\n",
        "t,m-a,groq,https://a.test/v1,free,200,400000,0,K-TWO,text\n",
        "t,m-a,groq,https://a.test/v1,free,200,400000,0,K-ONE,text\n",
        "t,m-big,nvidia,https://b.test/v1,free,200,400000,0,K-BIG,text\n",
        "t,m-big,nvidia,https://b.test/v1,free,200,400000,0,K-BIG2,text\n",
        "t,m-big,nvidia,https://b.test/v1,free,200,400000,0,K-BIG3,text\n",
    ]
    r = _router(tmp_path, rows)
    x = _u(r, "K-ONE", G64)
    twin = _u(r, "K-ONE", G200)
    r.note_session_success("S", x)
    r.dep_sticky_set("S", x)
    for _ in range(5):                       # deterministico, non frutto del pick
        r.dep_sticky_set("S", x)
        r._cache_ok()["S"] = (x, time.time())
        assert r.initial_pick("test", G200, NEED, 100000, session_id="S", ctx_growth=True)["unique"] == twin
    assert r.dep_sticky_get("S") == twin


# ------------------------------------------------------------------ A4
def _msgs(sys="SYS", n_turns=4):
    out = [{"role": "system", "content": sys}]
    for i in range(n_turns):
        out.append({"role": "user", "content": f"u{i}"})
        out.append({"role": "assistant", "content": f"a{i}"})
    return out


def test_audit_growing_history_is_ok(tmp_path):
    """La history che cresce (frontiera che avanza) NON e' una mutazione."""
    r = _router(tmp_path)
    assert r.audit_prefix_ex("S", _msgs(n_turns=2)) == ("new", None)
    for n in range(3, 40):
        assert r.audit_prefix_ex("S", _msgs(n_turns=n)) == ("ok", None)


def test_audit_reports_first_changed_message(tmp_path):
    r = _router(tmp_path)
    r.audit_prefix("S", _msgs(n_turns=6))
    m = _msgs(n_turns=8)
    m[5] = {"role": "user", "content": "riscritto"}
    assert r.audit_prefix_ex("S", m) == ("prefix", 5)
    # coda del turno prima toccata (es. reasoning tolto dall'ultimo assistant)
    m2 = [dict(x) for x in m] + [{"role": "user", "content": "nuovo"}]
    m2[len(m) - 1] = {"role": "assistant", "content": "senza reasoning"}
    assert r.audit_prefix_ex("S", m2) == ("prefix", len(m) - 1)
    assert r.audit_prefix_ex("S", m2 + [{"role": "user", "content": "x"}]) == ("ok", None)


def test_audit_identity_and_shrink(tmp_path):
    r = _router(tmp_path)
    r.audit_prefix("S", _msgs(n_turns=6))
    assert r.audit_prefix_ex("S", _msgs(sys="ALTRO", n_turns=7)) == ("identity", 0)
    # history accorciata dal client: si confronta il prefisso comune
    assert r.audit_prefix_ex("S", _msgs(sys="ALTRO", n_turns=2)) == ("ok", None)
    assert r.audit_prefix("S", _msgs(sys="ALTRO", n_turns=2), 3) == "ok"   # boundary ignorato


def test_audit_per_deployment_registers_are_independent(tmp_path):
    r = _router(tmp_path)
    a, b = _msgs(sys="dep-A"), _msgs(sys="dep-B")
    assert r.audit_prefix("S", a, unique="U-A") == "new"
    assert r.audit_prefix("S", b, unique="U-B") == "new"
    assert r.audit_prefix("S", a + [{"role": "user", "content": "x"}], unique="U-A") == "ok"
    assert r.audit_prefix("S", b, unique="U-B") == "ok"
    rows = r.prefix_fp_view("S")
    assert {x.get("deployment") for x in rows} == {"U-A", "U-B"}
    assert all(x["session_id"] == "S" and x["messages"] >= 9 for x in rows)
