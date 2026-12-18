"""python -m bmad_visualizer serve|validate|snippet"""
import sys

if __name__ == "__main__" and __spec__ and not sys.flags.safe_path:
    del sys.path[0]  # `python -m` puts the current folder first, so a project's uvicorn.py or argparse.py would run

import argparse
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

if not __package__:  # run as a script (used by the SessionStart hook command)
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "bmad_visualizer"

HERE = os.path.dirname(os.path.abspath(__file__))
EVENTS = ("SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure", "SubagentStart", "SubagentStop", "Stop")


def snippet():
    py = sys.executable.replace("\\", "/")
    cmd = '"%s" -I "%s"' % (py, os.path.join(HERE, "hook.py").replace("\\", "/"))
    hook = [{"hooks": [{"type": "command", "command": cmd, "timeout": 5}]}]
    lcmd = '"%s" "%s" launch' % (py, os.path.join(HERE, "__main__.py").replace("\\", "/"))
    start = [{"hooks": [{"type": "command", "command": cmd, "timeout": 5}, {"type": "command", "command": lcmd, "timeout": 5}]}]
    return {"hooks": {ev: (start if ev == "SessionStart" else hook) for ev in EVENTS}}


def _paths(a):
    project = os.path.abspath(a.project or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    return project, os.path.abspath(a.data_dir or os.environ.get("BMV_DATA_DIR") or os.path.join(project, ".bmad-visualizer"))


def find_browser():
    cands = []
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
            if base:
                cands += [os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                          os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")]
    elif sys.platform == "darwin":
        cands += ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    for n in ("msedge", "microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable", "chrome", "chromium", "chromium-browser"):
        w = shutil.which(n)
        if w:
            cands.append(w)
    return next((c for c in cands if os.path.isfile(c)), None)


def _detach():
    if os.name == "nt":
        return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def open_window(port, ddir, path="/v2"):
    """App-style pop-out window; own profile dir so it opens even if the browser is running. Fail open."""
    url = "http://127.0.0.1:%d%s" % (port, path)
    try:
        b = find_browser()
        if b:
            import hashlib
            import tempfile  # local disk: a cloud-synced data dir breaks the browser profile
            prof = os.path.join(tempfile.gettempdir(), "bmv-window-" + hashlib.sha1(os.path.abspath(ddir).encode()).hexdigest()[:8])
            os.makedirs(prof, exist_ok=True)
            p = subprocess.Popen([b, "--app=" + url, "--window-size=1300,850", "--user-data-dir=" + prof, "--no-first-run",
                                  "--no-default-browser-check",
                                  # a new Edge profile otherwise signs in as the Windows user and syncs their data and extensions
                                  "--disable-sync", "--disable-extensions", "--disable-features=msImplicitSignin"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **_detach())
            return p.pid
        print(url, flush=True)  # R7: never the default browser, which is the user's own profile
        return None
    except Exception as ex:
        print("could not open browser window: %s" % type(ex).__name__, file=sys.stderr)
        return None


def _health(port, ddir, timeout=0.5):
    """Health of the server on port, or None unless it is the server for ddir."""
    from .hook import dir_id
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=timeout) as r:
            return json.load(r) if r.headers.get("X-BMV-Data") == dir_id(ddir) else None
    except Exception:
        return None


def _mark_window(ddir, run_id, pid):
    try:
        with open(os.path.join(ddir, "window.json"), "w") as f:
            json.dump({"run_id": run_id, "pid": pid}, f)
    except OSError:
        pass


def _window_open_for(ddir, run_id):
    try:
        return json.load(open(os.path.join(ddir, "window.json"))).get("run_id") == run_id
    except Exception:
        return False


def _server_port(ddir):
    try:
        with open(os.path.join(ddir, "server.json")) as f:
            return int(json.load(f)["port"])
    except Exception:
        return None


def cmd_launch(a):
    t0 = time.time()
    try:
        project, ddir = _paths(a)
        port = _server_port(ddir) or a.port
        h = _health(port, ddir)
        if h is None:
            os.makedirs(ddir, exist_ok=True)
            log = open(os.path.join(ddir, "server.log"), "ab")
            env = dict(os.environ)
            env["PYTHONPATH"] = os.path.dirname(HERE) + os.pathsep + env.get("PYTHONPATH", "")
            subprocess.Popen([sys.executable, "-m", "bmad_visualizer", "serve", "--no-browser", "--project", project,
                              "--data-dir", ddir, "--port", str(a.port)], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             cwd=HERE, env=env, **_detach())  # not the project: its files must not be importable
            while h is None and time.time() - t0 < 4:
                time.sleep(0.15)
                port = _server_port(ddir) or a.port  # the new server takes another port if ours is in use
                h = _health(port, ddir)
        if h is not None and not os.environ.get("BMV_NO_BROWSER") and not _window_open_for(ddir, h["run_id"]):
            pid = open_window(port, ddir, "/" if a.v1 else "/v2")
            if pid is not None:
                _mark_window(ddir, h["run_id"], pid)
    except BaseException as ex:
        print("launch: %s" % type(ex).__name__, file=sys.stderr)
    return 0


def cmd_validate(a):
    from .discovery import discover
    project, ddir = _paths(a)
    res = []
    res.append(("python_version", sys.version_info >= (3, 11), "python %d.%d" % sys.version_info[:2]))
    try:
        s = socket.socket()
        s.settimeout(0.3)
        busy = s.connect_ex(("127.0.0.1", a.port)) == 0
        s.close()
    except OSError:
        busy = False
    res.append(("port_in_use", not busy, "port %d is in use" % a.port))
    missing = list(EVENTS)
    for fn in ("settings.json", "settings.local.json"):
        try:
            h = json.load(open(os.path.join(project, ".claude", fn), encoding="utf-8")).get("hooks", {})
        except Exception:
            continue
        for ev in list(missing):
            if any("hook.py" in x.get("command", "") for g in h.get(ev, []) for x in g.get("hooks", [])):
                missing.remove(ev)
    res.append(("hook_missing", not missing, "no hook.py registered for " + ",".join(missing)))
    t = discover(project)
    res.append(("bmad_layout", not t["fallback"], "unrecognized layout (fallback scan found %d roles)" % len(t["roles"])))
    try:
        os.makedirs(ddir, exist_ok=True)
        p = os.path.join(ddir, ".write-test")
        open(p, "w").close()
        os.remove(p)
        w, why = True, ""
    except OSError as ex:
        w, why = False, "cannot write " + ddir.replace("\\", "/") + ": " + type(ex).__name__
    res.append(("data_dir_writable", w, why))
    for n, ok, why in res:
        print("%s: %s" % (n, "PASS" if ok else "FAIL " + why))
    return 0 if all(r[1] for r in res) else 1


def lock_data_dir(ddir):
    """Exclusive OS lock held while this process serves ddir (freed by the OS when it exits). None if already held."""
    f = open(os.path.join(ddir, "serve.lock"), "a+b")
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def bind(host, port):
    """Listening socket on port, or on a free port if it is taken (another project's server, say)."""
    host = "127.0.0.1" if host == "localhost" else host
    for p in (port, 0):
        s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
        if os.name != "nt":  # on Windows this option would let us share a port that is in use
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, p))
            s.listen()
            return s
        except OSError:
            s.close()
            if not p:
                raise


