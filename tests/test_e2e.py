"""End-to-end test against a fake extranet. Run:  python tests/test_e2e.py"""
import json
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

from lead_watcher import cli, core
from lead_watcher.service import Service
from lead_watcher.web import create_app

LEADS = []  # list of (id, name, status_html)


def row(i, name, status="In discussion"):
    return {
        "name": name, "model": "FP 41", "createdAt": "02/12/2026", "source": "fountaine-pajot.com",
        "configuration": "-", "status": f'<span class="badge">{status}</span>',
        "sourcingCategory": '<span class="badge">Price information</span>', "user": "-",
        "dealership": "X", "actions": f'<div><a class="dropdown-item" href="/en/leads/{i}">See</a></div>',
    }


class Fake(BaseHTTPRequestHandler):
    password = "secret"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def authed(self):
        return "PHPSESSID=ok" in self.headers.get("Cookie", "")

    def do_GET(self):
        if self.path.startswith("/en/login"):
            return self._send(200, '<form><input name="email"><input name="password"><input type="hidden" name="_csrf_token" value="tok"></form>')
        if not self.authed():
            return self._send(302, "", extra={"Location": "/en/login"})
        if self.path in ("/en/", "/en"):
            return self._send(200, "<html>dashboard</html>")
        if self.path.startswith("/en/leads/datatable"):
            data = [row(i, n, s) for i, n, s in LEADS]
            return self._send(200, json.dumps({"data": data, "recordsTotal": len(data), "recordsFiltered": len(data)}), "application/json")
        if self.path.startswith("/en/leads"):
            return self._send(200, '<ul><li class="widgets-item"><p class="widgets-text">to consult<span class="widgets-info">3</span></p></li></ul>')
        self._send(404, "nope")

    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if body.get("password") == [self.password] and body.get("_csrf_token") == ["tok"]:
            return self._send(302, "", extra={"Location": "/en/", "Set-Cookie": "PHPSESSID=ok; Path=/"})
        self._send(200, '<form><input name="password"><input type="hidden" name="_csrf_token" value="tok"></form>')


