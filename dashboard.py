import asyncio
import hmac
import json
import io
import os
import re
import secrets
import time
import uuid
from collections import defaultdict
from datetime import timedelta
from urllib.parse import unquote, urlencode, urlparse

import requests
from discord import app_commands
from PIL import Image
from flask import Response, abort, jsonify, make_response, redirect, request, send_file, session

API = "https://discord.com/api/v10"
CLIENT_ID = os.getenv("CLIENT_ID", "")
CLIENT_SECRET = os.getenv("CLIENT_SECRET", "")
REDIRECT_URI = os.getenv("REDIRECT_URI", "")

STYLE_KEYS = {"panel_title": 100, "panel_description": 2000, "panel_color": 7, "panel_image": 400,
              "panel_footer": 100, "ticket_title": 100, "ticket_description": 2000, "ticket_color": 7,
              "ticket_image": 400, "select_placeholder": 100, "button_label": 40, "button_emoji": 10}
W_BOOL = ("enabled", "dm_enabled", "leave_enabled", "card_enabled")
W_ID = ("channel", "leave_channel")
W_STR = {"content": 200, "title": 100, "description": 2000, "color": 7, "footer": 100, "dm_title": 100,
         "dm_description": 2000, "leave_title": 100, "leave_description": 2000, "leave_color": 7,
         "card_title": 100, "card_subtitle": 100}


UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
BASE = REDIRECT_URI.rsplit("/callback", 1)[0]
NAME_RE = r"\d+_[0-9a-f]{16}\.(png|jpg|gif|webp)"
MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def sniff(b):
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if b.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if b.startswith(b"GIF8"):
        return "gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"


def upload_path(url):
    """Chemin local d'une image importée via le dashboard (None si invalide)."""
    if not url or not url.startswith(BASE + "/img/"):
        return None
    name = url.rsplit("/", 1)[1]
    p = os.path.join(UPLOAD_DIR, name)
    return p if re.fullmatch(NAME_RE, name) and os.path.isfile(p) else None


def uploaded(v):
    return v if upload_path(v) else ""