def cmd_serve(a):
    import uvicorn

    from .server import create_app
    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.allow_nonloopback:
        print("refused: non-loopback host %s requires --allow-nonloopback" % a.host, file=sys.stderr)
        return 2
    if a.allow_nonloopback:
        print("WARNING: no authentication; reachable from the network", file=sys.stderr)
    project, ddir = _paths(a)
    os.makedirs(ddir, exist_ok=True)
    lock = lock_data_dir(ddir)  # before the store is opened: a second writer would duplicate seq
    if lock is None:
        print("refused: another server is already using data dir %s" % ddir, file=sys.stderr)
        return 3
    app = create_app(project, ddir)
    sock = bind(a.host, a.port)  # before server.json: it must never name a port that is not ours
    port = sock.getsockname()[1]
    sj = os.path.join(ddir, "server.json")
    with open(sj, "w") as f:
        json.dump({"port": port, "pid": os.getpid(), "run_id": app.state.collector.run_id}, f)
    print("Visualizer on http://%s:%d/v2 (V1 at /)  project=%s data=%s" % (a.host, port, project, ddir), flush=True)
    if not a.no_browser and not os.environ.get("BMV_NO_BROWSER"):
        def _pop():
            for _ in range(50):
                if _health(port, ddir):
                    pid = open_window(port, ddir, "/" if a.v1 else "/v2")
                    if pid is not None:
                        _mark_window(ddir, app.state.collector.run_id, pid)
                    return
                time.sleep(0.1)
        threading.Thread(target=_pop, daemon=True).start()
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        pass
    finally:
        try:
            os.remove(sj)
        except OSError:
            pass
        lock.close()
    return 0 if server.started else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="bmad_visualizer")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "validate", "snippet", "launch"):
        p = sub.add_parser(name)
        p.add_argument("--port", type=int, default=8765)
        p.add_argument("--data-dir", default=None)
        p.add_argument("--project", default=None)
        if name in ("serve", "launch"):
            p.add_argument("--v1", action="store_true", help="pop out the V1 page (/) instead of the V2 dashboard (/v2)")
        if name == "serve":
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--allow-nonloopback", action="store_true")
            p.add_argument("--no-browser", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "snippet":
        print(json.dumps(snippet(), indent=2))
        return 0
    return {"serve": cmd_serve, "validate": cmd_validate, "launch": cmd_launch}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
