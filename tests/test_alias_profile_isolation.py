"""Un alias risolve e ripiega SOLO dentro il profilo di chi chiama.

Con due profili che hanno righe con lo stesso alias, la chiave del profilo B non
deve usare i deployment del profilo A. Il ripiego dentro il proprio profilo
(free compresi) resta invariato.
"""
from __future__ import annotations

import os
import tempfile

from app.config import GatewayConfig
from app.policy import Policy
from app.router import Router

_HEADER = ("commento,modello,provider,endpoint,data,context,max_input,"
           "priority,scrocco-llm-aaa,scrocco-llm-bbb,caps,alias\n")


def _router() -> Router:
    rows = [
        "a,paid-model,codex,https://go.test/v1,go,1000,500000,0,KA,KB,text,super\n",
        "b,free-model,groq,https://free.test/v1,free,128,128000,0,FA,FB,text,\n",
    ]
    d = tempfile.mkdtemp()
    p = os.path.join(d, "k.csv")
    with open(p, "w", encoding="utf-8") as f:
        f.write(_HEADER + "".join(rows))
    return Router(GatewayConfig(p, proxy_prefix="scrocco-llm-", seed=1),
                  Policy.from_dict({"capability_routing": {"model_capabilities": {}}}))


def _keys(router: Router, group: str) -> set[str]:
    return {d["api_key"] for d in router.config.groups[group]}


def test_gruppo_alias_contiene_solo_le_righe_del_profilo():
    r = _router()
    assert _keys(r, "scrocco-llm-aaa-super-go") == {"KA"}
    assert _keys(r, "scrocco-llm-bbb-super-go") == {"KB"}


def test_alias_nudo_risolve_nel_profilo_della_chiave():
    r = _router()
    for profile in ("aaa", "bbb"):
        group = r.resolve_group_for_request(
            "super", [], None, need=frozenset({"text"}), profile=profile)
        assert group == f"scrocco-llm-{profile}-super-go"


def test_ripiego_resta_nel_profilo_e_usa_i_free():
    r = _router()
    group = r.resolve_group_for_request(
        "super", [], None, need=frozenset({"text"}), profile="bbb")
    dep = r.pick_deployment(group)
    tried, keys = set(), []
    while dep is not None and dep["unique"] not in tried:
        tried.add(dep["unique"])
        keys.append(dep["api_key"])
        dep = r.fallback_next("bbb", dep, tried=tried, requested_group=group)
    assert keys == ["KB", "FB"]