def num(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


DATABASE_URL = os.getenv("DATABASE_URL", "")
PG_READY = False   # tant que la lecture initiale a échoué, on n'écrase JAMAIS la base distante


def _pg():
    import ssl
    import pg8000.native
    u = urlparse(DATABASE_URL)
    c = pg8000.native.Connection(unquote(u.username or ""), password=unquote(u.password or ""), host=u.hostname,
                                 port=u.port or 5432, database=u.path.lstrip("/"),
                                 ssl_context=ssl.create_default_context(), timeout=8)
    c.run("CREATE TABLE IF NOT EXISTS kv (k text PRIMARY KEY, v text)")
    c.run("CREATE TABLE IF NOT EXISTS files (name text PRIMARY KEY, data bytea)")
    return c


def pg_load():
    global PG_READY
    if not DATABASE_URL:
        return None
    for _ in range(3):
        try:
            c = _pg()
            rows = c.run("SELECT v FROM kv WHERE k = 'db'")
            c.close()
            PG_READY = True
            return json.loads(rows[0][0]) if rows else None
        except Exception as e:
            print("Base de données (lecture) :", e)
            time.sleep(2)
    return None


def pg_save(payload):
    if not (DATABASE_URL and PG_READY):
        return
    try:
        c = _pg()
        c.run("INSERT INTO kv (k, v) VALUES ('db', :v) ON CONFLICT (k) DO UPDATE SET v = :v", v=payload)
        c.close()
    except Exception as e:
        print("Base de données (écriture) :", e)


def pg_put_file(name, data):
    if not (DATABASE_URL and PG_READY):
        return
    try:
        c = _pg()
        c.run("INSERT INTO files (name, data) VALUES (:n, :d) ON CONFLICT (name) DO UPDATE SET data = :d", n=name, d=data)
        c.close()
    except Exception as e:
        print("Base de données (fichier) :", e)


def pg_restore_files():
    if not (DATABASE_URL and PG_READY):
        return
    try:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        c = _pg()
        for name, data in c.run("SELECT name, data FROM files"):
            p = os.path.join(UPLOAD_DIR, name)
            if re.fullmatch(NAME_RE, name) and not os.path.exists(p):
                with open(p, "wb") as f:
                    f.write(bytes(data))
        c.close()
    except Exception as e:
        print("Base de données (restauration) :", e)


PERMS = 1099914407030   # permissions minimales demandées au bot (pas Administrateur)
DANGER = ("administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages", "kick_members",
          "ban_members", "moderate_members", "mention_everyone", "manage_webhooks", "manage_nicknames")
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' https://cdn.discordapp.com data:; connect-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'; object-src 'none'")
HITS = defaultdict(list)


def limited(key, n, per=60):
    now = time.time()
    h = [t for t in HITS[key] if now - t < per]
    if len(h) >= n:
        HITS[key] = h
        return True
    h.append(now)
    HITS[key] = h
    if len(HITS) > 5000:
        for k in [k for k, v in HITS.items() if not v or now - v[-1] > per]:
            del HITS[k]
    return False


def init_dashboard(app, bot, get_conf, save, post_panel, default_perm, send_log):
    https = REDIRECT_URI.startswith("https")
    app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    app.config.update(SESSION_COOKIE_NAME="__Host-eclipse" if https else "eclipse", SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=https,
                      PERMANENT_SESSION_LIFETIME=timedelta(days=14), MAX_CONTENT_LENGTH=3 * 1024 * 1024)

    @app.before_request
    def protect():
        ip = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or request.remote_addr
        p = request.path
        if p in ("/login", "/callback"):
            hit = limited(("auth", ip), 10)
        elif p.startswith("/api/"):
            hit = limited(("api", ip), 120)
            if request.method == "POST":
                hit = hit or limited(("w", (session.get("u") or {}).get("id", ip)), 30)
                tok = request.headers.get("X-CSRF-Token", "")
                if not session.get("csrf") or not hmac.compare_digest(tok, session["csrf"]):
                    return jsonify(error="Session expirée, recharge la page"), 403
        else:
            return None
        return (jsonify(error="Trop de requêtes, réessaie dans une minute"), 429) if hit else None

    @app.after_request
    def headers(r):
        r.headers.update({"Content-Security-Policy": CSP, "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                          "Referrer-Policy": "same-origin", "Permissions-Policy": "geolocation=(), camera=(), microphone=()"})
        if https:
            r.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.path.startswith("/api/"):
            r.headers["Cache-Control"] = "no-store"
        return r

    def audit(g, what):
        u = session["u"]
        asyncio.run_coroutine_threadsafe(send_log(g, get_conf(g.id), "🌐 Dashboard",
                                                  f"**{u['name']}** (`{u['id']}`) a modifié : {what}", 0x5865F2), bot.loop)

    def fail(msg, code):
        abort(make_response(jsonify(error=msg), code))

    def can_manage(g, uid):
        m = g.get_member(uid)
        return bool(m) and (g.owner_id == uid or m.guild_permissions.manage_guild or m.guild_permissions.administrator)

    def guard(gid):
        u = session.get("u")
        if not u:
            fail("Connecte-toi", 401)
        g = bot.get_guild(int(gid)) if str(gid).isdigit() else None
        if not g or not can_manage(g, int(u["id"])):
            fail("Accès refusé", 403)
        return g

    def s(v, n):
        return str(v or "")[:n]

    def color(v, old):
        return v if re.fullmatch(r"#?[0-9a-fA-F]{6}", v or "") else old

    def ids(vals, valid):
        out = []
        for v in vals or []:
            try:
                if int(v) in valid and int(v) not in out:
                    out.append(int(v))
            except (TypeError, ValueError):
                pass
        return out

    def one(v, valid):
        try:
            return int(v) if int(v) in valid else None
        except (TypeError, ValueError):
            return None

    # ---------- OAuth ----------
    @app.route("/login")
    def login():
        session["state"] = secrets.token_urlsafe(16)
        q = urlencode({"client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code",
                       "scope": "identify", "state": session["state"]})
        return redirect(f"{API}/oauth2/authorize?{q}")

    @app.route("/callback")
    def callback():
        if not request.args.get("code") or request.args.get("state") != session.pop("state", None):
            return redirect("/")
        r = requests.post(f"{API}/oauth2/token", data={
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code",
            "code": request.args["code"], "redirect_uri": REDIRECT_URI}, timeout=10)
        if r.status_code != 200:
            return redirect("/")
        me = requests.get(f"{API}/users/@me", headers={"Authorization": f"Bearer {r.json()['access_token']}"}, timeout=10).json()
        session.clear()
        session.permanent = True
        session["csrf"] = secrets.token_urlsafe(32)
        session["u"] = {"id": me["id"], "name": me.get("global_name") or me["username"], "avatar": me.get("avatar")}
        return redirect("/")

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect("/")

    @app.route("/")
    def index():
        return Response(PAGE, mimetype="text/html")

    @app.get("/img/<name>")
    def serve_img(name):
        p = os.path.join(UPLOAD_DIR, name)
        if not re.fullmatch(NAME_RE, name) or not os.path.isfile(p):
            abort(404)
        r = send_file(p, mimetype=MIME[name.rsplit(".", 1)[1]])
        r.headers["Cache-Control"] = "public, max-age=86400"
        return r

    @app.post("/api/g/<gid>/upload")
    def api_upload(gid):
        g = guard(gid)
        if limited(("up", session["u"]["id"]), 10):
            fail("Trop d'envois, patiente un peu", 429)
        data = request.get_data()
        ext = sniff(data[:16])
        try:
            im = Image.open(io.BytesIO(data))
            ok = bool(ext) and len(data) <= 2 * 1024 * 1024 and im.width * im.height <= 25_000_000
        except Exception:
            ok = False
        if not ok:
            fail("Image PNG, JPG, GIF ou WEBP de 2 Mo maximum", 400)
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        if len([f for f in os.listdir(UPLOAD_DIR) if f.startswith(f"{g.id}_")]) >= 30:
            fail("Limite de 30 images atteinte pour ce serveur", 400)
        name = f"{g.id}_{secrets.token_hex(8)}.{ext}"
        with open(os.path.join(UPLOAD_DIR, name), "wb") as f:
            f.write(data)
        pg_put_file(name, data)
        return jsonify(url=f"{BASE}/img/{name}")

    # ---------- API ----------
    @app.route("/api/me")
    def api_me():
        u = session.get("u")
        if not u:
            return jsonify(user=None, configured=bool(CLIENT_ID and CLIENT_SECRET and REDIRECT_URI),
                           invite=f"https://discord.com/oauth2/authorize?client_id={CLIENT_ID}&scope=bot+applications.commands&permissions={PERMS}")
        guilds = [{"id": str(g.id), "name": g.name, "icon": g.icon.url if g.icon else None}
                  for g in bot.guilds if can_manage(g, int(u["id"]))]
        invite = f"https://discord.com/oauth2/authorize?client_id={CLIENT_ID}&scope=bot+applications.commands&permissions={PERMS}"
        return jsonify(user=u, guilds=guilds, invite=invite, csrf=session.get("csrf"))

    @app.route("/api/g/<gid>")
    def api_guild(gid):
        g = guard(gid)
        c = get_conf(g.id)
        st = lambda x: str(x) if x else None
        cmds = [{"name": x.qualified_name, "desc": x.description,
                 "req": ", ".join(n.replace("_", " ") for n, v in default_perm[x.qualified_name] if v) if x.qualified_name in default_perm else ""}
                for x in bot.tree.walk_commands() if isinstance(x, app_commands.Command)]
        w = dict(c["welcome"])
        for k in W_ID:
            w[k] = st(w.get(k))
        for k in ("autoroles", "bot_roles"):
            w[k] = [str(i) for i in w.get(k, [])]
        return jsonify(
            name=g.name, icon=g.icon.url if g.icon else None,
            channels=[{"id": str(x.id), "name": "#" + x.name} for x in g.text_channels],
            categories=[{"id": str(x.id), "name": x.name} for x in g.categories],
            roles=[{"id": str(r.id), "name": r.name, "color": str(r.color) if r.color.value else "#99aab5"}
                   for r in reversed(g.roles) if not r.is_default() and not r.managed],
            commands=cmds,
            conf={"ticket_category": st(c["ticket_category"]), "staff_role": st(c["staff_role"]),
                  "ticket_style": c["ticket_style"],
                  "ticket_reasons": [dict(r, roles=[str(i) for i in r.get("roles", [])]) for r in c["ticket_reasons"]],
                  "welcome": w,
                  "perms": {k: [str(i) for i in v.get("roles", [])] for k, v in c["perms"].items()},
                  "log_channel": st(c["log_channel"]), "log_types": c["log_types"],
                  "staff_roles": [str(i) for i in dict.fromkeys(c.get("staff_roles", []) + ([c["staff_role"]] if c["staff_role"] else []))], "modules": {k: v["level"] for k, v in c["modules"].items()},
                  "invites": {"config": c["invites"]["config"], "style": c["invites"]["style"]}})

    @app.post("/api/g/<gid>/panel")
    def api_panel(gid):
        g = guard(gid)
        ch = g.get_channel(int((request.get_json(force=True) or {}).get("channel") or 0))
        if ch is None:
            fail("Salon introuvable", 400)
        if limited(("panel", g.id), 5):
            fail("Trop d'envois, patiente un peu", 429)
        try:
            asyncio.run_coroutine_threadsafe(post_panel(ch, g), bot.loop).result(timeout=15)
        except Exception:
            fail("Envoi impossible (permissions du bot dans ce salon ?)", 500)
        audit(g, f"panneau de tickets envoyé dans #{ch.name}")
        return jsonify(ok=True)

    @app.post("/api/g/<gid>/<section>")
    def api_save(gid, section):
        g = guard(gid)
        c = get_conf(g.id)
        d = request.get_json(force=True) or {}
        chans = {x.id for x in g.channels}
        roles = {r.id for r in g.roles}
        if section == "tickets":
            c["ticket_category"] = one(d.get("ticket_category"), chans)
            c["staff_roles"], c["staff_role"] = ids(d.get("staff_roles"), roles), None
            st = d.get("style") or {}
            for k, n in STYLE_KEYS.items():
                if k in st:
                    c["ticket_style"][k] = (color(s(st[k], n), c["ticket_style"][k]) if k.endswith("color")
                                            else uploaded(st[k]) if k.endswith("image") else s(st[k], n))
            reasons, used = [], set()
            for r in (d.get("reasons") or [])[:25]:
                if not s(r.get("label"), 100).strip():
                    continue
                rid = (re.sub(r"[^a-z0-9]", "", s(r.get("id"), 12).lower())
                       or re.sub(r"[^a-z0-9]", "", s(r.get("label"), 30).lower())[:10] or uuid.uuid4().hex[:8])
                while rid in used:
                    rid = rid[:10] + uuid.uuid4().hex[:2]
                used.add(rid)
                reasons.append({"id": rid, "label": s(r.get("label"), 100), "emoji": s(r.get("emoji"), 10),
                                "description": s(r.get("description"), 100), "roles": ids(r.get("roles"), roles)})
            c["ticket_reasons"] = reasons
        elif section == "welcome":
            w = c["welcome"]
            for k in W_BOOL:
                w[k] = bool(d.get(k))
            safe = {r.id for r in g.roles if r < g.me.top_role and not any(getattr(r.permissions, x) for x in DANGER)}
            lists = {}
            for k in ("autoroles", "bot_roles"):
                want = ids(d.get(k), roles)
                lists[k] = [i for i in want if i in safe]
                if len(lists[k]) < len(want):
                    fail("Certains rôles sont refusés : au-dessus du bot ou permissions sensibles", 400)
            w.update(lists)
            w["autorole"] = None
            for k in W_ID:
                w[k] = one(d.get(k), chans)
            w["image"] = uploaded(d.get("image"))
            w["card_bg"] = uploaded(d.get("card_bg"))
            th = d.get("thumbnail")
            w["thumbnail"] = th if th in ("avatar", "serveur", "aucune") or upload_path(th) else "avatar"
            for k, n in W_STR.items():
                if k in d:
                    w[k] = color(s(d[k], n), w[k]) if k.endswith("color") or k == "color" else s(d[k], n)
        elif section == "perms":
            if g.owner_id != int(session["u"]["id"]) and not g.get_member(int(session["u"]["id"])).guild_permissions.administrator:
                fail("Seul un administrateur peut modifier les permissions des commandes", 403)
            names = {x.qualified_name for x in bot.tree.walk_commands()}
            c["perms"] = {k: {"roles": r} for k, v in d.items() if k in names and (r := ids(v, roles))}
        elif section == "protect":
            for k in c["modules"]:
                if d.get(k) in ("off", "faible", "moyen", "fort"):
                    c["modules"][k]["level"] = d[k]
        elif section == "invites":
            cf, ic = d.get("config") or {}, c["invites"]["config"]
            ic["enabled"], ic["similar_check"] = bool(cf.get("enabled")), bool(cf.get("similar_check"))
            ic["min_age_days"], ic["similarity"] = num(cf.get("min_age_days"), 0, 365, 7), num(cf.get("similarity"), 50, 100, 80)
            sl, sc = d.get("style") or {}, c["invites"]["style"]
            for k, n in {"title": 100, "description": 1000, "color": 7, "line": 300, "footer": 100}.items():
                if k in sl:
                    sc[k] = color(s(sl[k], n), sc[k]) if k == "color" else s(sl[k], n)
            sc["image"] = uploaded(sl.get("image"))
            sc["thumbnail"] = sl.get("thumbnail") if sl.get("thumbnail") in ("serveur", "aucune") or upload_path(sl.get("thumbnail")) else "serveur"
        elif section == "logs":
            for k in c["log_types"]:
                c["log_types"][k] = bool(d.get(k))
        elif section == "general":
            c["log_channel"] = one(d.get("log_channel"), chans)
            c["staff_roles"], c["staff_role"] = ids(d.get("staff_roles"), roles), None
        else:
            fail("Section inconnue", 404)
        save()
        audit(g, {"tickets": "tickets", "welcome": "bienvenue / rôles auto", "perms": "permissions des commandes", "protect": "protections", "invites": "invitations", "general": "général", "logs": "types de logs"}.get(section, section))
        return jsonify(ok=True)


PAGE = r'''<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#06050b">
<title>Eclipse — Dashboard</title><style>
:root{--bg:#07070c;--s1:#0e0e16;--s2:#15151f;--s3:#1c1c2a;--line:#212134;--tx:#ececf4;--mut:#8e8ea6;--a:#ff7a3c;--b:#ff3d8b;--c:#7c5cff;--g:linear-gradient(120deg,var(--a),var(--b))}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--tx);font:14.5px/1.6 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;min-height:100vh;display:flex;flex-direction:column;position:relative}
body::before{content:'';position:fixed;inset:0;z-index:-1;background:radial-gradient(900px 480px at 50% -120px,#2d123f,transparent 70%),radial-gradient(600px 400px at 100% 100%,#1d0f2b,transparent 70%),linear-gradient(#ffffff07 1px,transparent 1px) 0 0/46px 46px,linear-gradient(90deg,#ffffff07 1px,transparent 1px) 0 0/46px 46px;-webkit-mask-image:linear-gradient(#000 40%,transparent);mask-image:linear-gradient(#000 40%,transparent)}
a{color:inherit;text-decoration:none;cursor:pointer}main{flex:1}.ic{width:18px;height:18px;flex:0 0 auto}
.top{position:sticky;top:0;z-index:20;display:flex;justify-content:space-between;align-items:center;padding:0 28px;height:64px;border-bottom:1px solid var(--line);background:rgba(7,7,12,.78);backdrop-filter:blur(18px)}
.logo{font-weight:800;letter-spacing:.22em;font-size:15px;display:flex;align-items:center;gap:11px}.orb{width:24px;height:24px;border-radius:50%;background:#000;box-shadow:0 0 0 2px #ff7a3caa,0 0 16px 3px #ff3d8b88}
#user{display:flex;gap:10px;align-items:center;color:var(--mut);font-size:13.5px}#user img{width:32px;height:32px;border-radius:50%;border:1px solid var(--line)}#user a{padding:7px 13px;border:1px solid var(--line);border-radius:10px;background:var(--s1)}#user a:hover{color:var(--tx);border-color:#ff3d8b88}
.hero{text-align:center;padding:84px 20px 10px}.eclipse{width:min(46vw,230px);aspect-ratio:1;margin:0 auto 36px;border-radius:50%;background:#000;box-shadow:0 0 0 3px #ffb36a44,0 0 44px 8px #ff7a1866,0 0 120px 34px #ff3d8b44,0 0 240px 70px #7c5cff2e;animation:pulse 7s ease-in-out infinite}
@keyframes pulse{50%{box-shadow:0 0 0 3px #ffb36a66,0 0 60px 12px #ff7a1888,0 0 150px 44px #ff3d8b55,0 0 280px 80px #7c5cff3a}}
h1{font-size:clamp(38px,7vw,70px);margin:0 0 14px;letter-spacing:.07em;font-weight:800;background:var(--g);-webkit-background-clip:text;background-clip:text;color:transparent}h2{margin:0;font-size:22px}
.hero p{color:var(--mut);max-width:580px;margin:0 auto 32px;font-size:16.5px}.cta{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.steps{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:14px;max-width:1000px;margin:64px auto 0;padding:0 20px}.steps div{border-left:2px solid #ff3d8b66;padding:2px 0 2px 16px;color:var(--mut)}.steps b{display:block;color:var(--tx);margin-bottom:2px}
.feats{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px;max-width:1000px;margin:36px auto 0;text-align:left;padding:0 20px 56px}
.feats div{background:linear-gradient(180deg,#11111b,#0c0c14);border:1px solid var(--line);border-radius:18px;padding:22px;transition:.25s}.feats div:hover{border-color:#ff3d8b66;transform:translateY(-4px);box-shadow:0 18px 40px #ff3d8b14}
.feats b{display:block;margin:14px 0 4px;font-size:15.5px}.feats span{color:var(--mut);font-size:13.5px}.ft{width:42px;height:42px;border-radius:12px;background:var(--g);display:grid;place-items:center;color:#fff;box-shadow:0 8px 22px #ff3d8b44}.ft .ic{width:20px;height:20px}
button,.btn{border:0;border-radius:11px;padding:11px 22px;font:600 14px Inter,system-ui,sans-serif;color:#fff;background:var(--g);cursor:pointer;display:inline-flex;align-items:center;gap:8px;transition:.15s;box-shadow:0 8px 24px #ff3d8b33,inset 0 1px 0 #ffffff33}
button:hover,.btn:hover{filter:brightness(1.1);transform:translateY(-1px)}button:active{transform:none}.ghost{background:var(--s2);border:1px solid var(--line);color:var(--tx);box-shadow:none}.ghost:hover{border-color:#ff3d8b88;filter:none}.sm{padding:6px 13px;font-size:13px;border-radius:9px}
.wrap{max-width:1000px;margin:0 auto;padding:42px 20px}.wrap h2{font-size:28px;margin-bottom:4px}.sub{color:var(--mut);margin:0 0 26px}.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:16px}
.gc{background:linear-gradient(180deg,#11111b,#0c0c14);border:1px solid var(--line);border-radius:20px;padding:26px 16px;display:flex;flex-direction:column;gap:8px;align-items:center;text-align:center;transition:.25s}
.gc:hover{border-color:#ff3d8b77;transform:translateY(-5px);box-shadow:0 18px 46px #ff3d8b1a}.gc img,.gc i{width:70px;height:70px;border-radius:50%;background:var(--s2);display:grid;place-items:center;font:700 26px sans-serif;font-style:normal;border:2px solid var(--line)}.gc span{color:var(--mut);font-size:13px}
.layout{display:grid;grid-template-columns:250px 1fr;gap:36px;max-width:1200px;margin:0 auto;padding:30px 24px 130px;width:100%}
aside{display:flex;flex-direction:column;gap:3px;position:sticky;top:94px;align-self:start}
aside a{display:flex;align-items:center;gap:12px;padding:10px 14px;border-radius:12px;color:var(--mut);transition:.15s;font-weight:550}
aside a:hover{background:var(--s1);color:var(--tx)}aside a.on{background:linear-gradient(90deg,#ff7a3c22,#ff3d8b10);color:#fff;box-shadow:inset 0 0 0 1px #ff3d8b33}aside a.on .ic{color:var(--a)}aside .back{margin-top:16px;border:1px solid var(--line);background:var(--s1)}
.gl{font-size:11px;letter-spacing:.13em;text-transform:uppercase;color:#6a6a88;margin:18px 14px 6px;font-weight:700}
.gh{display:flex;gap:12px;align-items:center;padding:12px;font-weight:700;border:1px solid var(--line);border-radius:14px;background:var(--s1);margin-bottom:6px}.gh img,.gh i{width:40px;height:40px;border-radius:12px;background:var(--s2);display:grid;place-items:center;font-style:normal;object-fit:cover}.gh span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
section{min-width:0}.ph{display:flex;align-items:center;gap:16px;margin-bottom:26px}.pi{width:50px;height:50px;border-radius:15px;background:var(--g);display:grid;place-items:center;color:#fff;box-shadow:0 10px 28px #ff3d8b44;flex:0 0 auto}.pi .ic{width:24px;height:24px}
.ph h2{font-size:26px;font-weight:750;line-height:1.2}.ph p{margin:3px 0 0;color:var(--mut)}
.card{background:linear-gradient(180deg,#10101a,#0c0c14);border:1px solid var(--line);border-radius:18px;padding:26px;margin-bottom:20px;box-shadow:inset 0 1px 0 #ffffff08,0 12px 34px #0005}
.card h3{margin:0 0 18px;font-size:16px;font-weight:650;padding-bottom:14px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px}.card h3::before{content:'';width:4px;height:16px;border-radius:2px;background:var(--g)}small{color:var(--mut);font-weight:400}
label{display:flex;flex-direction:column;gap:7px;font-size:13px;color:var(--mut);margin-bottom:16px;font-weight:550}
input,textarea,select{background:#0a0a11;border:1px solid var(--line);color:var(--tx);border-radius:11px;padding:11px 13px;font:inherit;max-width:100%;transition:.15s}
select{appearance:none;-webkit-appearance:none;padding-right:36px;background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1l5 5 5-5' fill='none' stroke='%238e8ea6' stroke-width='1.6' stroke-linecap='round'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 13px center}
input:hover,textarea:hover,select:hover{border-color:#34344f}input:focus,textarea:focus,select:focus{outline:0;border-color:var(--b);box-shadow:0 0 0 4px #ff3d8b1c}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 20px}.grid3{display:grid;grid-template-columns:80px 1fr 2fr;gap:0 14px}
.reason{border:1px solid var(--line);border-left:3px solid var(--b);border-radius:14px;padding:18px;margin-bottom:14px;background:#0c0c14}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:2px 0 10px;align-items:center}.cc{display:contents}
.chip{border:1px solid #7c5cff77;color:#b7a6ff;background:#7c5cff14;border-radius:99px;padding:3px 7px 3px 13px;font-size:13px}.chip b{cursor:pointer;margin-left:6px;padding:0 5px;border-radius:50%}.chip b:hover{background:#ffffff22}
.rl{max-height:260px;overflow:auto;border:1px solid var(--line);border-radius:13px;padding:8px;background:#0a0a11;display:grid;gap:2px;margin-bottom:10px}.rl>input{margin-bottom:6px}
.ck{flex-direction:row;align-items:center;gap:10px;padding:8px 9px;border-radius:9px;margin:0;color:var(--tx);cursor:pointer}.ck:hover{background:var(--s2)}.ck input{accent-color:var(--b);width:17px;height:17px;padding:0}
.sw{flex-direction:row;align-items:center;gap:12px;color:var(--tx);cursor:pointer}
.sw input{appearance:none;-webkit-appearance:none;width:46px;height:26px;padding:0;border:0;border-radius:99px;background:#2b2b44;position:relative;cursor:pointer;transition:.2s;flex:0 0 auto}
.sw input::after{content:'';position:absolute;top:3px;left:3px;width:20px;height:20px;border-radius:50%;background:#fff;transition:.2s;box-shadow:0 2px 6px #0006}.sw input:checked{background:var(--g)}.sw input:checked::after{left:23px}
.lg{justify-content:space-between;padding:16px 0;margin:0;border-top:1px solid var(--line)}.lg:first-of-type{border-top:0;padding-top:0}.lg b{display:block;color:var(--tx);font-size:14.5px}.lg span{color:var(--mut);font-size:13px;font-weight:400}
.pv{max-height:110px;border-radius:12px;margin:2px 0;align-self:flex-start;border:1px solid var(--line)}.up{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.up input{padding:8px}
table{width:100%;border-collapse:collapse}td{padding:14px 8px;border-top:1px solid var(--line);vertical-align:top}code{color:var(--a)}.req{font-size:12.5px;color:var(--mut)}
.note{background:#ff3d8b12;border:1px solid #ff3d8b55;border-radius:13px;padding:11px 15px;margin-bottom:20px}.note a{color:var(--b);text-decoration:underline}
.load{display:grid;place-items:center;min-height:55vh}.load i{width:36px;height:36px;border-radius:50%;border:3px solid var(--line);border-top-color:var(--b);animation:sp .8s linear infinite}@keyframes sp{to{transform:rotate(360deg)}}
#bar{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:40;width:min(680px,calc(100% - 24px));display:none;justify-content:space-between;align-items:center;gap:12px;background:rgba(21,21,34,.96);backdrop-filter:blur(16px);border:1px solid #ff3d8b66;border-radius:16px;padding:12px 16px;box-shadow:0 20px 54px #000c}
#bar.show{display:flex;animation:up .25s}@keyframes up{from{opacity:0;transform:translate(-50%,12px)}}#bar div{display:flex;gap:8px}
#toast{position:fixed;top:78px;right:20px;z-index:50;background:#16a34a;padding:12px 18px;border-radius:12px;opacity:0;transform:translateY(-8px);transition:.3s;pointer-events:none;font-weight:600;box-shadow:0 12px 30px #0008}#toast.show{opacity:1;transform:none}#toast.bad{background:#dc2626}
footer{text-align:center;color:#5f5f7a;font-size:12.5px;padding:26px 20px 34px;border-top:1px solid var(--line)}
@media(max-width:820px){
 .top{padding:0 14px}.un{display:none}.layout{display:block;padding:18px 14px 170px}.grid,.grid3{grid-template-columns:1fr}.ph h2{font-size:21px}.pi{width:44px;height:44px}
 aside{position:fixed;left:0;right:0;bottom:0;top:auto;z-index:30;flex-direction:row;overflow-x:auto;gap:2px;padding:8px 8px calc(8px + env(safe-area-inset-bottom));background:rgba(8,8,13,.96);backdrop-filter:blur(18px);border-top:1px solid var(--line)}
 aside a{flex:0 0 auto;flex-direction:column;gap:3px;font-size:11px;padding:7px 10px;min-width:70px;text-align:center;border-radius:11px}aside a.on{box-shadow:none}aside .back{margin:0;border:0;background:none}.gh,.gl{display:none}
 #bar{bottom:calc(84px + env(safe-area-inset-bottom))}#toast{right:12px;left:12px;text-align:center}.card{padding:18px}.hero{padding-top:46px}footer{padding-bottom:100px}
}
</style></head><body>
<header class="top"><a class="logo" href="/"><i class="orb"></i>ECLIPSE</a><div id="user"></div></header><main id="app"></main><footer>© 2026 Eclipse Studio · Dashboard</footer><div id="bar"></div><div id="toast"></div>
<script>
const $=s=>document.querySelector(s);let ME,G,GID,TAB='tickets';
const E=s=>(s??'').toString().replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function J(u,b){const r=await fetch(u,b?{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':(ME&&ME.csrf)||''},body:JSON.stringify(b)}:{});
 if(r.status==401){location='/login';return}const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||r.status);return j}
function toast(m,bad){const t=$('#toast');t.textContent=m;t.className='show'+(bad?' bad':'');setTimeout(()=>t.className='',2600)}
const get=p=>p.split('.').reduce((o,k)=>o?.[k],G.conf);
let DIRTY=new Set(),OPEN='',DRAFTMSG=false;
const SEC={ticket_category:'tickets',ticket_style:'tickets',ticket_reasons:'tickets',welcome:'welcome',perms:'perms',modules:'protect',invites:'invites',log_channel:'general',staff_roles:'general',log_types:'logs'};
const LS=(k,v)=>{try{if(v===undefined)return JSON.parse(localStorage.getItem(k));v===null?localStorage.removeItem(k):localStorage.setItem(k,JSON.stringify(v))}catch(e){}};
function set(p,v){const k=p.split('.'),l=k.pop();k.reduce((o,x)=>o[x],G.conf)[l]=v;DIRTY.add(SEC[p.split('.')[0]]||'general');LS('ec_d_'+GID,{conf:G.conf,dirty:[...DIRTY]});bar()}
const inp=(p,l,o={})=>`<label>${l}${o.a?`<textarea rows="${o.a}" oninput="set('${p}',this.value)">${E(get(p))}</textarea>`:`<input value="${E(get(p))}" oninput="set('${p}',this.value)">`}</label>`;
const chk=(p,l)=>`<label class="sw"><input type="checkbox" ${get(p)?'checked':''} onchange="set('${p}',this.checked)">${l}</label>`;
const pick=(p,l,list)=>`<label>${l}<select onchange="set('${p}',this.value||null)"><option value="">— Aucun —</option>${list.map(x=>`<option value="${x.id}" ${get(p)==x.id?'selected':''}>${E(x.name)}</option>`).join('')}</select></label>`;
const rid=p=>'rp_'+p.replace(/[^a-z0-9]/gi,'_');
const chipsH=p=>(get(p)||[]).map(id=>{const r=G.roles.find(x=>x.id==id);return `<span class="chip" style="--c:${r?r.color:'#888'}">${E(r?r.name:'rôle supprimé')}<b onclick="rm('${p}','${id}')">×</b></span>`}).join('')||'<span class="req">Aucun rôle choisi</span>';
function chips(p){const a=get(p)||[],o=OPEN==p;return `<div class="rp" id="${rid(p)}"><div class="chips"><span id="${rid(p)}c" class="cc">${chipsH(p)}</span><button class="ghost sm" onclick="tgl('${p}')">${o?'Fermer la liste':'＋ Choisir des rôles'}</button></div>${o?`<div class="rl"><input placeholder="Rechercher un rôle…" oninput="const q=this.value.toLowerCase();this.parentNode.querySelectorAll('label').forEach(l=>l.style.display=l.dataset.n.includes(q)?'':'none')">${G.roles.map(r=>`<label class="ck" data-n="${E(r.name.toLowerCase())}"><input type="checkbox" data-id="${r.id}" ${a.includes(r.id)?'checked':''} onchange="tog('${p}','${r.id}',this.checked)"><span style="color:${r.color}">${E(r.name)}</span></label>`).join('')}</div>`:''}</div>`}
function tgl(p){OPEN=OPEN==p?'':p;const y=scrollY;render();scrollTo(0,y)}
function tog(p,id,on){const a=(get(p)||[]).filter(x=>x!=id);if(on)a.push(id);set(p,a);$('#'+rid(p)+'c').innerHTML=chipsH(p)}
function rm(p,id){set(p,(get(p)||[]).filter(x=>x!=id));$('#'+rid(p)+'c').innerHTML=chipsH(p);document.querySelectorAll('#'+rid(p)+' .rl input[type=checkbox]').forEach(i=>{if(i.dataset.id==id)i.checked=false})}
function tTickets(){const c=G.conf;return `
<div class="card"><h3>Général</h3><div class="grid">${pick('ticket_category','Catégorie des tickets',G.categories)}<div><label>Rôles staff (voient tous les tickets)</label>${chips('staff_roles')}</div></div></div>
<div class="card"><h3>Raisons <small>— affichées dans le menu du panneau</small></h3><p class="req">Le membre choisit sa raison dans le menu, puis clique sur le bouton « Ouvrir un ticket » placé en dessous. Il peut rouvrir un ticket dès que le précédent est pris en charge par le staff.</p>
${c.ticket_reasons.map((r,i)=>`<div class="reason"><div class="grid3">${inp('ticket_reasons.'+i+'.emoji','Émoji')}${inp('ticket_reasons.'+i+'.label','Nom de la raison')}${inp('ticket_reasons.'+i+'.description','Description')}</div>
<label>Rôles qui peuvent voir et gérer les tickets de cette raison</label>${chips('ticket_reasons.'+i+'.roles')}<button class="ghost" onclick="rsDel(${i})">Supprimer</button></div>`).join('')||'<p class="req">Aucune raison : le panneau affichera « Support ».</p>'}
<button class="ghost" onclick="rsAdd()">+ Ajouter une raison</button></div>
<div class="card"><h3>Apparence</h3>${inp('ticket_style.panel_title','Titre du panneau')}${inp('ticket_style.panel_description','Description du panneau',{a:5})}<div class="grid">${inp('ticket_style.panel_color','Couleur (#hex)')}${inp('ticket_style.select_placeholder','Texte du menu')}${inp('ticket_style.button_label','Texte du bouton')}${inp('ticket_style.button_emoji','Émoji du bouton')}${img('ticket_style.panel_image','Grande image du panneau')}${inp('ticket_style.panel_footer','Pied de page')}</div>
${inp('ticket_style.ticket_title','Titre du message dans le ticket')}${inp('ticket_style.ticket_description','Message d\'accueil du ticket',{a:5})}<div class="grid">${inp('ticket_style.ticket_color','Couleur du ticket')}${img('ticket_style.ticket_image','Image dans le ticket')}</div><p class="req">Variables : {user} {server} {number}</p></div>
<div class="card"><h3>Publier le panneau</h3><label>Salon<select id="pch">${G.channels.map(x=>`<option value="${x.id}">${E(x.name)}</option>`).join('')}</select></label><button onclick="publish()">Enregistrer et envoyer le panneau</button></div>
`}
const img=(p,l)=>{const v=get(p)||'',h=v.startsWith('http');return `<label>${l}${h?`<img class="pv" src="${E(v)}">`:''}<span class="up"><input type="file" accept="image/png,image/jpeg,image/gif,image/webp" onchange="up('${p}',this)">${h?`<button class="ghost" onclick="set('${p}','');render()">Retirer</button>`:''}</span></label>`};
async function up(p,el){const f=el.files[0];if(!f)return;if(f.size>2097152){toast('❌ 2 Mo maximum',1);return}
 try{const r=await fetch(`/api/g/${GID}/upload`,{method:'POST',headers:{'X-CSRF-Token':ME.csrf,'Content-Type':'application/octet-stream'},body:f});const j=await r.json();if(!r.ok)throw new Error(j.error);set(p,j.url);render();toast('✅ Image importée')}catch(e){toast('❌ '+e.message,1)}}
const thumb=(p,l,av)=>{const v=get(p)||'';const o=[['avatar','Avatar du membre'],['serveur','Icône du serveur'],['aucune','Aucune']].filter(x=>av||x[0]!='avatar');return `<label>${l}<select onchange="set('${p}',this.value)">${o.map(x=>`<option value="${x[0]}" ${v==x[0]?'selected':''}>${x[1]}</option>`).join('')}${v.startsWith('http')?`<option value="${E(v)}" selected>Image importée</option>`:''}</select></label>${img(p,'…ou importer une image')}`};
function tWelcome(){return `<div class="card"><h3>Message de bienvenue <small>— style Koya</small></h3>${chk('welcome.enabled','Activer')}${pick('welcome.channel','Salon de bienvenue',G.channels)}${inp('welcome.content','Texte au-dessus (ex : {user})')}${inp('welcome.title','Titre')}${inp('welcome.description','Description',{a:5})}<div class="grid">${inp('welcome.color','Couleur (#hex)')}${inp('welcome.footer','Pied de page')}</div>${img('welcome.image','Grande image de l\'embed')}${thumb('welcome.thumbnail','Petite image',true)}<p class="req">Variables : {user} {user.name} {server} {count} {created} {inviter} {inviter.name} {inviter.total}</p></div>
<div class="card"><h3>Carte de bienvenue <small>— image générée avec l'avatar du membre</small></h3>${chk('welcome.card_enabled','Envoyer la carte')}${img('welcome.card_bg','Image de fond (sinon fond Eclipse)')}<div class="grid">${inp('welcome.card_title','Petit titre')}${inp('welcome.card_subtitle','Sous-titre')}</div></div>
<div class="card"><h3>Message privé</h3>${chk('welcome.dm_enabled','Envoyer un MP au nouveau membre')}${inp('welcome.dm_title','Titre')}${inp('welcome.dm_description','Description',{a:3})}</div>
<div class="card"><h3>Départ</h3>${chk('welcome.leave_enabled','Annoncer les départs')}${pick('welcome.leave_channel','Salon',G.channels)}${inp('welcome.leave_title','Titre')}${inp('welcome.leave_description','Description',{a:3})}${inp('welcome.leave_color','Couleur')}</div>`}
function tAuto(){return `<div class="card"><h3>Rôles automatiques</h3><p class="req">Donnés à chaque arrivée. Les rôles au-dessus du bot ou avec des permissions sensibles sont refusés.</p><label>Pour les membres</label>${chips('welcome.autoroles')}<label>Pour les bots</label>${chips('welcome.bot_roles')}</div>`}
const MOD={antispam:'Anti-spam',antilink:'Anti-liens',anticaps:'Anti-majuscules',antimention:'Anti-mentions de masse',antiraid:'Anti-raid'};
function tProtect(){return `<div class="card"><h3>Protections automatiques</h3>${Object.entries(MOD).map(([k,n])=>`<label>${n}<select onchange="set('modules.${k}',this.value)">${[['off','⚫ Désactivé'],['faible','🟢 Faible'],['moyen','🟡 Moyen'],['fort','🔴 Fort']].map(o=>`<option value="${o[0]}" ${get('modules.'+k)==o[0]?'selected':''}>${o[1]}</option>`).join('')}</select></label>`).join('')}</div>`}
function tInvites(){return `<div class="card"><h3>Anti-fake</h3>${chk('invites.config.enabled','Suivi des invitations')}${chk('invites.config.similar_check','Détecter les pseudos similaires à l\'inviteur')}<div class="grid">${inp('invites.config.min_age_days','Âge minimum du compte (jours)')}${inp('invites.config.similarity','Seuil de ressemblance (50-100 %)')}</div></div>
<div class="card"><h3>Classement</h3>${inp('invites.style.title','Titre')}${inp('invites.style.description','Description',{a:3})}${inp('invites.style.line','Format d\'une ligne',{a:3})}<div class="grid">${inp('invites.style.color','Couleur')}${inp('invites.style.footer','Pied de page')}</div>${img('invites.style.image','Grande image')}${thumb('invites.style.thumbnail','Petite image',false)}<p class="req">Variables : {rank} {user} {total} {regular} {left} {fake} {bonus} {server} {page} {pages}</p></div>`}
function tGeneral(){return `<div class="card"><h3>Général</h3><label>Rôles staff <small>— accès à tous les tickets, ignorés par les protections</small></label>${chips('staff_roles')}</div>`}
function tPerms(){return `<div class="card"><h3>Permissions des commandes</h3><p class="req">Sans rôle, la commande garde sa permission Discord par défaut. Avec des rôles, <b>seuls ces rôles</b> (et les administrateurs) peuvent l'utiliser.</p>
<input placeholder="Rechercher une commande…" style="width:100%;margin-bottom:12px" onkeyup="const q=this.value.toLowerCase();document.querySelectorAll('tr[data-n]').forEach(r=>r.style.display=r.dataset.n.includes(q)?'':'none')">
<table>${G.commands.map(c=>`<tr data-n="${E(c.name)}"><td style="width:42%"><code>/${E(c.name)}</code><br><span class="req">${E(c.desc)}${c.req?' · défaut : '+E(c.req):''}</span></td><td>${(G.conf.perms[c.name]||(G.conf.perms[c.name]=[]),chips('perms.'+c.name))}</td></tr>`).join('')}</table></div>`}
const BODY=s=>{const c=G.conf;return{tickets:{ticket_category:c.ticket_category,staff_roles:c.staff_roles,style:c.ticket_style,reasons:c.ticket_reasons},welcome:c.welcome,perms:c.perms,protect:c.modules,invites:c.invites,general:{log_channel:c.log_channel,staff_roles:c.staff_roles},logs:c.log_types}[s]};
async function saveAll(){const tk=DIRTY.has('tickets');for(const s of [...DIRTY]){try{await J(`/api/g/${GID}/${s}`,BODY(s));DIRTY.delete(s)}catch(e){toast('❌ '+e.message,1);bar();return false}}
 if(tk){try{G.conf.ticket_reasons=(await J('/api/g/'+GID)).conf.ticket_reasons}catch(e){}}
 LS('ec_d_'+GID,null);DRAFTMSG=false;render();toast('✅ Enregistré');return true}
function bar(){const b=$('#bar');b.className=DIRTY.size?'show':'';b.innerHTML=DIRTY.size?`<span>⚠️ Modifications non enregistrées</span><div><button class="ghost" onclick="cancel()">Annuler</button><button onclick="saveAll()">Enregistrer</button></div>`:''}
const dm=(a,b)=>{for(const k in b){if(b[k]&&typeof b[k]=='object'&&!Array.isArray(b[k])&&a[k]&&typeof a[k]=='object')dm(a[k],b[k]);else a[k]=b[k]}return a};
function rsAdd(){G.conf.ticket_reasons.push({id:Math.random().toString(16).slice(2,10),label:'Nouvelle raison',emoji:'❓',description:'',roles:[]});set('ticket_reasons',G.conf.ticket_reasons);render()}
function rsDel(i){G.conf.ticket_reasons.splice(i,1);set('ticket_reasons',G.conf.ticket_reasons);render()}
async function publish(){if(!await saveAll())return;try{await J(`/api/g/${GID}/panel`,{channel:$('#pch').value});toast('✅ Panneau envoyé')}catch(e){toast('❌ '+e.message,1)}}
const ICON={tickets:'M3 9a2 2 0 0 0 0 6v3a1 1 0 0 0 1 1h16a1 1 0 0 0 1-1v-3a2 2 0 0 1 0-6V6a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1z M13 5v14',welcome:'M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2 M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8 M19 8v6 M22 11h-6',autoroles:'M20.6 13.4l-7.2 7.2a2 2 0 0 1-2.8 0L2 12V2h10l8.6 8.6a2 2 0 0 1 0 2.8z M7 7h.01',invites:'M4 4h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z M22 6l-10 7L2 6',perms:'M5 11h14a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1v-8a1 1 0 0 1 1-1z M8 11V7a4 4 0 0 1 8 0v4',protect:'M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z',logs:'M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z M14 2v6h6 M8 13h8 M8 17h6',general:'M4 21v-7 M4 10V3 M12 21v-9 M12 8V3 M20 21v-5 M20 12V3 M1 14h6 M9 8h6 M17 16h6',back:'M19 12H5 M12 19l-7-7 7-7',globe:'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20z M2 12h20 M12 2a15 15 0 0 1 0 20 15 15 0 0 1 0-20z',bolt:'M13 2L3 14h9l-1 8 10-12h-9z'};
const ic=k=>`<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${ICON[k]}"/></svg>`;
const LG=[['mod','🔨','Modération','Bans, expulsions, sourdines et avertissements.'],['protect','🛡️','Protections automatiques','Anti-spam, anti-liens, anti-raid et autres filtres.'],['tickets','🎫','Tickets','Ouverture et fermeture, avec la transcription.'],['joins','📥','Arrivées de membres','Qui a invité le membre, âge du compte, invitations suspectes.'],['leaves','📤','Départs de membres','Un log à chaque départ du serveur.'],['dashboard','🌐','Actions du dashboard','Qui a modifié quoi depuis le site.'],['updates','📢','Annonces de mises à jour','Messages d\'Eclipse dans le salon privé 🌑・eclipse_studiologs.']];
function tLogs(){return `<div class="card"><h3>Salon de logs</h3>${pick('log_channel','Salon où envoyer les logs',G.channels)}<p class="req">Sans salon, aucun log n'est envoyé (les annonces de mises à jour ont leur propre salon).</p></div><div class="card"><h3>Types de logs à recevoir</h3><p class="req" style="margin-top:-6px">Décoche ce que tu ne veux pas voir pour alléger ton salon.</p>${LG.map(([k,i,t,x])=>`<label class="sw lg"><div><b>${i} ${t}</b><span>${x}</span></div><input type="checkbox" ${get('log_types.'+k)?'checked':''} onchange="set('log_types.${k}',this.checked)"></label>`).join('')}</div>`}
const NAV={tickets:['tickets','Tickets','Raisons, rôles dédiés et apparence du support.',tTickets],welcome:['welcome','Bienvenue','Messages d\'arrivée et de départ, carte et MP.',tWelcome],autoroles:['autoroles','Rôles auto','Rôles donnés automatiquement aux nouveaux arrivants.',tAuto],invites:['invites','Invitations','Anti-fake et classement des invitations.',tInvites],perms:['perms','Permissions','Choisis qui peut utiliser chaque commande.',tPerms],protect:['protect','Protections','Anti-spam, anti-raid et filtres automatiques.',tProtect],logs:['logs','Logs','Choisis les logs à recevoir pour alléger ton salon.',tLogs],general:['general','Général','Rôles du staff.',tGeneral]};
const GROUPS=[['Communauté',['tickets','welcome','autoroles','invites']],['Sécurité',['perms','protect']],['Serveur',['logs','general']]];
function render(){LS('ec_last',{gid:GID,tab:TAB});
 const nv=k=>`<a class="${k==TAB?'on':''}" onclick="TAB='${k}';OPEN='';render();scrollTo(0,0)">${ic(NAV[k][0])}<span>${NAV[k][1]}</span></a>`;
 $('#app').innerHTML=`<div class="layout"><aside><div class="gh">${G.icon?`<img src="${G.icon}">`:`<i>${E(G.name[0])}</i>`}<span>${E(G.name)}</span></div>${GROUPS.map(([g,ks])=>`<div class="gl">${g}</div>${ks.map(nv).join('')}`).join('')}<a class="back" onclick="leave()">${ic('back')}<span>Serveurs</span></a></aside><section>${DRAFTMSG?'<div class="note">📝 Brouillon non enregistré restauré. <a onclick="cancel()">Abandonner</a></div>':''}<div class="ph"><div class="pi">${ic(NAV[TAB][0])}</div><div><h2>${NAV[TAB][1]}</h2><p>${NAV[TAB][2]}</p></div></div>${NAV[TAB][3]()}</section></div>`;bar()}
async function openGuild(id,tab){GID=id;$('#app').innerHTML='<div class="load"><i></i></div>';G=await J('/api/g/'+id);TAB=tab||'tickets';DIRTY=new Set();DRAFTMSG=false;OPEN='';const dr=LS('ec_d_'+id);if(dr&&dr.dirty&&dr.dirty.length){dm(G.conf,dr.conf);DIRTY=new Set(dr.dirty);DRAFTMSG=true}render()}
async function cancel(){LS('ec_d_'+GID,null);await openGuild(GID,TAB)}
function leave(){LS('ec_last',null);DIRTY=new Set();bar();servers()}
function servers(){$('#app').innerHTML=`<div class="wrap"><h2>Tes serveurs</h2><p class="sub">Choisis le serveur à configurer.</p><div class="cards">${ME.guilds.map(g=>`<a class="gc" onclick="openGuild('${g.id}')">${g.icon?`<img src="${g.icon}">`:`<i>${E(g.name[0])}</i>`}<b>${E(g.name)}</b><span>Configurer →</span></a>`).join('')}<a class="gc" href="${ME.invite}" target="_blank"><i>＋</i><b>Ajouter le bot</b><span>Inviter sur un serveur</span></a></div></div>`}
(async()=>{ME=await J('/api/me');
 if(!ME.user){$('#app').innerHTML=`<div class="hero"><div class="eclipse"></div><h1>ECLIPSE</h1><p>Le bot tout-en-un pour protéger, animer et organiser ton serveur Discord, configuré en quelques clics.</p><div class="cta">${ME.configured?'<a class="btn" href="/login">'+ic('bolt')+' Se connecter avec Discord</a>':''}<a class="btn ghost" href="${ME.invite}" target="_blank">Ajouter le bot</a></div></div><div class="steps"><div><b>1 · Connecte-toi</b>Avec ton compte Discord, en un clic.</div><div><b>2 · Choisis ton serveur</b>Uniquement ceux que tu gères.</div><div><b>3 · Configure</b>Tout se règle ici, rien à taper.</div></div><div class="feats">${[['tickets','Tickets par raisons','Un bouton, un choix de raison, des rôles dédiés et une transcription automatique.'],['welcome','Bienvenue façon Koya','Messages, carte avec avatar, MP, départs et rôles automatiques.'],['invites','Invitations anti-fake','Classement, statistiques et détection des comptes suspects.'],['perms','Permissions précises','Choisis les rôles autorisés pour chaque commande du bot.'],['protect','Protections','Anti-spam, anti-raid, anti-liens et anti-mentions réglables.'],['logs','Logs sur mesure','Coche uniquement les logs que tu veux recevoir.']].map(f=>`<div><span class="ft">${ic(f[0])}</span><b>${f[1]}</b><span>${f[2]}</span></div>`).join('')}</div>`;return}
 $('#user').innerHTML=`${ME.user.avatar?`<img src="https://cdn.discordapp.com/avatars/${ME.user.id}/${ME.user.avatar}.png?size=64">`:''}<span class="un">${E(ME.user.name)}</span><a href="/logout">Déconnexion</a>`;servers();
 const l=LS('ec_last');if(l&&NAV[l.tab]&&ME.guilds.some(g=>g.id==l.gid))openGuild(l.gid,l.tab).catch(()=>servers())})();
</script></body></html>'''
