"""Collector: runs inside the server process. Accepts events (pushed or from the spool), attributes roles,
assigns seq through the store, broadcasts to WebSocket clients, detects gaps (6A.2) and tracks health (6A.4)."""
import json
import os
import re
import time
import uuid

from .discovery import discover

KINDS = {"session.started", "session.stopped", "skill.activated", "subagent.started", "subagent.stopped",
         "agent.delegated", "artifact.written", "artifact.read", "tool.used", "tool.started", "monitor.gap"}
FIELDS = ("event_id", "ts", "session_id", "agent_id", "agent_type", "role", "kind", "artifact_path", "artifact_type",
          "tool_use_id", "hook_seq", "skill_id", "target_type", "tool_name", "outcome", "gap_reason", "via", "provenance")
SAFE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
STR_SAFE = ("via", "agent_id", "agent_type", "tool_use_id", "skill_id", "target_type", "tool_name", "role")
ATYPES = {"test", "doc", "code", "data", "other", "external"}
GRACE = 5.0
ORCH = "orchestrator"


class Collector:
    def __init__(self, store, data_dir, project_root, clock=time.time):
        self.store, self.data_dir, self.root, self.clock = store, data_dir, project_root, clock
        self.run_id = uuid.uuid4().hex
        self.run_start = clock()
        self.last_hb = clock()
        self.run_gaps = 0
        self.clients = set()   # asyncio queues, owned by the server layer
        self.team = discover(project_root)
        self.main_role = {}    # session -> role code, "orchestrator" (no role skill yet), or None (ambiguous)
        self.pending = {}      # session -> [(target_type, delegating role)] awaiting subagent.started
        self.owner = {}        # (session, agent_id) -> role that delegated the helper
        self.gapped = set()
        self.poll_error = False  # set by the server while a poll is failing
        self.on_event = None
        for e in store.events:           # rebuild attribution state from the stored record
            self._track(e)
        for eid, why in store.problems:
            self._gap(eid, None, None, why)

    # ---- team / attribution
    def reload_team(self):
        self.team = discover(self.root)

    def _match_agent(self, agent_type):
        if not agent_type:
            return None
        hit = {r["code"] for r in self.team["roles"]
               if agent_type in (r["code"], r.get("name"), r.get("skill"))}
        return next(iter(hit)) if len(hit) == 1 else None

    def _skill_roles(self, skill_id):
        return [r["code"] for r in self.team["roles"] if r.get("skill") and r["skill"] == skill_id]

    def _track(self, e):
        """Update attribution state from a stored event."""
        sid = e.get("session_id")
        k = e["kind"]
        if k == "skill.activated" and not e.get("agent_id"):
            self.main_role[sid] = e.get("role")
        elif k in ("session.stopped", "session.started"):
            self.main_role.pop(sid, None)
            self.pending.pop(sid, None)
        elif k == "agent.delegated":
            self.pending.setdefault(sid, []).append((e.get("target_type"), e.get("role") or ORCH))
        elif k == "subagent.started" and e.get("agent_id"):
            q = self.pending.get(sid, [])
            for i, (t, _r) in enumerate(q):
                if t == e.get("agent_type"):
                    del q[i]
                    break
        if e.get("agent_id") and e.get("via"):
            self.owner[(sid, e["agent_id"])] = e["via"]

    def _attribute(self, e):
        """-> (role, via, provenance label). Orchestrator = main agent with no role skill active (observed)."""
        if e["kind"] == "monitor.gap":
            return None, None, None
        sid = e["session_id"]
        if e.get("agent_id"):
            m = self._match_agent(e.get("agent_type"))
            if m:
                return m, None, "inferred"
            amb = [r for r in self.team["roles"] if e.get("agent_type") in (r["code"], r.get("name"), r.get("skill"))]
            if len(amb) >= 2:
                return None, None, None
            owner = self.owner.get((sid, e["agent_id"]))
            if owner is None:
                q = self.pending.get(sid, [])
                hit = next((x for x in q if x[0] == e.get("agent_type")), None)
                owner = hit[1] if hit else (self.main_role.get(sid, ORCH) or ORCH)
                self.owner[(sid, e["agent_id"])] = owner
            return owner, owner, "inferred"
        if e["kind"] in ("session.started", "session.stopped"):
            return ORCH, None, "observed"
        if e["kind"] == "skill.activated":
            m = self._skill_roles(e.get("skill_id"))
            if len(m) == 1:
                return m[0], None, "inferred"
            if len(m) >= 2:
                return None, None, None
        r = self.main_role.get(sid, ORCH)
        if r is None:
            return None, None, None
        return r, None, "observed" if r == ORCH else "inferred"

    # ---- ingest
    def _clean(self, raw):
        if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str) or raw["kind"] not in KINDS:
            return None
        e = {k: raw[k] for k in FIELDS if k in raw and raw[k] is not None}
        if not isinstance(e.get("event_id"), str) or not isinstance(e.get("session_id"), str) or not e["session_id"]:
            return None
        for k in STR_SAFE:
            if k in e and not (isinstance(e[k], str) and SAFE.match(e[k])):
                del e[k]
        if not isinstance(e.get("artifact_type"), str) or e["artifact_type"] not in ATYPES:
            e.pop("artifact_type", None)
        if not isinstance(e.get("artifact_path", ""), str) or len(e.get("artifact_path", "")) > 260:
            e.pop("artifact_path", None)
        if not isinstance(e.get("hook_seq"), int):
            e.pop("hook_seq", None)
        if not isinstance(e.get("ts"), (int, float)):
            e["ts"] = self.clock()
        if e.get("outcome") not in (None, "ok", "failed"):
            e.pop("outcome")
        e["provenance"] = {k: v for k, v in (e.get("provenance") or {}).items()
                           if k in e and v in ("observed", "inferred") and k != "role"} if isinstance(e.get("provenance"), dict) else {}
        for k in e:
            if k not in ("event_id", "ts", "kind", "hook_seq", "provenance", "gap_reason", "role", "via") and k not in e["provenance"]:
                e["provenance"][k] = "observed"
        return e

    def ingest(self, raw):
        """Returns the stored record, or None (invalid or duplicate)."""
        e = self._clean(raw)
        if e is None or e["event_id"] in self.store.ids:
            return None
        e.pop("role", None)
        e.pop("via", None)
        e["provenance"].pop("role", None)
        e["provenance"].pop("via", None)
        role, via, prov = self._attribute(e)
        if role:
            e["role"] = role
            e["provenance"]["role"] = prov
        if via:
            e["via"] = via
            e["provenance"]["via"] = "inferred"
        return self._commit(e)

    def _commit(self, e):
        rec = self.store.append(e)
        if rec is None:
            return None
        self._track(rec)
        if rec["kind"] == "monitor.gap":
            self.run_gaps += 1
        for q in list(self.clients):
            q.put_nowait(rec)
        return rec

    def _gap(self, event_id, session_id, hook_seq, reason):
        if event_id in self.store.ids:
            return
        e = {"event_id": event_id, "ts": self.clock(), "session_id": session_id or "-", "kind": "monitor.gap",
             "gap_reason": reason, "provenance": {"session_id": "inferred", "gap_reason": "inferred"}}
        if hook_seq is not None:
            e["hook_seq"] = hook_seq
        self._commit(e)

    # ---- spool
    def drain(self):
        base = os.path.join(self.data_dir, "spool")
        n = 0
        if not os.path.isdir(base):
            return 0
        for sid in sorted(os.listdir(base)):
            d = os.path.join(base, sid)
            if not os.path.isdir(d):
                continue
            names = [f for f in os.listdir(d) if f.endswith(".json")]
            names.sort(key=lambda f: (len(f), f))
            for f in names:
                p = os.path.join(d, f)
                try:
                    with open(p, encoding="utf-8") as fh:
                        raw = json.load(fh)
                    if not isinstance(raw, dict):
                        raise ValueError
                except Exception:
                    self._quarantine(p, sid, f)
                    continue
                try:
                    self.ingest(raw)   # a duplicate is dropped; the file is removed only after the line is flushed
                except OSError:
                    raise              # the store cannot be written: keep the file for the next poll
                except Exception:
                    self._quarantine(p, sid, f)
                    continue
                try:
                    os.remove(p)
                except OSError:
                    pass
                n += 1
        return n

    def _quarantine(self, path, sid, name):
        qd = os.path.join(self.data_dir, "quarantine")
        try:
            os.makedirs(qd, exist_ok=True)
            os.replace(path, os.path.join(qd, "%s-%s" % (sid, name)))
        except OSError:
            pass  # it stays and is skipped again; the gap below is still reported
        self._gap("quarantine:%s:%s" % (sid, name), sid, None, "quarantined_spool_file")

    def scan_gaps(self):
        base = os.path.join(self.data_dir, "claims")
        if not os.path.isdir(base):
            return
        now = self.clock()
        for sid in os.listdir(base):
            d = os.path.join(base, sid)
            if not os.path.isdir(d):
                continue
            for f in os.listdir(d):
                if not f.isdecimal():
                    continue
                n = int(f)
                key = (sid, n)
                if key in self.store.committed or key in self.gapped:
                    continue
                try:
                    age = now - os.stat(os.path.join(d, f)).st_mtime
                except OSError:
                    continue
                if age > GRACE:
                    self.gapped.add(key)
                    self._gap("gap:%s:%d" % (sid, n), sid, n, "missing_hook_event")

    # ---- health
    def failures(self):
        d = os.path.join(self.data_dir, "failures")
        total = cur = 0
        if os.path.isdir(d):
            for f in os.listdir(d):
                total += 1
                try:
                    if os.stat(os.path.join(d, f)).st_mtime >= self.run_start:
                        cur += 1
                except OSError:
                    pass
        return cur, total

    def health(self):
        age = max(0.0, self.clock() - self.last_hb)
        cur, total = self.failures()
        reasons = []
        if age > 15:
            state, reasons = "unavailable", ["heartbeat_stale"]
        else:
            if self.run_gaps:
                reasons.append("gap")
            if cur:
                reasons.append("hook_failure")
            if self.poll_error:
                reasons.append("poll_error")
            state = "degraded" if reasons else "healthy"
        return {"state": state, "reasons": reasons, "last_heartbeat_age_s": round(age, 3), "run_id": self.run_id,
                "failure_count": cur, "failure_total": total}

    def heartbeat(self):
        self.last_hb = self.clock()
        st = {"run_id": self.run_id, "last_heartbeat_ts": self.last_hb, "counters": {"events": len(self.store.events), "gaps": self.run_gaps}}
        p = os.path.join(self.data_dir, "monitor_state.json")
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(p + ".tmp", p)