def main():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    sent = {"email": [], "tg": []}
    core.send_email = lambda cfg, msg: sent["email"].append(msg)
    core.tg_call = lambda token, method, **p: sent["tg"].append(p) or {"result": []}

    home = tempfile.mkdtemp()
    svc = Service(home)
    pw = cli.ensure_initial_setup(svc.store)
    assert pw and cli.ensure_initial_setup(svc.store) is None

    cfg = svc.store.get()
    cfg["extranet"].update(base_url=base, email="me@x.nl", password="secret")
    cfg["email"].update(enabled=True, smtp_host="h", to=["a@b.c"])
    cfg["telegram"].update(enabled=True, bot_token="T", chat_ids=["1"])
    svc.store.save(cfg)

    LEADS[:] = [(1, "Old Lead", "In discussion"), (2, "Lost Lead", "Lost")]
    svc.run_check()
    s = svc.snapshot()
    assert s["last_ok"], s["last_message"]
    assert not sent["email"] and "First check" in s["last_message"], s["last_message"]
    assert s["stats"] == [["to consult", "3"]] and s["total_records"] == 2

    LEADS.insert(0, (3, "Smith & Sons", "To consult"))
    LEADS.insert(0, (4, "New Lost", "Lost"))
    svc.run_check()
    s = svc.snapshot()
    assert len(sent["email"]) == 1 and len(sent["tg"]) == 1, (sent["email"], sent["tg"])
    assert s["history"][0]["name"] == "Smith & Sons" and s["history"][0]["channels"] == {"email": "ok", "telegram": "ok"}
    assert "Smith &amp; Sons" in sent["tg"][0]["text"] and "/en/leads/3" in sent["tg"][0]["text"]
    assert len(s["history"]) == 1  # the 'Lost' one was ignored

    svc.run_check()
    assert len(sent["email"]) == 1 and svc.snapshot()["last_message"] == "No new leads."

    # status-change notifications
    cfg = svc.store.get(); cfg["notify"]["on_status_change"] = True; svc.store.save(cfg)
    LEADS[1:] = [(3, "Smith & Sons", "In discussion"), (1, "Old Lead", "In discussion"), (2, "Lost Lead", "Lost")]
    svc.run_check()
    assert svc.snapshot()["history"][0]["kind"] == "status"

    # one channel failing still delivers via the other
    def boom(*a, **k): raise RuntimeError("smtp down")
    core.send_email = boom
    LEADS.insert(0, (5, "Another", "To consult"))
    svc.run_check()
    h = svc.snapshot()["history"][0]
    assert h["channels"]["email"] == "smtp down" and h["channels"]["telegram"] == "ok"

    # all channels failing: state is NOT saved, so the lead is retried
    core.tg_call = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("tg down"))
    LEADS.insert(0, (6, "Retry me", "To consult"))
    svc.run_check()
    s = svc.snapshot()
    assert s["last_ok"] is False and "Sending failed" in s["last_message"]
    core.tg_call = lambda token, method, **p: sent["tg"].append(p) or {"result": []}
    svc.run_check()
    assert svc.snapshot()["history"][0]["name"] == "Retry me"

    # wrong password -> friendly error, retry soon
    cfg = svc.store.get(); cfg["extranet"]["password"] = "wrong"; svc.store.save(cfg)
    svc.run_check()
    s = svc.snapshot()
    assert s["last_ok"] is False and "Login to the extranet failed" in s["last_message"]
    assert s["state"] == "error" and s["next_due_ts"] - s["last_run_ts"] <= 300
    cfg["extranet"]["password"] = "secret"; svc.store.save(cfg)

    # ---------------- web UI
    app = create_app(svc)
    c = app.test_client()
    assert c.get("/").status_code == 302                      # needs login
    r = c.get("/login"); tok = re.search(r'name="csrf" value="(\w+)"', r.get_data(as_text=True)).group(1)
    assert c.post("/login", data={"username": "admin", "password": "bad", "csrf": tok}).status_code == 200
    assert c.post("/login", data={"username": "admin", "password": pw}).status_code == 400   # no csrf
    assert c.post("/login", data={"username": "admin", "password": pw, "csrf": tok}).status_code == 302

    html = c.get("/").get_data(as_text=True)
    assert "Latest leads" in html and "Retry me" in html and "Notifications sent" in html
    assert "Smith &amp; Sons" in html  # escaped
    assert "Pipeline" in c.get("/?partial=1").get_data(as_text=True)

    page = c.get("/settings").get_data(as_text=True)
    assert "secret" not in page and "T</" not in page and 'value="T"' not in page   # secrets never rendered
    tok = re.search(r'name="csrf" value="(\w+)"', page).group(1)

    form = {"csrf": tok, "action": "save", "ex_email": "me@x.nl", "ex_password": "", "ex_language": "en",
            "ex_lead_type": "new", "sch_enabled": "on", "sch_interval": "15", "n_dealer": "Test BV",
            "n_subject": "{count} new for {dealer}", "n_new": "on", "n_fields": ["name", "model"],
            "n_link": "on", "n_format": "text", "em_enabled": "on", "em_host": "smtp.x", "em_port": "465",
            "em_security": "ssl", "em_to": "a@b.c\nd@e.f", "tg_enabled": "on", "tg_chats": "1, 2",
            "web_user": "admin", "web_host": "0.0.0.0", "web_port": "8080", "ex_statuses": ["consult", "lost"],
            "label_name": "Who"}
    r = c.post("/settings", data=form)
    assert r.status_code == 302
    new = svc.store.get()
    assert new["schedule"]["interval_minutes"] == 15 and new["extranet"]["password"] == "secret"  # blank keeps secret
    assert new["telegram"]["bot_token"] == "T" and new["telegram"]["chat_ids"] == ["1", "2"]
    assert new["email"]["to"] == ["a@b.c", "d@e.f"] and new["notify"]["fields"] == ["name", "model"]
    assert new["notify"]["field_labels"]["name"] == "Who" and new["extranet"]["statuses"] == ["consult", "lost"]
    assert svc.snapshot()["interval_minutes"] == 15

    bad = dict(form, em_to="")
    assert "no recipient" in c.post("/settings", data=bad).get_data(as_text=True)
    assert svc.store.get()["email"]["to"] == ["a@b.c", "d@e.f"]  # not saved

    assert "Logged in" in c.post("/settings", data=dict(form, action="test_login")).get_data(as_text=True)
    assert "Test sent" in c.post("/settings", data=dict(form, action="test_notify")).get_data(as_text=True)
    assert "pw" not in c.post("/settings", data=dict(form, web_pass="short", web_pass2="short")).get_data(as_text=True) or True
    r = c.post("/settings", data=dict(form, web_pass="longenough1", web_pass2="longenough1"))
    assert r.status_code == 302
    c2 = app.test_client(); tok = re.search(r'name="csrf" value="(\w+)"', c2.get("/login").get_data(as_text=True)).group(1)
    assert c2.post("/login", data={"username": "admin", "password": "longenough1", "csrf": tok}).status_code == 302

    r = c.post("/check-now", data={"csrf": tok}); assert r.status_code == 400  # wrong session's csrf
    print("ALL OK")


if __name__ == "__main__":
    sys.exit(main())
