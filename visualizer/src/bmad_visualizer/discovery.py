"""Role discovery: layered union by role code of config.toml layers, skill manifest, skill folders, roster.toml (V1-025..030)."""
import csv
import os
import re
import tomllib

PREFIX = "bmad-agent-"
SKILL_DIRS = (".claude/skills", ".agents/skills", ".cursor/skills", ".github/skills", ".codex/skills", ".gemini/skills")
CFG_LAYERS = ("config.toml", "custom/config.toml", "custom/config.user.toml")
FIELDS = ("name", "title", "icon", "description", "skill")


def _toml(path, warns):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return None
    except Exception as ex:
        warns.append("cannot parse %s: %s" % (path.replace("\\", "/"), type(ex).__name__))
        return None


def _agents_table(d):
    """{code: dict} from [agents.<code>], [roles.<code>], or arrays of tables with a `code` key."""
    out = {}
    for key in ("agents", "roles", "agent", "role", "members", "member"):
        v = d.get(key) if isinstance(d, dict) else None
        if isinstance(v, dict):
            for code, a in v.items():
                if isinstance(a, dict):
                    out[str(code)] = a
        elif isinstance(v, list):
            for a in v:
                if isinstance(a, dict) and a.get("code"):
                    out[str(a["code"])] = a
    return out


def _frontmatter(path, warns):
    try:
        with open(path, encoding="utf-8") as f:
            t = f.read(4000)
    except OSError:
        return {}
    except UnicodeError as ex:
        warns.append("cannot parse %s: %s" % (path.replace("\\", "/"), type(ex).__name__))
        return {}
    m = re.match(r"^---\s*\n(.*?)\n---", t, re.S)
    out = {}
    if m:
        for ln in m.group(1).splitlines():
            k, _, v = ln.partition(":")
            if k.strip() in ("name", "description"):
                out[k.strip()] = v.strip().strip("'\"")
    return out


def discover(project_root):
    roles, warns = {}, []
    root = os.path.abspath(project_root)
    bmad = os.path.join(root, "_bmad")

    def role(code):
        return roles.setdefault(code, {"code": code, "name": None, "title": None, "icon": None, "description": None,
                                       "skill": None, "menu": [], "sources": [], "installed": False, "configured": False})

    def src(r, s, configured=False):
        if s not in r["sources"]:
            r["sources"].append(s)
        if configured:
            r["configured"] = True

    def merge(r, a):
        for k in FIELDS:
            if isinstance(a.get(k), str):
                r[k] = a[k]

    central = False
    for layer in CFG_LAYERS:  # later layers override earlier ones
        d = _toml(os.path.join(bmad, layer), warns)
        for code, a in _agents_table(d or {}).items():
            r = role(code)
            merge(r, a)
            src(r, "_bmad/config.toml", True)
            central = True
    version = None
    d = _toml(os.path.join(bmad, "config.toml"), warns) or {}
    for k in ("bmad_version", "version"):
        if isinstance(d.get(k), str):
            version = d[k]
    mp = os.path.join(bmad, "_config", "skill-manifest.csv")
    manifest = os.path.exists(mp)
    if manifest:
        try:
            with open(mp, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    kind = (row.get("kind") or row.get("type") or "agent").strip()
                    sk = (row.get("skill") or row.get("name") or row.get("id") or "").strip()
                    if kind != "agent" or not sk:
                        continue
                    known = next((r for r in roles.values() if r["skill"] == sk), None)
                    r = known or role(sk[len(PREFIX):] if sk.startswith(PREFIX) else sk)
                    r["skill"] = r["skill"] or sk
                    if not r["title"] and row.get("description"):
                        r["description"] = r["description"] or row["description"]
                    src(r, "skill-manifest.csv", True)
        except Exception as ex:
            warns.append("cannot parse skill-manifest.csv: %s" % type(ex).__name__)
    if not version:
        mf = os.path.join(bmad, "_config", "manifest.yaml")
        try:
            m = re.search(r"^\s*version:\s*['\"]?([\w.\-]+)", open(mf, encoding="utf-8").read(), re.M)
            version = m.group(1) if m else None
        except (OSError, UnicodeError):
            pass
    rp = os.path.join(root, "roster.toml")
    roster = os.path.exists(rp)
    if roster:
        for code, a in _agents_table(_toml(rp, warns) or {}).items():
            r = role(code)
            merge(r, a)
            src(r, "roster.toml", True)
    for sd in SKILL_DIRS:
        base = os.path.join(root, *sd.split("/"))
        if not os.path.isdir(base):
            continue
        for fn in sorted(os.listdir(base)):
            if not fn.startswith(PREFIX) or not os.path.isdir(os.path.join(base, fn)):
                continue
            code = fn[len(PREFIX):]
            r = next((x for x in roles.values() if x["skill"] == fn), None) or role(code)
            fm = _frontmatter(os.path.join(base, fn, "SKILL.md"), warns)
            ag = {}
            cp = os.path.join(base, fn, "customize.toml")
            cd = _toml(cp, warns)
            if cd is not None:
                ag = cd.get("agent") if isinstance(cd.get("agent"), dict) else {}
            for k in ("name", "title", "icon", "description"):
                if r[k] is None:
                    r[k] = ag.get(k) if isinstance(ag.get(k), str) else (fm.get(k) if k in fm else None)
            r["skill"] = r["skill"] or fn
            if not r["menu"] and isinstance(ag.get("menu"), list):
                r["menu"] = [{"code": str(m.get("code", "")), "description": str(m.get("description", ""))}
                             for m in ag["menu"] if isinstance(m, dict)]
            r["installed"] = True
            src(r, "skills", False)
    if central or manifest:
        layout = "central-v6.12.4"
    elif roster:
        layout = "roster-toml"
    else:
        layout = "fallback"
    out = sorted(roles.values(), key=lambda r: r["code"].encode())
    return {"layout": layout, "bmad_version": version, "fallback": layout == "fallback", "roles": out, "warnings": warns}


def signature(project_root):
    """Cheap change signature over every discovery input (mtime, size)."""
    root = os.path.abspath(project_root)
    sig = []
    paths = [os.path.join(root, "_bmad", *p.split("/")) for p in CFG_LAYERS]
    paths += [os.path.join(root, "_bmad", "_config", "skill-manifest.csv"), os.path.join(root, "roster.toml")]
    for sd in SKILL_DIRS:
        base = os.path.join(root, *sd.split("/"))
        if os.path.isdir(base):
            paths.append(base)
            for fn in os.listdir(base):
                if fn.startswith(PREFIX):
                    paths += [os.path.join(base, fn), os.path.join(base, fn, "customize.toml"), os.path.join(base, fn, "SKILL.md")]
    for p in paths:
        try:
            s = os.stat(p)
            sig.append((p, s.st_mtime_ns, s.st_size))
        except OSError:
            pass
    return tuple(sig)
