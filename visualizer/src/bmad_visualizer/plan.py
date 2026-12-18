"""Plan view data (V2-025 to V2-031): locate, read, validate and derive the project plan file. Standard library only.

The plan file is untrusted. Nothing here raises to the caller: a problem becomes an `error` result that names the field and the
work package (never file content), and a missing file is `no_plan`. Every limit is in the constants below (design section 4, R17).
"""
import hashlib
import json
import math
import os
import re
import threading
import tomllib
from collections import deque
from datetime import datetime, timedelta

CONFIG = "bmad-visualizer.toml"   # key plan_file; the environment variable BMV_PLAN_FILE overrides it
ENV = "BMV_PLAN_FILE"
MAX_FILE, MAX_CONFIG = 1024 * 1024, 64 * 1024
MAX_PACKAGES, MAX_OWNERS, MAX_MILESTONES, MAX_PREDS, MAX_STR, MAX_HOURS = 500, 200, 100, 50, 200, 10000
STATUSES = ("actual", "forecast", "waiting on human")
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
GAP_MIN, GAP_WIDTH = 1.0, 0.5     # an idle stretch of the done axis longer than this (hours) is drawn this wide
RECHECK = 10                      # re-read and re-hash every this many checks even when size and mtime are unchanged


class PlanError(Exception):
    pass


def tilde(path):
    """A path for display: inside the user's home folder it starts with ~, so no user name appears (V2-039, R20)."""
    home = os.path.expanduser("~")
    if not os.path.isabs(home) or os.path.dirname(home) == home or not os.path.isabs(path):
        return path
    for conv in (os.path.abspath, os.path.realpath):
        try:
            h, p = conv(home), conv(path)
            if os.path.commonpath([os.path.normcase(h), os.path.normcase(p)]) == os.path.normcase(h):
                rel = os.path.relpath(p, h)
                return "~" if rel == "." else "~" + os.sep + rel
        except (ValueError, OSError):
            pass
    return path


# ---------------------------------------------------------------- locate
def locate(root, environ):
    """-> ("none", why) | ("error", message) | ("file", real_path, path_as_configured)"""
    value = environ.get(ENV)
    if not value:
        try:
            with open(os.path.join(root, CONFIG), "rb") as f:
                raw = f.read(MAX_CONFIG + 1)
        except FileNotFoundError:
            return "none", "No plan file is configured. Set plan_file in %s, or the environment variable %s." % (CONFIG, ENV)
        except OSError:
            return "error", "%s cannot be read." % CONFIG
        if len(raw) > MAX_CONFIG:
            return "error", "%s is larger than 64 KiB." % CONFIG
        try:
            value = tomllib.loads(raw.decode("utf-8")).get("plan_file")
        except Exception:
            return "error", "%s is not valid TOML." % CONFIG
        if value is None:
            return "none", "No plan file is configured. Set plan_file in %s, or the environment variable %s." % (CONFIG, ENV)
        if not isinstance(value, str) or not value:
            return "error", "plan_file in %s must be a path as text." % CONFIG
    if value.startswith(("\\\\", "//")) or "\0" in value:
        return "error", "plan_file must not be a network path."
    try:
        real_root = os.path.realpath(root)
        real = os.path.realpath(os.path.join(root, value))
        inside = os.path.commonpath([os.path.normcase(real_root), os.path.normcase(real)]) == os.path.normcase(real_root)
    except (ValueError, OSError):
        inside = False
    if not inside:
        return "error", "plan_file must be inside the project folder."
    if not os.path.exists(real):
        return "none", "No plan file found at %s." % _n(tilde(value))
    if not os.path.isfile(real):
        return "error", "plan_file is not a regular file."
    return "file", real, value


# ---------------------------------------------------------------- validate
def _n(v):
    """A name from the file that is safe to put in a message."""
    return "".join(c for c in v[:60] if c.isprintable()) if isinstance(v, str) else "?"


def _text(v, what, empty=False):
    if not isinstance(v, str) or (not v and not empty) or len(v) > MAX_STR:
        raise PlanError("%s must be text of %d to %d characters" % (what, 0 if empty else 1, MAX_STR))
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        raise PlanError("%s has characters that cannot be shown" % what) from None
    return v


