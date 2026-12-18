"""Claude Code observation hook. Standard library only, self-contained (runs as `python -I hook.py`).

Allow-list serializer -> claim hook_seq -> POST to the local server (push); if that fails, write one spool file
(<n>.json.tmp renamed to <n>.json). Always exits 0 and prints nothing. Env: BMV_DATA_DIR, BMV_PROJECT_ROOT, BMV_FAKE_NOW.
"""
import hashlib
import json
import os
import re
import socket
import sys
import time
import uuid

SAFE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
TEST_EXT = (".feature",)
EXT = {".md": "doc", ".txt": "doc", ".rst": "doc", ".py": "code", ".js": "code", ".ts": "code", ".html": "code",
       ".css": "code", ".json": "data", ".toml": "data", ".yaml": "data", ".yml": "data", ".csv": "data"}


def safe(v):
    return v if isinstance(v, str) and SAFE.match(v) else None


def project_root(payload):
    return os.environ.get("BMV_PROJECT_ROOT") or os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()


def data_dir(root):
    return os.environ.get("BMV_DATA_DIR") or os.path.join(root, ".bmad-visualizer")


def dir_id(ddir):
    """Names a data directory, so that another project's server can be told apart."""
    return hashlib.sha1(os.path.normcase(os.path.realpath(ddir)).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def norm_artifact(p, root):
    """-> (artifact_path or None, artifact_type). 6A.8."""
    if not isinstance(p, str) or len(p) > 260 or any(ord(c) < 32 for c in p):
        return None, "other"
    import posixpath
    s = p.replace("\\", "/")
    r = os.path.abspath(root).replace("\\", "/") if root else ""
    if s.startswith("//"):
        return None, "external"
    win = bool(re.match(r"^[A-Za-z]:", r)) or os.name == "nt"
    if re.match(r"^[A-Za-z]:/", s) or s.startswith("/"):
        a, b = s, r
    else:
        a, b = posixpath.join(r, s), r
    a, b = posixpath.normpath(a), posixpath.normpath(b)
    ca, cb = (a.lower(), b.lower()) if win else (a, b)
    if ca == cb or not ca.startswith(cb.rstrip("/") + "/"):
        return None, "external"
    rel = a[len(b.rstrip("/")) + 1:]
    if len(rel) > 260:
        return None, "other"
    low = rel.lower()
    base = low.rsplit("/", 1)[-1]
    if low.startswith("tests/") or "/tests/" in low or base.startswith("test_") or base.endswith(TEST_EXT):
        t = "test"
    else:
        t = EXT.get(os.path.splitext(base)[1], "other")
    return rel, t


def classify(p):
    """6A.1: -> (kind, extra) or None."""
    ev, tool = p.get("hook_event_name"), p.get("tool_name")
    ti = p.get("tool_input") if isinstance(p.get("tool_input"), dict) else {}
    if ev == "SessionStart":
        return "session.started", {}
    if ev == "Stop":
        return "session.stopped", {}
    if ev == "SubagentStart":
        return "subagent.started", {}
    if ev == "SubagentStop":
        return "subagent.stopped", {}
    if ev == "PreToolUse":
        if tool == "Skill":
            return "skill.activated", {"skill_id": safe(ti.get("skill"))}
        if tool in ("Agent", "Task"):
            return "agent.delegated", {"target_type": safe(ti.get("subagent_type"))}
        if tool in ("Bash", "PowerShell"):
            return "tool.started", {"tool_name": tool}
        return None
    if ev == "PostToolUseFailure":
        return "tool.used", {"tool_name": safe(tool), "outcome": "failed"}
    if ev == "PostToolUse":
        if tool in ("Skill", "Agent", "Task"):
            return None
        r = p.get("tool_response")
        if isinstance(r, dict) and r.get("success") is False:
            return "tool.used", {"tool_name": safe(tool), "outcome": "failed"}
        if tool in ("Write", "Edit"):
            return "artifact.written", {"_path": ti.get("file_path")}
        if tool == "Read":
            return "artifact.read", {"_path": ti.get("file_path")}
        return "tool.used", {"tool_name": safe(tool), "outcome": "ok"}
    return None


def build(p, now):
    c = classify(p)
    if not c or not isinstance(p.get("session_id"), str) or not p["session_id"]:
        return None
    kind, x = c
    e = {"event_id": str(uuid.uuid4()), "ts": now, "session_id": p["session_id"], "kind": kind,
         "agent_id": safe(p.get("agent_id")), "agent_type": safe(p.get("agent_type")),
         "tool_use_id": safe(p.get("tool_use_id"))}
    if "_path" in x:
        e["artifact_path"], e["artifact_type"] = norm_artifact(x.pop("_path"), project_root(p))
    e.update(x)
    e = {k: v for k, v in e.items() if v is not None or k == "artifact_path" and "artifact_type" in e}
    e["provenance"] = {k: ("inferred" if k == "artifact_type" else "observed") for k, v in e.items()
                       if v is not None and k not in ("event_id", "ts", "kind", "provenance")}
    return e


def claim(ddir, sid):
    """Per-session hook_seq by exclusive creation of claims/<sid>/<n>."""
    d = os.path.join(ddir, "claims", sid)
    os.makedirs(d, exist_ok=True)
    n = len(os.listdir(d)) + 1
    while True:
        try:
            os.close(os.open(os.path.join(d, str(n)), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return n
        except FileExistsError:
            n += 1


def push(ddir, e):
    """POST to the running server (port from <data_dir>/server.json). True only on HTTP 200."""
    with open(os.path.join(ddir, "server.json"), encoding="utf-8") as f:
        port = int(json.load(f)["port"])
    body = json.dumps(e).encode()
    hdr = ("POST /internal/ingest HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
           "X-BMV-Hook: 1\r\nX-BMV-Data: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (port, dir_id(ddir), len(body)))
    s = socket.create_connection(("127.0.0.1", port), timeout=0.2)
    try:
        s.sendall(hdr.encode() + body)
        return s.recv(32).startswith(b"HTTP/1.1 200")
    finally:
        s.close()


def spool(ddir, e):
    d = os.path.join(ddir, "spool", e["session_id"])
    os.makedirs(d, exist_ok=True)
    name = str(e["hook_seq"]) if e.get("hook_seq") else "x-" + e["event_id"]
    tmp = os.path.join(d, name + ".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(e, f)
    os.replace(tmp, os.path.join(d, name + ".json"))


USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
CHUNK = 4 * 1024 * 1024


def harvest(src, dst):
    """Incrementally copy per-message token COUNTS (and time) from a transcript into dst. Never stores text."""
    if not os.path.isfile(src):
        return
    try:
        with open(dst, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {"offset": 0, "seen": [], "msgs": []}
    size = os.path.getsize(src)
    if size < st["offset"]:
        st = {"offset": 0, "seen": [], "msgs": []}
    if size == st["offset"]:
        return
    with open(src, "rb") as f:
        f.seek(st["offset"])
        buf = f.read(CHUNK)
    end = buf.rfind(b"\n") + 1
    if not end:
        if len(buf) < CHUNK:
            return
        end = len(buf)  # a single line longer than the chunk: skip it
    st["offset"] += end
    for ln in buf[:end].split(b"\n"):
        if b'"usage"' not in ln:
            continue
        try:
            d = json.loads(ln)
            m = d["message"]
            if d["type"] != "assistant" or m["id"] in st["seen"]:
                continue
            from datetime import datetime
            ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
            row = [ts] + [int(m["usage"].get(k) or 0) for k in USAGE_KEYS]
        except Exception:
            continue
        st["seen"] = (st["seen"] + [m["id"]])[-20:]
        st["msgs"].append(row)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = "%s.%d.tmp" % (dst, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, separators=(",", ":"))
    os.replace(tmp, dst)


def usage(ddir, p):
    """Token counts for the main transcript and, inside a helper, the helper's own transcript."""
    tp, sid, aid = p.get("transcript_path"), safe(p.get("session_id")), safe(p.get("agent_id"))
    if not (isinstance(tp, str) and tp.endswith(".jsonl") and sid):
        return
    todo = [(tp, "main")]
    if aid:
        sub = p.get("agent_transcript_path")
        if not (isinstance(sub, str) and sub.endswith(".jsonl")):
            sub = os.path.join(tp[:-6], "subagents", "agent-%s.jsonl" % aid)
        todo.append((sub, aid))
    for src, who in todo:
        harvest(src, os.path.join(ddir, "usage", ("%s__%s.json" % (sid, who)).replace(":", "-")))


def marker(ddir, reason):
    try:
        d = os.path.join(ddir, "failures")
        os.makedirs(d, exist_ok=True)
        r = re.sub(r"[^A-Za-z0-9_-]", "", reason)[:40] or "error"
        open(os.path.join(d, "%d-%d.%s" % (int(time.time() * 1000), os.getpid(), r)), "w").close()
    except BaseException:
        pass


def main():
    ddir = None
    try:
        p = json.loads(sys.stdin.read())
        if not isinstance(p, dict):
            raise ValueError("payload")
        ddir = data_dir(project_root(p))
        sid = p.get("session_id")
        if isinstance(sid, str) and sid and (safe(sid) != sid or "\n" in sid or ":" in sid or not sid.strip(".")):
            marker(ddir, "bad_session_id")  # it names directories below the data dir
            return
        fake = os.environ.get("BMV_FAKE_NOW")
        e = build(p, float(fake) if fake else time.time())
        if e is None:
            return
        try:
            e["hook_seq"] = claim(ddir, e["session_id"])
        except BaseException as ex:
            marker(ddir, "claim_" + type(ex).__name__)
        try:
            sent = push(ddir, e)
        except BaseException:
            sent = False
        if not sent:
            spool(ddir, e)
        try:
            usage(ddir, p)
        except BaseException:
            pass  # token counts are optional; the dashboard shows "not captured"
    except BaseException as ex:
        try:
            if ddir is None:
                ddir = os.environ.get("BMV_DATA_DIR") or os.path.join(os.environ.get("BMV_PROJECT_ROOT") or os.getcwd(), ".bmad-visualizer")
            marker(ddir, type(ex).__name__)
        except BaseException:
            pass


if __name__ == "__main__":
    main()
    sys.exit(0)
