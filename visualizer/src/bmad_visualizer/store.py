"""Canonical store: one append-only JSON Lines file, written only by the server process (6A.3)."""
import json
import os


def _check(r):
    """Raise unless r has the fields, and types, that loading and attribution rely on."""
    ok = isinstance(r["seq"], int) and all(isinstance(r[k], str) for k in ("event_id", "kind", "session_id"))
    ok = ok and all(isinstance(r.get(k, ""), str) for k in ("role", "agent_id", "agent_type", "via", "target_type"))
    if not (ok and isinstance(r.get("hook_seq", 0), int)):
        raise ValueError("record")


class Store:
    def __init__(self, data_dir):
        self.dir = data_dir
        self.path = os.path.join(data_dir, "events.jsonl")
        self.events, self.ids, self.seq = [], set(), 0
        self.committed = set()          # (session_id, hook_seq) with a stored event
        self.problems = []              # (event_id, detail) found while loading: torn / corrupt lines
        os.makedirs(data_dir, exist_ok=True)
        torn = False
        if os.path.exists(self.path):
            with open(self.path, "rb") as f:
                raw = f.read()
            lines = raw.split(b"\n")
            torn = bool(raw) and not raw.endswith(b"\n")
            last = len(lines) - 1 if torn else -1
            for i, ln in enumerate(lines):
                if not ln.strip():
                    continue
                try:
                    r = json.loads(ln)
                    _check(r)
                    if r["event_id"] in self.ids:
                        continue
                except Exception:
                    eid = "corrupt:%d" % (i + 1)
                    if i != last:
                        self._quarantine(ln, i + 1)
                    self.problems.append((eid, "torn_line" if i == last else "corrupt_line"))
                    continue
                self._add(r)
        self.f = open(self.path, "ab")
        if torn:
            self.f.write(b"\n")
            self.f.flush()

    def _quarantine(self, ln, n):
        d = os.path.join(self.dir, "quarantine")
        try:
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "events-line-%d.bad" % n), "wb") as f:
                f.write(ln)
        except OSError:
            pass  # the line stays in the store and is still reported

    def _add(self, r):
        self.events.append(r)
        self.ids.add(r["event_id"])
        self.seq = max(self.seq, r["seq"])
        if r.get("hook_seq") is not None and r.get("session_id"):
            self.committed.add((r["session_id"], r["hook_seq"]))

    def append(self, rec):
        """rec has event_id; assigns seq, writes one line, flushes. Returns the stored record or None (duplicate)."""
        if rec["event_id"] in self.ids:
            return None
        rec = dict(rec, seq=self.seq + 1)
        self.f.write((json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8"))
        self.f.flush()
        self._add(rec)
        return rec

    def close(self):
        self.f.close()
