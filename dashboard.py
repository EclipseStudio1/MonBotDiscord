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
              "ticket_image": 400, "select_placeholder": 100}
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
                  "log_channel": st(c["log_channel"]),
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
                rid = re.sub(r"[^a-z0-9]", "", s(r.get("id"), 12).lower()) or uuid.uuid4().hex[:8]
                if rid in used or not s(r.get("label"), 100).strip():
                    continue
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
        elif section == "general":
            c["log_channel"] = one(d.get("log_channel"), chans)
            c["staff_roles"], c["staff_role"] = ids(d.get("staff_roles"), roles), None
        else:
            fail("Section inconnue", 404)
        save()
        audit(g, {"tickets": "tickets", "welcome": "bienvenue / rôles auto", "perms": "permissions des commandes", "protect": "protections", "invites": "invitations", "general": "général"}.get(section, section))
        return jsonify(ok=True)


PAGE = r'''<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#06050b">
<title>Eclipse — Dashboard</title><style>
:root{--bg:#0a0a10;--s1:#11111b;--s2:#181826;--line:#242438;--tx:#e9e9f2;--mut:#9b9bb2;--a:#ff8a3d;--b:#ff4d8d;--c:#8b5cf6;--g:linear-gradient(120deg,var(--a),var(--b))}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}html{scroll-behavior:smooth}
body{margin:0;background:radial-gradient(1000px 520px at 50% -180px,#2a1438,transparent 70%),var(--bg);color:var(--tx);font:14.5px/1.6 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;min-height:100vh;display:flex;flex-direction:column}
a{color:inherit;text-decoration:none;cursor:pointer}main{flex:1}
.top{position:sticky;top:0;z-index:20;display:flex;justify-content:space-between;align-items:center;padding:0 28px;height:62px;border-bottom:1px solid var(--line);background:rgba(10,10,16,.8);backdrop-filter:blur(16px)}
.logo{font-weight:800;letter-spacing:.2em;font-size:15px;display:flex;align-items:center;gap:11px}.orb{width:22px;height:22px;border-radius:50%;background:#000;box-shadow:0 0 0 2px #ff8a3d99,0 0 14px 2px #ff4d8d88}
#user{display:flex;gap:12px;align-items:center;color:var(--mut);font-size:13.5px}#user img{width:30px;height:30px;border-radius:50%;border:1px solid var(--line)}#user a{padding:6px 12px;border:1px solid var(--line);border-radius:9px}#user a:hover{color:var(--tx);border-color:var(--b)}
.hero{text-align:center;padding:76px 20px 20px}.eclipse{width:min(46vw,240px);aspect-ratio:1;margin:0 auto 34px;border-radius:50%;background:#000;box-shadow:0 0 0 3px #ffb36a44,0 0 44px 8px #ff7a1866,0 0 120px 34px #ff3d8144,0 0 240px 70px #8b5cf62e;animation:pulse 7s ease-in-out infinite}
@keyframes pulse{50%{box-shadow:0 0 0 3px #ffb36a66,0 0 60px 12px #ff7a1888,0 0 150px 44px #ff3d8155,0 0 280px 80px #8b5cf63a}}
h1{font-size:clamp(36px,7vw,66px);margin:0 0 14px;letter-spacing:.07em;font-weight:800;background:var(--g);-webkit-background-clip:text;background-clip:text;color:transparent}h2{margin:0;font-size:22px}
.hero p{color:var(--mut);max-width:560px;margin:0 auto 30px;font-size:16px}.cta{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.feats{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:16px;max-width:1000px;margin:56px auto 0;text-align:left;padding:0 20px 40px}
.feats div{background:var(--s1);border:1px solid var(--line);border-radius:16px;padding:20px;transition:.2s}.feats div:hover{border-color:#ff4d8d66;transform:translateY(-3px)}.feats b{display:block;margin:6px 0 4px;font-size:15px}.feats span{color:var(--mut);font-size:13.5px}.feats i{font-style:normal;font-size:24px}
button,.btn{border:0;border-radius:10px;padding:10px 20px;font:600 14px Inter,system-ui,sans-serif;color:#fff;background:var(--g);cursor:pointer;display:inline-block;transition:.15s;box-shadow:0 6px 20px #ff4d8d30}
button:hover,.btn:hover{filter:brightness(1.08);transform:translateY(-1px)}button:active{transform:none}.ghost{background:var(--s2);border:1px solid var(--line);color:var(--tx);box-shadow:none}.ghost:hover{border-color:var(--b)}.sm{padding:5px 12px;font-size:13px}
.wrap{max-width:1000px;margin:0 auto;padding:36px 20px}.wrap h2{margin-bottom:4px}.sub{color:var(--mut);margin:0 0 24px}.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:16px}
.gc{background:var(--s1);border:1px solid var(--line);border-radius:18px;padding:24px 16px;display:flex;flex-direction:column;gap:8px;align-items:center;text-align:center;transition:.2s}
.gc:hover{border-color:#ff4d8d77;transform:translateY(-4px);box-shadow:0 16px 44px #ff4d8d1c}.gc img,.gc i{width:68px;height:68px;border-radius:50%;background:var(--s2);display:grid;place-items:center;font:700 26px sans-serif;font-style:normal}.gc span{color:var(--mut);font-size:13px}
.layout{display:grid;grid-template-columns:240px 1fr;gap:34px;max-width:1180px;margin:0 auto;padding:30px 24px 120px;width:100%}
aside{display:flex;flex-direction:column;gap:2px;position:sticky;top:90px;align-self:start}
aside a{display:flex;align-items:center;gap:11px;padding:9px 12px;border-radius:10px;color:var(--mut);transition:.15s;font-weight:500}aside a i{font-style:normal;width:22px;text-align:center}
aside a:hover{background:var(--s1);color:var(--tx)}aside a.on{background:var(--s2);color:#fff;box-shadow:inset 3px 0 var(--b)}aside .back{margin-top:14px;border:1px solid var(--line)}
.gl{font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:#6c6c88;margin:16px 12px 6px;font-weight:700}
.gh{display:flex;gap:11px;align-items:center;padding:4px 12px 12px;font-weight:700;border-bottom:1px solid var(--line);margin-bottom:4px}.gh img,.gh i{width:38px;height:38px;border-radius:50%;background:var(--s2);display:grid;place-items:center;font-style:normal}
section{min-width:0}.ph{margin-bottom:22px}.ph h2{font-size:26px;font-weight:750}.ph p{margin:4px 0 0;color:var(--mut)}
.card{background:var(--s1);border:1px solid var(--line);border-radius:16px;padding:24px;margin-bottom:18px}.card h3{margin:0 0 16px;font-size:16px;font-weight:650;padding-bottom:12px;border-bottom:1px solid var(--line)}small{color:var(--mut);font-weight:400}
label{display:flex;flex-direction:column;gap:6px;font-size:13px;color:var(--mut);margin-bottom:14px;font-weight:500}
input,textarea,select{background:#0b0b13;border:1px solid var(--line);color:var(--tx);border-radius:10px;padding:10px 12px;font:inherit;max-width:100%;transition:.15s}
input:focus,textarea:focus,select:focus{outline:0;border-color:var(--b);box-shadow:0 0 0 3px #ff4d8d1f}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 18px}.grid3{display:grid;grid-template-columns:80px 1fr 2fr;gap:0 12px}
.reason{border:1px solid var(--line);border-left:3px solid var(--b);border-radius:12px;padding:16px;margin-bottom:12px;background:#0d0d16}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:2px 0 10px;align-items:center}.cc{display:contents}
.chip{border:1px solid var(--c);color:var(--c);background:#8b5cf610;border-radius:99px;padding:2px 6px 2px 12px;font-size:13px}.chip b{cursor:pointer;margin-left:6px;padding:0 5px;border-radius:50%}.chip b:hover{background:#ffffff22}
.rl{max-height:250px;overflow:auto;border:1px solid var(--line);border-radius:12px;padding:8px;background:#0b0b13;display:grid;gap:2px;margin-bottom:10px}.rl>input{margin-bottom:6px}
.ck{flex-direction:row;align-items:center;gap:10px;padding:7px 8px;border-radius:8px;margin:0;color:var(--tx);cursor:pointer}.ck:hover{background:var(--s2)}.ck input{accent-color:var(--b);width:17px;height:17px;padding:0}
.sw{flex-direction:row;align-items:center;gap:12px;color:var(--tx);cursor:pointer}
.sw input{appearance:none;-webkit-appearance:none;width:44px;height:25px;padding:0;border:0;border-radius:99px;background:#2a2a42;position:relative;cursor:pointer;transition:.2s;flex:0 0 auto}
.sw input::after{content:'';position:absolute;top:3px;left:3px;width:19px;height:19px;border-radius:50%;background:#fff;transition:.2s}.sw input:checked{background:var(--g)}.sw input:checked::after{left:22px}
.pv{max-height:100px;border-radius:10px;margin:2px 0;align-self:flex-start;border:1px solid var(--line)}.up{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.up input{padding:7px}
table{width:100%;border-collapse:collapse}td{padding:13px 8px;border-top:1px solid var(--line);vertical-align:top}code{color:var(--a)}.req{font-size:12.5px;color:var(--mut)}
.note{background:#ff4d8d12;border:1px solid #ff4d8d55;border-radius:12px;padding:10px 14px;margin-bottom:18px}.note a{color:var(--b);text-decoration:underline}
#bar{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);z-index:40;width:min(660px,calc(100% - 24px));display:none;justify-content:space-between;align-items:center;gap:12px;background:rgba(22,22,36,.96);backdrop-filter:blur(14px);border:1px solid #ff4d8d66;border-radius:14px;padding:12px 16px;box-shadow:0 18px 50px #000b}
#bar.show{display:flex}#bar div{display:flex;gap:8px}
#toast{position:fixed;top:76px;right:20px;z-index:50;background:#16a34a;padding:12px 18px;border-radius:12px;opacity:0;transform:translateY(-8px);transition:.3s;pointer-events:none;font-weight:600}#toast.show{opacity:1;transform:none}#toast.bad{background:#dc2626}
footer{text-align:center;color:#62627c;font-size:12.5px;padding:26px 20px 34px;border-top:1px solid var(--line)}
@media(max-width:820px){
 .top{padding:0 14px}.un{display:none}.layout{display:block;padding:18px 14px 160px}.grid,.grid3{grid-template-columns:1fr}.ph h2{font-size:22px}
 aside{position:fixed;left:0;right:0;bottom:0;top:auto;z-index:30;flex-direction:row;overflow-x:auto;gap:2px;padding:8px 8px calc(8px + env(safe-area-inset-bottom));background:rgba(10,10,16,.95);backdrop-filter:blur(16px);border-top:1px solid var(--line)}
 aside a{flex:0 0 auto;flex-direction:column;gap:1px;font-size:11px;padding:6px 10px;min-width:68px;text-align:center;border-radius:10px}aside a.on{box-shadow:none}aside .back{margin:0;border:0}.gh,.gl{display:none}
 #bar{bottom:calc(80px + env(safe-area-inset-bottom))}#toast{right:12px;left:12px;text-align:center}.card{padding:18px}.hero{padding-top:44px}footer{padding-bottom:100px}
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
const SEC={ticket_category:'tickets',ticket_style:'tickets',ticket_reasons:'tickets',welcome:'welcome',perms:'perms',modules:'protect',invites:'invites',log_channel:'general',staff_roles:'general'};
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
<div class="card"><h3>Raisons <small>— affichées dans le menu déroulant du panneau</small></h3>
${c.ticket_reasons.map((r,i)=>`<div class="reason"><div class="grid3">${inp('ticket_reasons.'+i+'.emoji','Émoji')}${inp('ticket_reasons.'+i+'.label','Nom de la raison')}${inp('ticket_reasons.'+i+'.description','Description')}</div>
<label>Rôles qui peuvent voir et gérer les tickets de cette raison</label>${chips('ticket_reasons.'+i+'.roles')}<button class="ghost" onclick="rsDel(${i})">Supprimer</button></div>`).join('')||'<p class="req">Aucune raison : le panneau affichera « Support ».</p>'}
<button class="ghost" onclick="rsAdd()">+ Ajouter une raison</button></div>
<div class="card"><h3>Apparence</h3>${inp('ticket_style.panel_title','Titre du panneau')}${inp('ticket_style.panel_description','Description du panneau',{a:5})}<div class="grid">${inp('ticket_style.panel_color','Couleur (#hex)')}${inp('ticket_style.select_placeholder','Texte du menu')}${img('ticket_style.panel_image','Grande image du panneau')}${inp('ticket_style.panel_footer','Pied de page')}</div>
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
function tGeneral(){return `<div class="card"><h3>Général</h3><div class="grid">${pick('log_channel','Salon de logs',G.channels)}<div><label>Rôles staff</label>${chips('staff_roles')}</div></div></div>`}
function tPerms(){return `<div class="card"><h3>Permissions des commandes</h3><p class="req">Sans rôle, la commande garde sa permission Discord par défaut. Avec des rôles, <b>seuls ces rôles</b> (et les administrateurs) peuvent l'utiliser.</p>
<input placeholder="Rechercher une commande…" style="width:100%;margin-bottom:12px" onkeyup="const q=this.value.toLowerCase();document.querySelectorAll('tr[data-n]').forEach(r=>r.style.display=r.dataset.n.includes(q)?'':'none')">
<table>${G.commands.map(c=>`<tr data-n="${E(c.name)}"><td style="width:42%"><code>/${E(c.name)}</code><br><span class="req">${E(c.desc)}${c.req?' · défaut : '+E(c.req):''}</span></td><td>${(G.conf.perms[c.name]||(G.conf.perms[c.name]=[]),chips('perms.'+c.name))}</td></tr>`).join('')}</table></div>`}
const BODY=s=>{const c=G.conf;return{tickets:{ticket_category:c.ticket_category,staff_roles:c.staff_roles,style:c.ticket_style,reasons:c.ticket_reasons},welcome:c.welcome,perms:c.perms,protect:c.modules,invites:c.invites,general:{log_channel:c.log_channel,staff_roles:c.staff_roles}}[s]};
async function saveAll(){for(const s of [...DIRTY]){try{await J(`/api/g/${GID}/${s}`,BODY(s));DIRTY.delete(s)}catch(e){toast('❌ '+e.message,1);bar();return false}}
 LS('ec_d_'+GID,null);DRAFTMSG=false;bar();toast('✅ Enregistré');return true}
function bar(){const b=$('#bar');b.className=DIRTY.size?'show':'';b.innerHTML=DIRTY.size?`<span>⚠️ Modifications non enregistrées</span><div><button class="ghost" onclick="cancel()">Annuler</button><button onclick="saveAll()">Enregistrer</button></div>`:''}
function rsAdd(){G.conf.ticket_reasons.push({id:'',label:'Nouvelle raison',emoji:'❓',description:'',roles:[]});set('ticket_reasons',G.conf.ticket_reasons);render()}
function rsDel(i){G.conf.ticket_reasons.splice(i,1);set('ticket_reasons',G.conf.ticket_reasons);render()}
async function publish(){if(!await saveAll())return;try{await J(`/api/g/${GID}/panel`,{channel:$('#pch').value});toast('✅ Panneau envoyé')}catch(e){toast('❌ '+e.message,1)}}
const NAV={tickets:['🎫','Tickets','Raisons, rôles dédiés et apparence du support.',tTickets],welcome:['👋','Bienvenue','Messages d\'arrivée et de départ, carte et MP.',tWelcome],autoroles:['🏷️','Rôles auto','Rôles donnés automatiquement aux nouveaux arrivants.',tAuto],invites:['📨','Invitations','Anti-fake et classement des invitations.',tInvites],perms:['🔐','Permissions','Choisis qui peut utiliser chaque commande.',tPerms],protect:['🛡️','Protections','Anti-spam, anti-raid et filtres automatiques.',tProtect],general:['⚙️','Général','Salon de logs et rôles du staff.',tGeneral]};
const GROUPS=[['Communauté',['tickets','welcome','autoroles','invites']],['Sécurité',['perms','protect']],['Serveur',['general']]];
function render(){LS('ec_last',{gid:GID,tab:TAB});
 const nv=k=>`<a class="${k==TAB?'on':''}" onclick="TAB='${k}';OPEN='';render();scrollTo(0,0)"><i>${NAV[k][0]}</i><span>${NAV[k][1]}</span></a>`;
 $('#app').innerHTML=`<div class="layout"><aside><div class="gh">${G.icon?`<img src="${G.icon}">`:`<i>${E(G.name[0])}</i>`}<span>${E(G.name)}</span></div>${GROUPS.map(([g,ks])=>`<div class="gl">${g}</div>${ks.map(nv).join('')}`).join('')}<a class="back" onclick="leave()"><i>←</i><span>Serveurs</span></a></aside><section>${DRAFTMSG?'<div class="note">📝 Brouillon non enregistré restauré. <a onclick="cancel()">Abandonner</a></div>':''}<div class="ph"><h2>${NAV[TAB][0]} ${NAV[TAB][1]}</h2><p>${NAV[TAB][2]}</p></div>${NAV[TAB][3]()}</section></div>`;bar()}
async function openGuild(id,tab){GID=id;G=await J('/api/g/'+id);TAB=tab||'tickets';DIRTY=new Set();DRAFTMSG=false;OPEN='';const dr=LS('ec_d_'+id);if(dr&&dr.dirty&&dr.dirty.length){G.conf=dr.conf;DIRTY=new Set(dr.dirty);DRAFTMSG=true}render()}
async function cancel(){LS('ec_d_'+GID,null);await openGuild(GID,TAB)}
function leave(){LS('ec_last',null);DIRTY=new Set();bar();servers()}
function servers(){$('#app').innerHTML=`<div class="wrap"><h2>Tes serveurs</h2><p class="sub">Choisis le serveur à configurer.</p><div class="cards">${ME.guilds.map(g=>`<a class="gc" onclick="openGuild('${g.id}')">${g.icon?`<img src="${g.icon}">`:`<i>${E(g.name[0])}</i>`}<b>${E(g.name)}</b><span>Configurer →</span></a>`).join('')}<a class="gc" href="${ME.invite}" target="_blank"><i>＋</i><b>Ajouter le bot</b><span>Inviter sur un serveur</span></a></div></div>`}
(async()=>{ME=await J('/api/me');
 if(!ME.user){$('#app').innerHTML=`<div class="hero"><div class="eclipse"></div><h1>ECLIPSE</h1><p>Le bot tout-en-un pour protéger, animer et organiser ton serveur Discord — configuré en quelques clics.</p><div class="cta">${ME.configured?'<a class="btn" href="/login">Se connecter avec Discord</a>':''}<a class="btn ghost" href="${ME.invite}" target="_blank">Ajouter le bot</a></div></div><div class="feats"><div><i>🎫</i><b>Tickets par raisons</b><span>Un menu de raisons, chacune avec ses propres rôles et une transcription automatique.</span></div><div><i>👋</i><b>Bienvenue façon Koya</b><span>Messages, carte avec avatar, MP, départs et rôles automatiques.</span></div><div><i>📨</i><b>Invitations anti-fake</b><span>Classement, statistiques et détection des comptes suspects.</span></div><div><i>🔐</i><b>Permissions précises</b><span>Choisis les rôles autorisés pour chaque commande du bot.</span></div><div><i>🛡️</i><b>Protections</b><span>Anti-spam, anti-raid, anti-liens et anti-mentions réglables.</span></div><div><i>🌐</i><b>100 % depuis le web</b><span>Un dashboard sécurisé, utilisable aussi sur téléphone.</span></div></div>`;return}
 $('#user').innerHTML=`${ME.user.avatar?`<img src="https://cdn.discordapp.com/avatars/${ME.user.id}/${ME.user.avatar}.png?size=64">`:''}<span class="un">${E(ME.user.name)}</span><a href="/logout">Déconnexion</a>`;servers();
 const l=LS('ec_last');if(l&&NAV[l.tab]&&ME.guilds.some(g=>g.id==l.gid))openGuild(l.gid,l.tab).catch(()=>servers())})();
</script></body></html>'''
