"""Web UI: login, dashboard and settings."""
import copy
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path

from flask import (Flask, abort, flash, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from . import __version__, core
from .config import ALL_COLUMNS, COLUMN_KEYS, STATUS_CODES, split_list, validate, normalize

MAX_FAILS = 5
LOCK_SECONDS = 60


def _secret_key(home):
    path = Path(home) / "secret.key"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    return path.read_text().strip()


# --------------------------------------------------------------------------- template helpers
def fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%d %b %H:%M") if ts else "never"


def ago(ts):
    if not ts:
        return "never"
    d = int(time.time() - ts)
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{d // 60} min ago"
    if d < 86400:
        return f"{d // 3600} h ago"
    return f"{d // 86400} d ago"


def until(ts):
    d = int(ts - time.time())
    if d <= 0:
        return "any moment now"
    if d < 90:
        return "in under 2 min"
    if d < 3600:
        return f"in {d // 60} min"
    return f"in {d // 3600} h {(d % 3600) // 60} min"


# --------------------------------------------------------------------------- form handling
def _int(v, default, lo, hi):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def form_to_config(form, old):
    """Apply submitted settings to a copy of the old config. Returns (cfg, errors)."""
    cfg, errs = copy.deepcopy(old), []
    g = lambda k, d="": form.get(k, d).strip()  # noqa: E731
    on = lambda k: form.get(k) == "on"  # noqa: E731

    ex = cfg["extranet"]
    ex["email"] = g("ex_email")
    if form.get("ex_password"):
        ex["password"] = form["ex_password"]
    ex["language"] = g("ex_language") if g("ex_language") in ("en", "fr") else "en"
    ex["lead_type"] = g("ex_lead_type") if g("ex_lead_type") in ("new", "used") else "new"
    ex["base_url"] = g("ex_base_url") or ex["base_url"]
    ex["page_size"] = _int(g("ex_page_size"), ex["page_size"], 5, 200)
    ex["max_pages"] = _int(g("ex_max_pages"), ex["max_pages"], 1, 10)
    ex["statuses"] = [s for s in form.getlist("ex_statuses") if s in dict(STATUS_CODES)] or ex["statuses"]

    cfg["schedule"]["enabled"] = on("sch_enabled")
    cfg["schedule"]["interval_minutes"] = _int(g("sch_interval"), 60, 1, 1440)

    n = cfg["notify"]
    n["dealer_name"] = g("n_dealer") or n["dealer_name"]
    n["subject"] = g("n_subject") or n["subject"]
    for key, field in (("on_new_lead", "n_new"), ("on_status_change", "n_status_change"),
                       ("notify_on_first_run", "n_first_run"), ("include_stats", "n_stats"),
                       ("include_link", "n_link")):
        n[key] = on(field)
    n["only_statuses"] = [s.strip() for s in g("n_only").split(",") if s.strip()]
    n["ignore_statuses"] = [s.strip() for s in g("n_ignore").split(",") if s.strip()]
    n["fields"] = [c for c in COLUMN_KEYS if c in form.getlist("n_fields")]
    for c, default in ALL_COLUMNS:
        n["field_labels"][c] = g(f"label_{c}") or default
    n["format"] = g("n_format") if g("n_format") in ("html", "text") else "html"

    e = cfg["email"]
    e["enabled"] = on("em_enabled")
    e["smtp_host"] = g("em_host")
    e["smtp_port"] = _int(g("em_port"), 587, 1, 65535)
    e["security"] = g("em_security") if g("em_security") in ("starttls", "ssl", "none") else "starttls"
    e["smtp_user"] = g("em_user")
    if form.get("em_password"):
        e["smtp_password"] = form["em_password"]
    e["from"] = g("em_from")
    e["to"] = split_list(form.get("em_to", ""))

    t = cfg["telegram"]
    t["enabled"] = on("tg_enabled")
    if g("tg_token"):
        t["bot_token"] = g("tg_token")
    t["chat_ids"] = split_list(form.get("tg_chats", ""))
    t["disable_link_preview"] = on("tg_preview")

    w = cfg["web"]
    w["username"] = g("web_user") or w["username"]
    w["host"] = g("web_host") or w["host"]
    w["port"] = _int(g("web_port"), w["port"], 1, 65535)
    if form.get("web_pass") or form.get("web_pass2"):
        if form.get("web_pass") != form.get("web_pass2"):
            errs.append("The two new web UI passwords don't match.")
        elif len(form["web_pass"]) < 8:
            errs.append("The new web UI password needs at least 8 characters.")
        else:
            w["password_hash"] = generate_password_hash(form["web_pass"])
    return normalize(cfg), errs


# --------------------------------------------------------------------------- app
def create_app(svc):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=_secret_key(svc.home),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
        MAX_CONTENT_LENGTH=256 * 1024,
    )
    app.jinja_env.filters.update(ts=fmt_ts, ago=ago, until=until)
    fails = {}  # ip -> (count, locked_until)

    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    @app.context_processor
    def inject():
        return {"csrf": csrf, "version": __version__}

    @app.before_request
    def guard():
        if request.endpoint == "static":
            return None
        if request.method == "POST":
            sent, real = request.form.get("csrf", ""), session.get("csrf", "")
            if not real or not hmac.compare_digest(sent, real):
                abort(400, "Your session expired. Reload the page and try again.")
        if request.endpoint != "login" and not session.get("auth"):
            return redirect(url_for("login"))
        return None

    @app.after_request
    def headers(resp):
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---- auth
    @app.route("/login", methods=["GET", "POST"])
    def login():
        ip = request.remote_addr or "?"
        count, locked = fails.get(ip, (0, 0))
        if request.method == "POST":
            if time.time() < locked:
                flash(f"Too many attempts. Try again in {int(locked - time.time())} seconds.", "error")
            else:
                w = svc.store.get()["web"]
                ok = (hmac.compare_digest(request.form.get("username", ""), w["username"])
                      and w["password_hash"]
                      and check_password_hash(w["password_hash"], request.form.get("password", "")))
                if ok:
                    fails.pop(ip, None)
                    session.clear()
                    session["auth"] = True
                    session.permanent = True
                    return redirect(url_for("dashboard"))
                count += 1
                fails[ip] = (0, time.time() + LOCK_SECONDS) if count >= MAX_FAILS else (count, 0)
                flash("Wrong username or password.", "error")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---- dashboard
    @app.get("/")
    def dashboard():
        s = svc.snapshot()
        notified = {h["id"] for h in s["history"] if h["kind"] == "new"}
        tpl = "_dashboard.html" if request.args.get("partial") else "dashboard.html"
        return render_template(tpl, s=s, notified=notified, columns=dict(ALL_COLUMNS))

    @app.post("/check-now")
    def check_now():
        svc.request_check()
        flash("Check started. This page updates by itself.", "ok")
        return redirect(url_for("dashboard"))

    # ---- settings
    def render_settings(cfg):
        return render_template(
            "settings.html", cfg=cfg, columns=ALL_COLUMNS, status_codes=STATUS_CODES,
            has_secret={"ex": bool(cfg["extranet"]["password"]),
                        "em": bool(cfg["email"]["smtp_password"]),
                        "tg": bool(cfg["telegram"]["bot_token"])})

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        old = svc.store.get()
        if request.method == "GET":
            return render_settings(old)

        action = request.form.get("action", "save")
        cfg, errs = form_to_config(request.form, old)

        if action == "reset_baseline":
            svc.reset_baseline()
            flash("Done. The next check will remember the current leads without sending notifications.", "ok")
            return redirect(url_for("settings"))

        if action == "save":
            errs += validate(cfg)
            if errs:
                for e in errs:
                    flash(e, "error")
                return render_settings(cfg)
            svc.store.save(cfg)
            svc.config_changed()
            msg = "Settings saved."
            if (cfg["web"]["host"], cfg["web"]["port"]) != (old["web"]["host"], old["web"]["port"]):
                msg += " The web address changes after you restart the service (systemctl restart lead-watcher)."
            flash(msg, "ok")
            return redirect(url_for("settings"))

        # test actions use the values currently in the form, without saving them
        for e in errs:
            flash(e, "error")
        try:
            if action == "test_login":
                leads, _stats, total = core.fetch_all(cfg)
                flash(f"Logged in. Found {total} leads; the newest is "
                      f"{leads[0]['fields'].get('name', '?') if leads else 'none'}.", "ok")
            elif action == "test_notify":
                res = core.send_test(cfg)
                flash("Test sent: " + ", ".join(f"{k} {v}" for k, v in res.items()), "ok")
            elif action == "tg_find":
                token = cfg["telegram"]["bot_token"]
                if not token:
                    raise RuntimeError("Enter the bot token first.")
                chats = core.telegram_chats(token)
                if chats:
                    flash("Chats that messaged your bot: " + "; ".join(f"{cid} ({name})" for cid, name in chats), "ok")
                else:
                    flash("No chats found yet. Send your bot a message (or write in the group it's in), then try again.", "error")
        except Exception as ex:
            flash(str(ex) or type(ex).__name__, "error")
        return render_settings(cfg)

    return app