def _when(v, what):
    if not isinstance(v, str) or len(v) > 40:
        raise PlanError("%s must be a local time such as 2026-12-16T09:00" % what)
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        raise PlanError("%s must be a local time such as 2026-12-16T09:00" % what) from None
    if t.tzinfo is not None:
        raise PlanError("%s must not have a time zone (the plan uses local time)" % what)
    return t


def _hours(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0 or v > MAX_HOURS:
        raise PlanError("%s must be a number from 0 to %d" % (what, MAX_HOURS))
    return v


def _owners(o):
    if o is None:
        raise PlanError("owners is missing")
    if not isinstance(o, dict):
        raise PlanError("owners must be an object")
    if len(o) > MAX_OWNERS:
        raise PlanError("owners has more than %d owners" % MAX_OWNERS)
    out = {}
    for k, v in o.items():
        _text(k, "owners key")
        if not isinstance(v, list) or len(v) not in (2, 3):
            raise PlanError("owners %s must be [name, title] or [name, title, colour]" % _n(k))
        color = v[2] if len(v) == 3 and isinstance(v[2], str) and COLOR.match(v[2]) else None
        out[k] = {"id": k, "name": _text(v[0], "owners %s name" % _n(k)), "title": _text(v[1], "owners %s title" % _n(k), True), "color": color}
    return out


def _package(p, i, owners):
    wbs = p.get("wbs")
    tag = "package " + _n(wbs) if isinstance(wbs, str) and wbs else "work_packages[%d]" % i
    try:
        k = {"wbs": _text(wbs, "wbs"), "name": _text(p.get("name"), "name")}
        if p.get("owner") not in owners or not isinstance(p.get("owner"), str):
            raise PlanError("owner is missing or not listed in owners")
        k["owner"] = p["owner"]
        pr = p.get("predecessors")
        if not isinstance(pr, list) or len(pr) > MAX_PREDS:
            raise PlanError("predecessors must be a list of at most %d work packages" % MAX_PREDS)
        k["preds"] = list(dict.fromkeys(_text(x, "a predecessor") for x in pr))
        if p.get("status") not in STATUSES:
            raise PlanError("status must be one of: " + ", ".join(STATUSES))
        k["status"] = p["status"]
        if k["status"] == "actual":
            k["start"], k["finish"] = _when(p.get("start"), "start"), _when(p.get("finish"), "finish")
            if k["finish"] < k["start"]:
                raise PlanError("finish is before start")
        else:
            d = p.get("duration_h")
            if not isinstance(d, dict) or "likely" not in d:
                raise PlanError("duration_h with a likely value is required")
            k["dur"] = {m: _hours(d[m], "duration_h " + m) for m in ("low", "likely", "high") if m in d}
            if not k["dur"].get("low", 0) <= k["dur"]["likely"] <= k["dur"].get("high", MAX_HOURS):
                raise PlanError("duration_h must satisfy low <= likely <= high")
    except PlanError as ex:
        raise PlanError("%s: %s" % (tag, ex)) from None
    return k


def parse(raw):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise PlanError("The plan file is not valid UTF-8.") from None

    def refuse(_c):
        raise ValueError

    try:
        d = json.loads(text, parse_constant=refuse)
    except Exception:
        raise PlanError("The plan file is not valid JSON.") from None
    if not isinstance(d, dict):
        raise PlanError("The plan file must hold one JSON object.")
    return derive(d)


# ---------------------------------------------------------------- derive
def derive(d):
    if "now" not in d:
        raise PlanError("now is missing")
    now = _when(d["now"], "now")
    owners = _owners(d.get("owners"))
    wp = d.get("work_packages")
    if wp is None:
        raise PlanError("work_packages is missing")
    if not isinstance(wp, list):
        raise PlanError("work_packages must be a list")
    if len(wp) > MAX_PACKAGES:
        raise PlanError("work_packages has %d work packages; the limit is %d work packages" % (len(wp), MAX_PACKAGES))
    pk, idx = [], {}
    for i, p in enumerate(wp):
        if not isinstance(p, dict):
            raise PlanError("work_packages[%d] must be an object" % i)
        k = _package(p, i, owners)
        if k["wbs"] in idx:
            raise PlanError("package %s: wbs is used twice" % _n(k["wbs"]))
        idx[k["wbs"]] = i
        pk.append(k)
    n = len(pk)
    for k in pk:
        for q in k["preds"]:
            if q not in idx:
                raise PlanError("package %s: unknown predecessor %s" % (_n(k["wbs"]), _n(q)))
    milestones = d.get("milestones")
    if milestones is not None and (not isinstance(milestones, list) or len(milestones) > MAX_MILESTONES):
        raise PlanError("milestones must be a list of at most %d milestones" % MAX_MILESTONES)
    ms = []
    for m in milestones or []:
        if not isinstance(m, list) or len(m) != 2:
            raise PlanError("each milestone must be [name, wbs]")
        name = _text(m[0], "a milestone name")
        if m[1] not in idx:
            raise PlanError('milestone "%s": unknown wbs %s' % (_n(name), _n(m[1])))
        ms.append((name, m[1]))

    # topological order (Kahn) with ancestor sets as integer bitsets; a leftover node means a cycle
    preds = [[idx[q] for q in k["preds"]] for k in pk]
    users = [[] for _ in range(n)]
    left = [len(x) for x in preds]
    for i, x in enumerate(preds):
        for q in x:
            users[q].append(i)
    ready, order, anc = deque(i for i in range(n) if not left[i]), [], [0] * n
    while ready:
        i = ready.popleft()
        order.append(i)
        for u in users[i]:
            anc[u] |= anc[i] | (1 << i)
            left[u] -= 1
            if not left[u]:
                ready.append(u)
    if len(order) < n:
        raise PlanError("dependency cycle involving " + ", ".join(_n(pk[i]["wbs"]) for i in range(n) if left[i])[:200])
    direct = [[q for q in x if not any(anc[r] >> q & 1 for r in x if r != q)] for x in preds]

    # forecast: unfinished work starts when its unfinished predecessors are likely finished (zero is now)
    todo = [k["status"] != "actual" for k in pk]
    fin = {}  # package -> {low|likely|high: (start, finish)} in hours after now
    for i in order:
        if todo[i]:
            dur = pk[i]["dur"]
            fin[i] = {}
            for m in ("low", "likely", "high"):
                s = max((fin[q][m][1] for q in preds[i] if todo[q]), default=0)
                fin[i][m] = (s, s + dur.get(m, dur["likely"]))
    def has_range(i):  # a range is drawn only where the package and every unfinished ancestor give low or high
        return all("low" in pk[j]["dur"] or "high" in pk[j]["dur"] for j in range(n) if (j == i or anc[i] >> j & 1) and todo[j])
    ranged = {i for i in fin if has_range(i)}
    crit = []
    if fin:
        c = max(sorted(fin), key=lambda i: fin[i]["likely"][1])
        crit.append(c)
        while True:
            qs = sorted(q for q in preds[c] if todo[q])
            if not qs:
                break
            c = max(qs, key=lambda i: fin[i]["likely"][1])
            crit.append(c)

    # done axis: clock time, with idle stretches longer than GAP_MIN squeezed to GAP_WIDTH
    def hrs(t):
        return (t - now).total_seconds() / 3600
    iv = sorted((hrs(k["start"]), hrs(k["finish"])) for k in pk if k["status"] == "actual")
    pts = sorted({0.0, *(p for s, f in iv for p in (s, f))})
    pos, squeezed, j, reach = {pts[0]: 0.0}, [], 0, float("-inf")
    for a, b in zip(pts, pts[1:], strict=False):
        while j < len(iv) and iv[j][0] <= a:
            reach, j = max(reach, iv[j][1]), j + 1
        w = b - a
        if reach < b and w > GAP_MIN:
            squeezed.append((pos[a], round(w, 2)))
            w = GAP_WIDTH
        pos[b] = pos[a] + w
    zero = pos[0.0]
    gaps = [{"x": round(x - zero, 4), "hours": h} for x, h in squeezed]

    def label(p):
        t = now + timedelta(hours=p)
        return "%02d:%02d" % (t.hour, t.minute) if t.date() == now.date() else "%s %d %02d:%02d" % (t.strftime("%b"), t.day, t.hour, t.minute)
    ticks = [{"x": round(pos[p] - zero, 4), "label": label(p)} for p in pts]

    rows, xs = [], [0.0]
    for i, k in enumerate(pk):
        if k["status"] == "actual":
            x0, x1 = pos[hrs(k["start"])] - zero, pos[hrs(k["finish"])] - zero
        else:
            x0, x1 = fin[i]["likely"]
        r = {"wbs": k["wbs"], "name": k["name"], "owner": k["owner"], "status": k["status"], "x0": round(x0, 4), "x1": round(x1, 4),
             "preds": [pk[q]["wbs"] for q in direct[i]], "critical": i in crit}
        if i in ranged:
            r["lo"], r["hi"] = round(fin[i]["low"][1], 4), round(fin[i]["high"][1], 4)
            xs += [r["lo"], r["hi"]]
        xs += [r["x0"], r["x1"]]
        rows.append(r)
    mstones = [{"name": name, "wbs": w, "x": rows[idx[w]]["x1"]} for name, w in ms]
    return {"now": d["now"] if isinstance(d["now"], str) else "", "owners": list(owners.values()), "packages": rows, "milestones": mstones,
            "ticks": ticks, "gaps": gaps, "xmin": min(xs + [t["x"] for t in ticks]), "xmax": max(xs)}


# ---------------------------------------------------------------- watch
def _stat(loc):
    if loc[0] != "file":
        return None
    try:
        s = os.stat(loc[1])
        return s.st_size, s.st_mtime_ns
    except OSError:
        return None


class Watcher:
    """Keeps the latest result. poll() is meant for a worker thread (a stalled drive must not block the event loop)."""

    def __init__(self, root, environ=None):
        self.root = os.path.abspath(root)
        self.environ = os.environ if environ is None else environ
        self.name = "~" if tilde(self.root) == "~" else os.path.basename(self.root) or self.root  # a home folder's name is a user name
        self.lock, self.n, self.sig, self.hash = threading.Lock(), 0, None, None
        self.view = (0, {"state": "no_plan", "message": "Checking the plan file.", "source": ""})

    def poll(self):
        """One check. True when what the page should show has changed."""
        with self.lock:
            self.n += 1
            try:
                loc = locate(self.root, self.environ)
                sig = (loc, _stat(loc))
                if sig == self.sig and self.n % RECHECK:
                    return False
                self.sig = sig
                result = self._build(loc)
            except Exception:
                self.hash = None
                result = {"state": "error", "message": "The plan could not be checked.", "source": ""}
            if result is None or result == self.view[1]:
                return False
            self.view = (self.view[0] + 1, result)
            return True

    def _build(self, loc):
        if loc[0] == "none":
            self.hash = None
            return {"state": "no_plan", "message": loc[1], "source": ""}
        if loc[0] == "error":
            self.hash = None
            return {"state": "error", "message": loc[1], "source": ""}
        _, real, shown = loc
        try:
            with open(real, "rb") as f:
                raw = f.read(MAX_FILE + 1)
            if len(raw) > MAX_FILE:
                raise PlanError("The plan file is larger than 1 MiB.")
            h = (real, hashlib.sha256(raw).hexdigest())
            if h == self.hash:
                return None
            self.hash = h
            return {"state": "ok", "message": "", "source": tilde(shown), "plan": parse(raw)}
        except PlanError as ex:
            return {"state": "error", "message": str(ex), "source": tilde(shown)}
        except OSError:
            self.hash = None
            return {"state": "error", "message": "The plan file cannot be read.", "source": tilde(shown)}

    def snapshot(self):
        rev, result = self.view
        return dict(result, rev=rev, project=self.name, project_path=tilde(self.root))
