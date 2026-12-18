"""FastAPI app: REST + WebSocket + page. Hooks push through POST /internal/ingest; the only browser write is the V2-036 switch."""
import asyncio
import json
import os
import re
import sys
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .collector import Collector
from .discovery import signature
from .hook import dir_id
from .plan import Watcher
from .remote import is_enabled, set_enabled
from .store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
LOOPBACK = ("127.0.0.1", "localhost", "[::1]")


def _host_ok(host, allowed):
    if host is None:
        return False
    if allowed is not None:
        return host in allowed
    return host.rsplit(":", 1)[0] in LOOPBACK if re.search(r":\d+$", host) else host in LOOPBACK


def _origin_ok(origin, allowed):
    if allowed is not None:
        return origin in allowed
    m = re.match(r"^http://(127\.0\.0\.1|localhost|\[::1\]):\d+$", origin or "")
    return bool(m)


class Guard:
    """Host allow-list on every route; Origin rules for HTTP (foreign refused) and WebSocket (missing/foreign refused)."""

    def __init__(self, app, hosts, origins):
        self.app, self.hosts, self.origins = app, hosts, origins

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        bad = not _host_ok(h.get("host"), self.hosts)
        if scope["type"] == "websocket":
            bad = bad or not _origin_ok(h.get("origin"), self.origins)
        elif "origin" in h:
            bad = bad or not _origin_ok(h["origin"], self.origins)
        if bad:
            if scope["type"] == "websocket":
                await receive()
                return await send({"type": "websocket.close", "code": 1008})
            return await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
        return await self.app(scope, receive, send)


