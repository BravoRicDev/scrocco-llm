"""Sessions mixin (estratto verbatim da router.py, refactor Phase 4).

[IT] Sessioni sticky, holder di deployment/gruppo, helper cache-aware e note di
attivita'/richiesta per sessione. Codice spostato senza modifiche.
[EN] Sticky sessions, deployment/group holders, cache-aware helpers and
per-session activity/request notes. Verbatim move. See docs/ROUTING.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time

from ..opencode_gate import (dep_usable as _dep_usable,
                             opencode_cautious_request)
from ..policy import policy_float, policy_int
from ..session_ctx import current_session
from .evict import SESSION_MAP_CAP, drop_expired, entry_ts, evict_oldest, fingerprint_ts
from .lazy import lazy_dict

# AUDIT prefisso sul payload REALMENTE inviato (per sessione+deployment):
# registro a parte `sessione -> {unique: impronta}` con tetti propri, cosi' le
# voci per-tentativo non sfrattano quelle per-sessione e la pulizia per
# sessione le toglie con un solo pop.
PREFIX_SENT_SESS_CAP = 1024
PREFIX_SENT_DEPS_CAP = 4
# Costo: l'hash e' sincrono (misurato 17-21 ms su 1,6 MB di messaggi) e qui si
# paga a ogni TENTATIVO. Tetto a ciclo di lavoro: ogni audit "prenota" 50 volte
# il proprio costo (=> al piu' ~2% del tempo dell'event loop a regime), con
# 0,5 s di raffica libera; oltre, il tentativo non viene misurato
# ('throttled'). Saltare un tentativo non falsa i successivi: il confronto e'
# sempre con l'ultima impronta registrata, sul solo prefisso comune.
PREFIX_SENT_COST_RATIO = 50.0
PREFIX_SENT_BURST_SEC = 0.5

log = logging.getLogger("nx.router")


class SessionMixin:
    def _is_go_group(self, g: str | None) -> bool:
        """True se `g` e' il bucket -go."""
        suf = getattr(self.config, "go_suffix", None) or "-go"
        return bool(g) and str(g).endswith(suf)

    def _last_go_map(self) -> dict:
        return lazy_dict(self, "_last_go")

    def last_go(self, session_id: str | None = None,
                allow_cooled: bool = False) -> str | None:
        """Ultimo dep del bucket -go che ha servito con successo la sessione.
        Da riusare quando la scala ARRIVA a -go (dopo aver giocato tutte le
        carte free/zen): il provider ha potenzialmente ancora cache integra.
        `allow_cooled=True` per lo step dei -go "stantii" (in cooldown)."""
        sid = session_id or current_session()
        if not sid:
            return None
        d = self._last_go_map()
        ent = d.get(sid)
        if not ent:
            return None
        unique, ts = ent
        ttl = policy_float(self.policy, "go_stick_ttl_sec", 600)
        if time.time() - ts > ttl:
            d.pop(sid, None)
            return None
        dep = self.config.deployment_by_unique(unique)
        if dep is None or not self._is_go_group(dep.get("group")):
            d.pop(sid, None)
            return None
        if self.is_retired(unique):
            return None
        if not allow_cooled and self.is_cooled_down(unique):
            return None
        return unique

    # ------------------------------------------------- rimborso latenza (-go)
    def _sess_turns_map(self) -> dict:
        return lazy_dict(self, "_session_turns")

    def note_session_turn(self, session_id: str | None) -> bool:
        """Conta un turno della sessione e dice se va servito in -go.

        Ritorna True se il turno corrente e' coperto dal "rimborso latenza"
        (n < go_until): va instradato al bucket -go come se il client l'avesse
        chiesto. Il conteggio avviene QUI, all'atterraggio (una volta per
        richiesta)."""
        sid = session_id or current_session()
        if not sid:
            return False
        d = self._sess_turns_map()
        ent = d.get(sid)
        if ent is None:
            ent = {"n": 0, "go_until": 0}
            d[sid] = ent
        n = int(ent.get("n") or 0)
        gu = int(ent.get("go_until") or 0)
        go = n < gu
        ent["n"] = n + 1
        ent["ts"] = time.time()
        if go:
            log.info("🎁 [go-refund] %s: turno %d servito in -go "
                     "(rimborso: n < go_until=%d, restano %d)",
                     sid, n + 1, gu, gu - (n + 1))
        if len(d) > 4096:
            _ttl = self._warm_ttl() * 4
            _now = time.time()
            for s, e in list(d.items()):
                if _now - float(e.get("ts") or 0) > _ttl:
                    d.pop(s, None)
        return go

    def _add_go_turns(self, sid: str, refund: int, extra: str = "") -> int:
        """Accredita `refund` turni -go alla sessione (`go_until = max(prev,
        n + refund)`, mai ridotto). Ritorna i turni accreditati (0 se <= 0)."""
        if refund <= 0:
            return 0
        d = self._sess_turns_map()
        ent = d.get(sid)
        if ent is None:
            ent = {"n": 0, "go_until": 0}
            d[sid] = ent
        n = int(ent.get("n") or 0)
        target = n + refund
        prev = int(ent.get("go_until") or 0)
        if target > prev:
            ent["go_until"] = target
            ent["ts"] = time.time()
            log.info("🎁 [go-refund] %s: +%d turni -go (%sgo_until=%d)",
                     sid, refund, extra, target)
        return refund

    def grant_go_refund(self, session_id: str | None) -> int:
        """Concede il rimborso latenza: `go_until = max(go_until, n + refund)`
        con `refund = clamp(round(pct% * n), min, max)`. Ritorna i turni
        regalati (0 se disabilitato o sessione assente)."""
        if not getattr(self.policy, "go_refund_enabled", True):
            return 0
        sid = session_id or current_session()
        if not sid:
            return 0
        d = self._sess_turns_map()
        n = int((d.get(sid) or {}).get("n") or 0)
        pct = policy_float(self.policy, "go_refund_pct", 20, falsy=0)
        lo = policy_int(self.policy, "go_refund_min_turns", 5, falsy=0)
        hi = policy_int(self.policy, "go_refund_max_turns", 20, falsy=0)
        refund = max(lo, min(hi, int(round(pct / 100.0 * n))))
        return self._add_go_turns(sid, refund, "n=%d, pct=%.0f%%, " % (n, pct))

    def grant_go_refund_fb(self, session_id: str | None, fb: int) -> int:
        """Regala turni -go per i fallback attraversati dalla richiesta:
        `turns = clamp(floor(fb_per_fallback * fb), fb_min_turns,
        fb_max_turns)`. Ritorna i turni accreditati (0 se disabilitato,
        `fb <= 0`, `per <= 0` o sessione assente)."""
        if not getattr(self.policy, "go_refund_enabled", True):
            return 0
        if not getattr(self.policy, "go_refund_fb_enabled", True):
            return 0
        sid = session_id or current_session()
        if not sid:
            return 0
        try:
            n_fb = int(fb)
        except (TypeError, ValueError):
            return 0
        if n_fb <= 0:
            return 0
        per = policy_float(self.policy, "go_refund_fb_per_fallback", 0.5, falsy=0)
        if per <= 0:
            return 0
        lo = policy_int(self.policy, "go_refund_fb_min_turns", 1, falsy=0)
        hi = policy_int(self.policy, "go_refund_fb_max_turns", 3, falsy=0)
        refund = max(lo, min(hi, int(n_fb * per)))
        return self._add_go_turns(sid, refund, "fb=%d, " % n_fb)

    def go_refund_status(self, session_id: str | None = None) -> dict:
        sid = session_id or current_session()
        ent = (self._sess_turns_map().get(sid) if sid else None) or {}
        n = int(ent.get("n") or 0)
        gu = int(ent.get("go_until") or 0)
        return {"session": sid, "turns": n, "go_until": gu,
                "active": n < gu, "refund_left": max(0, gu - n)}

    def sticky_get(self, session_id: str) -> str | None:
        entry = self._sticky.get(session_id)
        if not entry:
            return None
        target, ts = entry
        if time.time() - ts > self.policy.sticky_ttl_sec:
            log.debug("[sticky] %s group_sticky TTL scaduto (%.0fs > %ds), rilasciato", session_id, time.time() - ts, self.policy.sticky_ttl_sec)
            self._sticky.pop(session_id, None)
            return None
        log.debug("[sticky] %s group_sticky valido: %s", session_id, target)
        return target

    def sticky_set(self, session_id: str, target: str) -> None:
        log.debug("[sticky] %s group_sticky impostato: %s", session_id, target)
        self._sticky[session_id] = (target, time.time())

    def sticky_release(self, session_id: str) -> bool:
        return self._sticky.pop(session_id, None) is not None

    def sticky_release_all(self) -> list[str]:
        released = list(self._sticky)
        self._sticky.clear()
        return released

    def dep_sticky_get(self, session_id: str) -> str | None:
        """Ritorna l'unique del deployment sticky per questa sessione."""
        entry = self._sticky_dep.get(session_id)
        if not entry:
            return None
        unique, ts = entry
        if time.time() - ts > self.policy.sticky_ttl_sec:
            log.debug("[sticky] %s dep_sticky TTL scaduto (%.0fs > %ds), rilasciato", session_id, time.time() - ts, self.policy.sticky_ttl_sec)
            self._sticky_dep.pop(session_id, None)
            return None
        dep = self.config.deployment_by_unique(unique)
        if opencode_cautious_request() and not self._is_go_group(
                (dep or {}).get("group")):
            # Spoofato in cautela: unico aggancio ammesso = stesso dep -go
            # (cache). Nessun'altra casistica.
            return None
        log.debug("[sticky] %s dep_sticky valido: %s", session_id, unique)
        return unique

    def dep_sticky_set(self, session_id: str, unique: str) -> None:
        log.debug("[sticky] %s dep_sticky impostato: %s", session_id, unique)
        self._sticky_dep[session_id] = (unique, time.time())

    def dep_sticky_release(self, session_id: str) -> None:
        self._sticky_dep.pop(session_id, None)

    def sticky_handoff(self, session_id: str | None,
                       nxt: dict | None) -> bool:
        """Warm handoff dello sticky quando un failover atterra su `nxt`.

        Se la sessione era sticky su un deployment della STESSA famiglia di
        `nxt`, sposta lo sticky su `nxt`: la richiesta successiva riparte gia'
        warm (stessa cache key/prefix del provider) invece di ripartire da un
        deployment freddo scelto a caso. Ritorna True se lo sticky e' stato
        spostato."""
        if not session_id or not nxt:
            return False
        if not getattr(self.policy, "sticky_handoff_same_family", True):
            return False
        target = nxt.get("unique")
        if not target:
            return False
        try:
            old = self.dep_sticky_get(session_id)
        except Exception:                       # mai bloccare il failover
            return False
        if not old or old == target:
            return False
        try:
            old_dep = self.config.deployment_by_unique(old)
        except Exception:
            old_dep = None
        fam = nxt.get("family")
        if old_dep and fam and old_dep.get("family") == fam:
            self.dep_sticky_set(session_id, target)
            log.info("[sticky-handoff] %s -> %s (stessa famiglia %s)",
                     old, target, fam)
            return True
        return False

    def _cap_sticky_key(self, session_id: str, need: frozenset[str] | None) -> str:
        """Chiave per lo sticky per-capability: session_id + sorted caps."""
        cap_str = ",".join(sorted(need)) if need else "_text"
        return f"{session_id}|{cap_str}"

    def dep_cap_sticky_get(self, session_id: str, need: frozenset[str] | None) -> str | None:
        """Ritorna l'unique sticky per la specifica capability richiesta."""
        if not getattr(self.policy, "deployment_sticky_per_capability", False):
            return None
        key = self._cap_sticky_key(session_id, need)
        entry = self._sticky_dep.get(key)
        if not entry:
            return None
        unique, ts = entry
        if time.time() - ts > self.policy.sticky_ttl_sec:
            self._sticky_dep.pop(key, None)
            return None
        dep = self.config.deployment_by_unique(unique)
        if opencode_cautious_request() and not self._is_go_group(
                (dep or {}).get("group")):
            return None
        log.debug("[cap-sticky] %s key=%s riuso %s", session_id, key, unique)
        return unique

    def dep_cap_sticky_set(self, session_id: str, need: frozenset[str] | None, unique: str) -> None:
        if not getattr(self.policy, "deployment_sticky_per_capability", False):
            return
        key = self._cap_sticky_key(session_id, need)
        log.debug("[cap-sticky] %s key=%s -> %s", session_id, key, unique)
        self._sticky_dep[key] = (unique, time.time())

    def dep_cap_sticky_release(self, session_id: str, need: frozenset[str] | None) -> None:
        if not getattr(self.policy, "deployment_sticky_per_capability", False):
            return
        key = self._cap_sticky_key(session_id, need)
        self._sticky_dep.pop(key, None)

    def _dep_sess(self) -> dict:
        """Accessor lazy della mappa inversa unique -> (session, ts) usata
        dalla SESSION-DEP GUARD (protegge i Router 'nudi' dei test)."""
        return lazy_dict(self, "_dep_last_session")

    def _sess_deps(self) -> dict:
        """Accessor lazy dell'indice inverso session -> set(unique) posseduti
        (protetto per i Router 'nudi' dei test)."""
        return lazy_dict(self, "_session_deps")

    def _sess_slow(self) -> dict:
        """Accessor lazy dell'indice session -> {unique: ts} dei free-dims
        'lenti per la stessa sessione' (protetto per i Router 'nudi')."""
        return lazy_dict(self, "_session_slow")

    def _sess_slow_timer(self) -> dict:
        """Marchi 'lento' emessi dal TIMER della gara lenta (non dalla
        euristica F1). Si ripuliscono solo con un successo ASSOLUTAMENTE
        rapido (< soglia gara lenta): un dep che a 107s e' "normale per la
        sua baseline" non deve riprendere la prima posizione della warm."""
        return lazy_dict(self, "_session_slow_timer")

    def _slow_timer_flagged(self, unique: str,
                            session_id: str | None = None) -> bool:
        """True se `unique` porta il flag del TIMER della gara lenta (>45s)
        per questa sessione (non scaduto). E' il SOLO flag che decide i
        blocchi del warm pool (propri/prestati/lenti); hard/soft di
        `_sess_slow` restano fuori da quella partizione."""
        if not unique:
            return False
        sid = session_id or current_session()
        if not sid:
            return False
        tm = self._sess_slow_timer().get(sid)
        if not tm or unique not in tm:
            return False
        if time.time() - float(tm[unique]) > self._warm_ttl():
            tm.pop(unique, None)
            return False
        return True

    def ctx_boundary_floor(self, session_id: str | None) -> int:
        """Frontiera MASSIMA gia' applicata (con stub/dedup reali) a questa
        sessione: compact_tool_outputs non deve mai retrocedere sotto questo
        valore, cosi' i byte di prefisso gia' compressi restano stabili
        anche ruotando su un deployment con finestra piu' piccola.
        TTL = guard di sessione; cap 4096 sessioni."""
        if not session_id:
            return 0
        d = getattr(self, "_ctx_frontier", None)
        if not d:
            return 0
        rec = d.get(session_id)
        if rec is None:
            return 0
        b, ts = rec
        if time.time() - ts > self._guard_sec():
            d.pop(session_id, None)
            return 0
        return int(b)

    def note_compact_boundary(self, session_id: str | None,
                              boundary: int | None) -> None:
        """Registra la frontiera APPLICATA (solo quando il report e'
        changed=True): monotona in avanti per la sessione."""
        if not session_id or not boundary:
            return
        try:
            b = int(boundary)
        except (TypeError, ValueError):
            return
        d = getattr(self, "_ctx_frontier", None)
        if d is None:
            d = {}
            self._ctx_frontier = d
        cur = d.get(session_id)
        if cur is not None and cur[0] >= b:
            d[session_id] = (cur[0], time.time())   # solo refresh TTL
            return
        d[session_id] = (b, time.time())
        if len(d) > SESSION_MAP_CAP:
            drop_expired(d, entry_ts, time.time(), max(1.0, float(self._guard_sec())))
            evict_oldest(d, entry_ts)

    def audit_prefix(self, session_id: str | None, messages,
                     boundary: int | None = None, *,
                     unique: str | None = None) -> str:
        """Vedi `audit_prefix_ex`: ritorna solo il motivo. `boundary` e'
        accettato per compatibilita' e ignorato (niente piu' frontiera mobile)."""
        return self.audit_prefix_ex(session_id, messages, unique=unique)[0]

    def audit_prefix_ex(self, session_id: str | None, messages, *,
                        unique: str | None = None) -> tuple[str, int | None]:
        """Audit del prefisso con HASH CUMULATIVO PER MESSAGGIO.

        Per ogni messaggio i>=1 si tiene c_i = H(c_{i-1} + H(messaggio_i))
        (8 byte); il system [0] ha la sua impronta a parte. Fra due turni si
        confronta SOLO il prefisso comune (i primi min(n_prima, n_adesso)
        messaggi): una history che e' soltanto cresciuta da' 'ok', senza i
        falsi positivi della vecchia impronta su `[1:boundary]` (la frontiera
        avanzava e l'hash cambiava a prefisso intatto).

        Va chiamata sul payload REALMENTE inviato a monte (dopo le mutazioni).
        Con `unique` il confronto e' per (sessione, deployment): e' la forma
        per il punto d'invio per-tentativo; senza, e' per sessione.

        Ritorna (motivo, indice): 'new' (prima vista), 'ok' (prefisso comune
        identico: la cache a monte E' riusabile), 'identity' (cambiato SOLO
        il system: siamo noi, rotazione/inject_identity), 'prefix' (cambiato
        il corpo: ctxcompact/histnorm o riscrittura del client), 'skip' (non
        calcolabile). `indice` = primo messaggio divergente ('identity' -> 0),
        altrimenti None. Funzione pura dei byte: nessun effetto su routing."""
        if not session_id or not isinstance(messages, list) or len(messages) < 2:
            return "skip", None
        try:
            sysb = json.dumps(messages[0] if isinstance(messages[0], dict) else None,
                              sort_keys=True, separators=(",", ":"), default=str)
            h_sys = hashlib.sha256(sysb.encode("utf-8", errors="replace")).hexdigest()[:16]
            chain = bytearray()
            cur = b""
            for m in messages[1:]:
                mb = json.dumps(m, sort_keys=True, separators=(",", ":"), default=str)
                cur = hashlib.sha256(
                    cur + hashlib.sha256(mb.encode("utf-8", errors="replace")).digest()).digest()[:8]
                chain += cur
            body = bytes(chain)
        except Exception:                       # noqa: BLE001
            return "skip", None
        now = time.time()
        reg = getattr(self, "_prefix_fp", None)
        if reg is None:
            reg = {}
            self._prefix_fp = reg
        key = session_id
        if unique:
            reg = lazy_dict(self, "_prefix_fp_sent").setdefault(session_id, {})
            key = unique
        prev = reg.get(key)
        if prev is not None and (now - prev[2] > self._guard_sec()
                                 or not isinstance(prev[0], (bytes, bytearray))):
            prev = None
        idx: int | None = None
        if prev is None:
            reason = "new"
        else:
            n = min(len(prev[0]), len(body)) // 8      # messaggi comuni (dopo il system)
            same_body = n == 0 or prev[0][(n - 1) * 8:n * 8] == body[(n - 1) * 8:n * 8]
            if same_body and prev[1] == h_sys:
                reason = "ok"
            elif same_body:
                reason, idx = "identity", 0
            else:
                reason = "prefix"
                # la catena e' cumulativa: dopo la prima divergenza resta
                # diversa -> ricerca binaria del primo messaggio cambiato.
                lo, hi = 0, n - 1
                while lo < hi:
                    mid = (lo + hi) // 2
                    if prev[0][mid * 8:mid * 8 + 8] == body[mid * 8:mid * 8 + 8]:
                        lo = mid + 1
                    else:
                        hi = mid
                idx = lo + 1
        reg[key] = (body, h_sys, now)
        if unique:
            evict_oldest(reg, fingerprint_ts, PREFIX_SENT_DEPS_CAP)
            sent = self._prefix_fp_sent
            if len(sent) > PREFIX_SENT_SESS_CAP:
                _last = lambda m: max((r[2] for r in m.values()), default=0.0)  # noqa: E731
                drop_expired(sent, _last, now, self._guard_sec())
                evict_oldest(sent, _last, PREFIX_SENT_SESS_CAP)
        elif len(reg) > SESSION_MAP_CAP:
            drop_expired(reg, fingerprint_ts, now, self._guard_sec())
            evict_oldest(reg, fingerprint_ts)
        return reason, idx

    def audit_prefix_sent(self, session_id: str | None, messages,
                          unique: str | None) -> tuple[str, int | None]:
        """`audit_prefix_ex` per (sessione, deployment) al PUNTO D'INVIO, con
        tetto di costo (vedi `PREFIX_SENT_COST_RATIO`): 'throttled' se il
        budget di tempo e' esaurito, 'skip' senza sessione o deployment."""
        if not session_id or not unique:
            return "skip", None
        t0 = time.monotonic()
        ready = max(getattr(self, "_prefix_sent_ready", 0.0), t0)
        if ready - t0 > PREFIX_SENT_BURST_SEC:
            return "throttled", None
        res = self.audit_prefix_ex(session_id, messages, unique=unique)
        self._prefix_sent_ready = ready + (
            time.monotonic() - t0) * PREFIX_SENT_COST_RATIO
        return res

    def _refresh_session(self, session_id: str, now: float | None = None) -> None:
        """Rinnova l'ownership di TUTTI i deployment ancora posseduti dalla
        sessione: finché la sessione e' viva i suoi dep recenti non decadono.
        Un dep gia' scaduto (o preso da un'altra sessione) NON viene
        resuscitato: esce dal set (dopo 15 min di silenzio tutto torna libero)."""
        if not getattr(self.policy, "session_dep_guard_enabled", True):
            return
        if not session_id:
            return
        now = time.time() if now is None else now
        guard = self._guard_sec()
        owned = self._sess_deps().get(session_id)
        if not owned:
            return
        d = self._dep_sess()
        for u in list(owned):
            ent = d.get(u)
            if not ent or ent[0] != session_id:
                owned.discard(u)          # preso da altri/rimosso
                continue
            if now - ent[1] > guard:
                owned.discard(u)          # già decaduto: non resuscitare
                continue
            d[u] = (session_id, now)
        if not owned:
            self._sess_deps().pop(session_id, None)

    def note_session_activity(self, session_id: str | None) -> None:
        """Segnala che la sessione ha USATO il servizio (richiesta in arrivo):
        rinfresca l'ownership di tutti i suoi dep, cosi' una sessione lunga
        che ruota/va in cooldown/si risveglia se li tiene 'tutti in tasca'
        invece di lasciarli decadere dopo il singolo uso."""
        if not session_id:
            return
        self._refresh_session(session_id)

    def _note_dep_session(self, session_id: str, unique: str) -> None:
        """Registra l'ultima sessione che ha servito con SUCCESSO `unique`.
        SOLO bucket free-dims (mai -go/-fallback ne' gruppi capacita'): la
        guardia serve a smorzare i rate-limit per-chiave delle key free."""
        if not getattr(self.policy, "session_dep_guard_enabled", True):
            return
        dep = self.config.deployment_by_unique(unique)
        if dep is None:
            return
        g = dep.get("group", "")
        if self.config.group_caps.get(g) is not None \
                or self._is_renewal_bucket(g):
            return
        now = time.time()
        d = self._dep_sess()
        if self._owner_keeps_dep(session_id, unique, now):
            # Un'ALTRA sessione attiva ha qui la cache calda: il successo di
            # questa sessione (ultima spiaggia, gara, unique esplicito) NON
            # le toglie la proprieta'. Al prossimo turno la guardia manda
            # QUESTA sessione su un altro candidato; l'altra tiene lo sticky.
            self._refresh_session(session_id, now)
            return
        d[unique] = (session_id, now)
        self._sess_deps().setdefault(session_id, set()).add(unique)
        # rinnova anche gli altri dep posseduti: la sessione e' viva.
        self._refresh_session(session_id, now)
        if len(d) > 8192:
            _ttl = self._guard_sec() * 4
            for k, (_s, ts) in list(d.items()):
                if now - ts > _ttl:
                    d.pop(k, None)

    def _owner_keeps_dep(self, session_id: str, unique: str,
                         now: float | None = None) -> bool:
        """True se `unique` appartiene a un'ALTRA sessione ATTIVA con la
        cache calda proprio li': ne e' la proprietaria (guardia viva) e il
        suo detentore cache (ultimo successo) e' `unique`, da meno di
        `warm_borrow_idle_sec` (oltre, il dep e' "in disuso" e si presta/
        trasferisce come prima). In quel caso un successo di `session_id`
        non deve usurpare la proprieta'."""
        ent = self._dep_sess().get(unique)
        if not ent:
            return False
        owner, ts = ent
        if not owner or owner == session_id:
            return False
        now = time.time() if now is None else now
        win = self._guard_sec()
        if (now - ts) >= win:
            return False
        if getattr(self.policy, "warm_borrow_enabled", True):
            win = min(win, policy_float(self.policy, "warm_borrow_idle_sec",
                                        240.0, falsy=0.0))
        if self._dep_idle_age(unique, now) >= win:
            return False                           # deployment fermo: si presta
        hold = self._cache_ok().get(owner)
        if not hold:
            # Multi-worker: la sessione e' servita da un ALTRO worker, il
            # suo detentore arriva replicato (`_note_holder`).
            hold = lazy_dict(self, "_holder_seen").get(owner)
        return bool(hold and hold[0] == unique and (now - hold[1]) < win)

    def _note_holder(self, session_id: str, unique: str) -> None:
        """Detentore cache della sessione, REPLICATO fra i worker
        (app/cluster.py): `_session_last_ok` resta per-sessione sul worker
        che la serve, ma `_owner_keeps_dep` decide su stato indicizzato per
        deployment e deve vedere lo stesso detentore su TUTTI i worker,
        altrimenti ognuno conclude "proprietaria la mia sessione". Mappa a
        parte (solo per quella guardia): non entra in holder/sticky/admin ne'
        nello stato salvato."""
        d = lazy_dict(self, "_holder_seen")
        now = time.time()
        d[session_id] = (unique, now)
        if len(d) > 4096:
            _ttl = self._guard_sec()
            for k, (_u, ts) in list(d.items()):
                if now - ts > _ttl:
                    d.pop(k, None)

    def other_session_recent(self, unique: str) -> bool:
        """True se `unique` e' stato servito con successo da un'ALTRA
        sessione meno di session_dep_guard_sec fa. False se la guardia e'
        spenta, se non c'e' una sessione corrente, o se l'ultima che l'ha
        usato e' la sessione stessa."""
        if not getattr(self.policy, "session_dep_guard_enabled", True):
            return False
        sid = current_session()
        if not sid:
            return False
        ent = self._dep_sess().get(unique)
        if not ent:
            return False
        other, ts = ent
        if not other or other == sid:
            return False
        return (time.time() - ts) < self._guard_sec()

    def note_session_success(self, session_id: str | None,
                             unique: str | None,
                             latency_ms: float | None = None,
                             ctx_est: int | None = None,
                             kind: str = "total") -> None:
        """Ricorda l'ultimo deployment che ha servito con SUCCESSO la
        sessione (detentore cache) + l'inverso per la SESSION-DEP GUARD.
        Con `latency_ms` sopra soglia marca il dep come 'lento per la
        sessione' (hard); con latenza intermedia e `ctx_est` pesante marca
        soft (demote solo per richieste pesanti). `kind` dice COSA vale
        quella latenza ('total' o 'ttft') per il confronto relativo col
        bucket. In-memory."""
        if not session_id or not unique:
            return
        self._note_dep_session(session_id, unique)
        self._note_session_slow(session_id, unique, latency_ms, ctx_est, kind)
        _lg = self.config.deployment_by_unique(unique)
        if _lg is not None and self._is_go_group(_lg.get("group")):
            # Ultimo -go usato: verra' riusato quando la scala torna a -go.
            self._last_go_map()[session_id] = (unique, time.time())
        if not getattr(self.policy, "cache_aware_enabled", True):
            return
        d = self._cache_ok()
        d[session_id] = (unique, time.time())
        self._note_holder(session_id, unique)
        if len(d) > 4096:
            _ttl = float(getattr(self.policy, "cache_holder_ttl_sec",
                                 3600) or 3600)
            _now = time.time()
            for k, (_u, ts) in list(d.items()):
                if _now - ts > _ttl:
                    d.pop(k, None)

    def session_holder(self, session_id: str | None = None,
                       ttl: float | None = None) -> str | None:
        sid = session_id or current_session()
        if not sid:
            return None
        d = self._cache_ok()
        ent = d.get(sid)
        if not ent:
            return None
        unique, ts = ent
        ttl = float(ttl if ttl is not None else
                    (getattr(self.policy, "cache_holder_ttl_sec", 3600)
                     or 3600))
        if time.time() - ts > ttl:
            d.pop(sid, None)
            return None
        dep = self.config.deployment_by_unique(unique)
        if opencode_cautious_request() and not self._is_go_group(
                (dep or {}).get("group")):
            # Spoofato in cautela: detentore cache solo per -go.
            return None
        return unique

    def cache_holder(self, session_id: str | None = None,
                     need: frozenset[str] | None = None,
                     ctx: int | None = None,
                     ttl: float | None = None) -> dict | None:
        """Detentore cache per la sessione, se ancora valido. `ttl` opzionale
        per accorciare la validita' (nel bucket -go si usa `go_stick_ttl_sec`)."""
        if not getattr(self.policy, "cache_aware_enabled", True):
            return None
        unique = self.session_holder(session_id, ttl=ttl)
        if not unique:
            return None
        dep = self.config.deployment_by_unique(unique)
        if dep is None:
            return None
        if self.is_cooled_down(unique) or self.is_retired(unique):
            return None
        if self._endpoint_quarantined(dep):
            return None
        if self._is_demoted_dep(unique, session_id, ctx,
                                allow_slow=self._warm_allow_slow()):
            return None
        if not self._cap_fits(dep, ctx):
            return None
        if not _dep_usable(dep):
            return None
        if need and not self._dep_supports(dep, need):
            return None
        return dep

    def is_session_compact(self, session_id: str | None = None) -> bool:
        sid = session_id or current_session()
        if not sid:
            return False
        d = getattr(self, "_session_compact", None)
        if d is None:
            return False
        ts = d.get(sid)
        if ts is None:
            return False
        ttl = policy_float(self.policy, "cache_holder_ttl_sec", 3600)
        if time.time() - ts > ttl:
            d.pop(sid, None)
            return False
        return True

    def mark_session_compact(self, session_id: str | None = None) -> None:
        sid = session_id or current_session()
        if not sid:
            return
        d = getattr(self, "_session_compact", None)
        if d is None:
            d = {}
            self._session_compact = d
        d[sid] = time.time()

    # ------------------------------------------------ VISTE STATO (read-only)
    def slow_timer_view(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        ttl = self._warm_ttl()
        src = getattr(self, "_session_slow_timer", None)
        out: list[dict] = []
        for sid, marks in (src if isinstance(src, dict) else {}).items():
            if not isinstance(marks, dict):
                continue
            for u, ts in list(marks.items()):
                try:
                    age = now - float(ts)
                except (TypeError, ValueError):
                    continue
                if age > ttl:
                    continue
                out.append({"session_id": sid, "unique": u,
                            "age_sec": round(age, 1),
                            "ttl_left_sec": round(max(0.0, ttl - age), 1)})
        return out

    def go_refund_view(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        out: list[dict] = []
        for sid, e in self._sess_turns_map().items():
            n = int((e or {}).get("n") or 0)
            gu = int((e or {}).get("go_until") or 0)
            out.append({"session_id": sid, "turns": n, "go_until": gu,
                        "active": n < gu, "refund_left": max(0, gu - n),
                        "age_sec": round(
                            now - float((e or {}).get("ts") or 0.0), 1)})
        return out

    def last_go_view(self, now: float | None = None) -> list[dict]:
        """Vista READ-ONLY dell'ultimo -go per sessione. NON chiama
        `last_go()` (che muta la mappa espellendo gli scaduti): la validita' e'
        ricalcolata qui, in modo difensivo, dal solo TTL di policy."""
        now = time.time() if now is None else now
        ttl = policy_float(self.policy, "go_stick_ttl_sec", 600)
        out: list[dict] = []
        for sid, ent in (getattr(self, "_last_go", None) or {}).items():
            try:
                unique, ts = ent[0], float(ent[1])
            except (TypeError, IndexError, ValueError):
                continue
            age = now - ts
            out.append({"session_id": sid, "unique": unique,
                        "age_sec": round(age, 1), "ttl_sec": ttl,
                        "valid": age <= ttl})
        return out

    def ctx_frontier_view(self, session_id: str | None = None,
                          now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        src = getattr(self, "_ctx_frontier", None)
        out: list[dict] = []
        for sid, rec in (src if isinstance(src, dict) else {}).items():
            if session_id and sid != session_id:
                continue
            try:
                b, ts = int(rec[0]), float(rec[1])
            except (TypeError, IndexError, ValueError):
                continue
            out.append({"session_id": sid, "boundary": b,
                        "age_sec": round(now - ts, 1)})
        return out

    def prefix_fp_view(self, session_id: str | None = None) -> list[dict]:
        now = time.time()
        src = getattr(self, "_prefix_fp", None)
        sent = getattr(self, "_prefix_fp_sent", None)
        rows = [(str(s), "", rec) for s, rec in (src if isinstance(src, dict) else {}).items()]
        rows += [(str(s), str(u), rec) for s, m in (sent if isinstance(sent, dict) else {}).items()
                 for u, rec in m.items()]
        out: list[dict] = []
        for sid, _dep, rec in rows:
            if session_id and sid != session_id:
                continue
            try:
                h_body, h_sys, ts = rec[0], rec[1], float(rec[2])
            except (TypeError, IndexError, ValueError):
                continue
            _row = {"session_id": sid, "body_fp": h_body,
                    "sys_fp": h_sys, "age_sec": round(now - ts, 1)}
            if isinstance(h_body, (bytes, bytearray)):
                # catena cumulativa: si mostra l'ultimo anello + n. messaggi
                _row["body_fp"] = bytes(h_body[-8:]).hex()
                _row["messages"] = len(h_body) // 8 + 1
            if _dep:
                _row["deployment"] = _dep
            out.append(_row)
        return out

    def session_dep_guard_view(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        guard = self._guard_sec()
        out: list[dict] = []
        for u, ent in (self._dep_sess() or {}).items():
            try:
                sid, ts = str(ent[0] or ""), float(ent[1] or 0.0)
            except (TypeError, IndexError, ValueError):
                continue
            out.append({"unique": u, "session_id": sid,
                        "age_sec": round(now - ts, 1),
                        "guard_sec": guard,
                        "expired": (now - ts) >= guard})
        out.sort(key=lambda r: -r["age_sec"])
        return out