def create_app(project_root, data_dir, *, clock=time.time, allowed_origins=None, allowed_hosts=None,
               heartbeat_interval=5.0, poll_interval=0.5, plan_interval=0.5):
    store = Store(data_dir)
    col = Collector(store, data_dir, project_root, clock)
    state = {"sig": signature(project_root), "tasks": {}, "gen": 0}
    own_id = dir_id(data_dir)
    watcher = Watcher(project_root)

    def broadcast(msg):
        for q in list(col.clients):
            q.put_nowait(msg)

    def tick():
        n = col.drain()
        col.scan_gaps()
        sig = signature(project_root)
        if sig != state["sig"]:
            col.reload_team()
            state["sig"] = sig  # only after a successful reload, so a failed one is retried
            state["gen"] += 1
            broadcast({"type": "team.changed"})
        return n

    def poll_once():
        """A failing poll must not stop the server, and health must show it."""
        try:
            tick()
            col.poll_error = False
        except Exception as ex:
            if not col.poll_error:
                print("poll failed: %s: %s" % (type(ex).__name__, ex), file=sys.stderr, flush=True)
            col.poll_error = True

    @asynccontextmanager
    async def life(app):
        async def poll():
            while True:
                await asyncio.sleep(poll_interval)
                poll_once()

        async def plan_loop():
            while True:  # one check at a time, always in a worker thread: a slow drive must never stall capture
                await asyncio.sleep(plan_interval)
                try:
                    if await asyncio.to_thread(watcher.poll):
                        broadcast({"type": "plan.changed"})
                except Exception:
                    pass

        async def beat():
            while True:
                try:
                    col.heartbeat()
                except Exception:
                    pass
                await asyncio.sleep(heartbeat_interval)

        poll_once()
        try:  # the first answer is ready before the first request, unless the drive stalls
            await asyncio.wait_for(asyncio.shield(asyncio.to_thread(watcher.poll)), 3)
        except Exception:
            pass
        state["tasks"]["poll"] = asyncio.create_task(poll())
        state["tasks"]["plan"] = asyncio.create_task(plan_loop())
        state["tasks"]["beat"] = asyncio.create_task(beat())
        yield
        for t in state["tasks"].values():
            t.cancel()
        store.close()

    app = FastAPI(lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(Guard, hosts=set(allowed_hosts) if allowed_hosts is not None else None,
                       origins=set(allowed_origins) if allowed_origins is not None else None)
    app.state.store, app.state.collector = store, col
    app.ingest_once = lambda: tick()

    def stop_heartbeat():
        t = state["tasks"].get("beat")
        if t:
            t.cancel()
    app.stop_heartbeat = stop_heartbeat

    @app.post("/internal/ingest")
    async def ingest(req: Request):
        if req.headers.get("x-bmv-hook") != "1" or "origin" in req.headers:
            return Response(status_code=403)
        if req.headers.get("x-bmv-data", own_id) != own_id:
            return Response(status_code=409)  # another project's hook: it spools into its own data directory
        try:
            e = json.loads(await req.body())
            assert isinstance(e, dict)
        except Exception:
            return Response(status_code=400)
        try:
            col.drain()  # a spooled event is older than this pushed one (hooks run in order): commit it first
        except Exception:
            pass  # the poll loop retries and reports it
        col.ingest(e)
        return Response(status_code=200)

    def remote_state():
        try:
            return {"enabled": is_enabled(data_dir)}
        except (OSError, ValueError) as ex:
            return JSONResponse({"error": "cannot read the switch: %s" % type(ex).__name__}, status_code=500)

    app.get("/api/remote-notifications")(remote_state)

    @app.post("/api/remote-notifications")
    async def remote_set(req: Request):
        """The dashboard's only write (V2-036). Guard has checked the Host; the Origin must be this server's own."""
        if req.headers.get("origin") != "http://" + req.headers["host"]:
            return Response(status_code=403)
        try:
            v = json.loads(await req.body())
            assert isinstance(v, dict) and list(v) == ["enabled"] and isinstance(v["enabled"], bool)
        except Exception:
            return Response(status_code=400)
        try:
            set_enabled(data_dir, v["enabled"])
        except OSError as ex:
            return JSONResponse({"error": "cannot save the switch: %s" % type(ex).__name__}, status_code=500)
        return remote_state()

    @app.get("/api/team")
    def team():
        t = col.team
        return {"layout": t["layout"], "bmad_version": t["bmad_version"], "fallback": t["fallback"], "roles": t["roles"],
            "warnings": t.get("warnings", [])}

    @app.get("/api/events")
    def events(req: Request):
        q = req.query_params
        try:
            after = int(q.get("after_seq", "0"))
            limit = int(q.get("limit", "200"))
            assert after >= 0 and 1 <= limit <= 1000
        except Exception:
            return JSONResponse({"error": "bad parameters"}, status_code=400)
        ev = [x for x in store.events if x["seq"] > after]
        ev.sort(key=lambda x: x["seq"])
        return {"events": ev[:limit], "max_seq": store.seq}

    @app.get("/api/health")
    def health(response: Response):
        response.headers["X-BMV-Data"] = own_id
        return col.health()

    @app.get("/api/plan")
    def plan():
        return watcher.snapshot()

    @app.get("/api/colors")
    def colors():
        """Colour slot per role code, assigned once and kept: adding or renaming a role never recolours another."""
        p = os.path.join(data_dir, "colors.json")
        try:
            with open(p, encoding="utf-8") as f:
                slots = dict(json.load(f))
        except (OSError, ValueError, TypeError):
            slots = {}
        new = [r for r in col.team["roles"] if r["code"] not in slots]
        for r in sorted(new, key=lambda r: (r.get("name") or r["code"]).lower()):
            slots[r["code"]] = max(slots.values(), default=-1) + 1
        if new:
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                json.dump(slots, f)
            os.replace(p + ".tmp", p)
        return slots

    @app.get("/api/usage")
    def usage():
        """Token counts written by the hook (numbers only): one entry per transcript."""
        d = os.path.join(data_dir, "usage")
        out = []
        for f in os.listdir(d) if os.path.isdir(d) else []:
            if not f.endswith(".json"):
                continue
            sid, _, who = f[:-5].partition("__")
            try:
                with open(os.path.join(d, f), encoding="utf-8") as fh:
                    out.append({"session_id": sid, "agent_id": None if who == "main" else who, "msgs": json.load(fh)["msgs"]})
            except (OSError, ValueError, KeyError):
                continue
        return {"transcripts": out}

    @app.get("/v2", response_class=HTMLResponse)
    def v2():
        with open(os.path.join(STATIC, "v2.html"), encoding="utf-8") as f:
            return f.read()

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        gen0 = state["gen"]
        qp = sock.query_params
        raw = qp.get("after_seq", qp.get("after"))
        if raw is None:
            try:
                raw = await asyncio.wait_for(sock.receive_text(), 1.0)
                try:
                    j = json.loads(raw)
                    raw = j.get("after_seq", j.get("last_seq")) if isinstance(j, dict) else j
                except Exception:
                    pass
            except Exception:
                raw = 0
        try:
            after = max(0, int(raw))
        except Exception:
            after = 0
        q = asyncio.Queue()
        try:
            if after > store.seq:
                await sock.send_text(json.dumps({"type": "reset", "gap": True, "max_seq": store.seq}))
                after = 0
            for x in store.events:  # snapshot and registration with no await between: no gap, no duplicate
                if x["seq"] > after:
                    q.put_nowait(x)
            col.clients.add(q)
            if state["gen"] != gen0:  # team changed while the client was still in its handshake
                q.put_nowait({"type": "team.changed"})
            while True:
                await sock.send_text(json.dumps(await q.get()))
        except Exception:
            pass
        finally:
            col.clients.discard(q)

    @app.get("/", response_class=HTMLResponse)
    def index():
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
            return f.read()

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
