"""Talking to the extranet and to the notification channels. No file I/O here."""
import hashlib
import logging
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from html import escape
from pathlib import Path

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("lead_watcher")


class LoginError(Exception):
    pass


# --------------------------------------------------------------------------- extranet
class Extranet:
    COLUMNS = ["name", "model", "createdAt", "source", "configuration",
               "status", "sourcingCategory", "user", "dealership", "actions"]

    def __init__(self, cfg):
        self.c = cfg["extranet"]
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": self.c["user_agent"],
                               "Accept-Language": "en-US,en;q=0.9"})
        self.logged_in = False

    def url(self, path):
        return self.c["base_url"].rstrip("/") + path.replace("{lang}", self.c["language"])

    def login(self):
        login_url = self.url("/{lang}/login")
        r = self.s.get(login_url, timeout=self.c["timeout"])
        r.raise_for_status()
        tok = BeautifulSoup(r.text, "html.parser").find("input", {"name": "_csrf_token"})
        data = {"email": self.c["email"], "password": self.c["password"], "_remember_me": "on"}
        if tok:
            data["_csrf_token"] = tok["value"]
        r = self.s.post(login_url, data=data, headers={"Referer": login_url},
                        timeout=self.c["timeout"])
        r.raise_for_status()
        if self._looks_like_login(r):
            raise LoginError("Login to the extranet failed. Check the email and password in Settings.")
        self.logged_in = True

    @staticmethod
    def _looks_like_login(resp):
        return "/login" in resp.url or ('name="password"' in resp.text and 'name="_csrf_token"' in resp.text)

    def _get(self, url, **kw):
        if not self.logged_in:
            self.login()
        kw.setdefault("timeout", self.c["timeout"])
        r = self.s.get(url, **kw)
        if self._looks_like_login(r):
            self.login()
            r = self.s.get(url, **kw)
        r.raise_for_status()
        return r

    def leads_page_html(self):
        return self._get(self.url("/{lang}/leads/" if self.c["lead_type"] == "new" else "/{lang}/leads/used")).text

    def rows(self, dump_dir=None):
        cols = self.COLUMNS
        rows, total, start = [], 0, 0
        for page in range(self.c["max_pages"]):
            params = {
                "type": self.c["lead_type"], "draw": page + 1, "start": start,
                "length": self.c["page_size"], "search[value]": "", "search[regex]": "false",
                "order[0][column]": cols.index("createdAt"), "order[0][dir]": "desc",
                "name": "", "status[]": self.c["statuses"], "date[min]": "", "date[max]": "",
                "initialization": "yes", "tableId": "lead", "_": int(time.time() * 1000),
            }
            for i, name in enumerate(cols):
                params[f"columns[{i}][data]"] = name
                params[f"columns[{i}][name]"] = ""
                params[f"columns[{i}][searchable]"] = "true"
                params[f"columns[{i}][orderable]"] = "false" if name == "actions" else "true"
                params[f"columns[{i}][search][value]"] = ""
                params[f"columns[{i}][search][regex]"] = "false"
            params.update(self.c["extra_params"])
            r = self._get(self.url("/{lang}/leads/datatable"), params=params, headers={
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": self.url("/{lang}/leads/"),
            })
            if dump_dir:
                (Path(dump_dir) / f"datatable_page{page}.json").write_text(r.text, encoding="utf-8")
            try:
                payload = r.json()
            except ValueError:
                raise RuntimeError("The extranet did not return lead data (expected JSON). "
                                   "The site may have changed.") from None
            data = payload.get("data", [])
            rows.extend(data)
            total = payload.get("recordsFiltered", payload.get("recordsTotal", len(rows)))
            start += self.c["page_size"]
            if not data or start >= total:
                break
        return rows, total


def clean_cell(value):
    """Plain text; badge spans (status etc.) become 'A, B'."""
    if value is None:
        return ""
    soup = BeautifulSoup(str(value), "html.parser")
    badges = [b.get_text(" ", strip=True) for b in soup.select("span.badge")]
    return ", ".join(badges) if badges else soup.get_text(" ", strip=True)


def parse_row(raw, cfg):
    ex = cfg["extranet"]
    cells = raw if isinstance(raw, dict) else dict(zip(Extranet.COLUMNS, raw))
    fields = {k: clean_cell(v) for k, v in cells.items()
              if k != "actions" and not isinstance(v, (dict, list))}
    link_re = re.compile(ex["lead_link_regex"])
    url = lead_id = None
    for v in cells.values():
        if not isinstance(v, str):
            continue
        for a in BeautifulSoup(v, "html.parser").find_all("a", href=True):
            m = link_re.search(a["href"])
            if m:
                url, lead_id = a["href"], m.group(1)
                break
        if url:
            break
    if not lead_id:
        lead_id = str(cells.get("id") or cells.get("DT_RowId") or "")
    if not lead_id:
        basis = "|".join(fields.get(k, "") for k in ("name", "createdAt", "model"))
        lead_id = "h_" + hashlib.sha1(basis.encode()).hexdigest()[:12]
    if url and url.startswith("/"):
        url = ex["base_url"].rstrip("/") + url
    return {"id": lead_id, "url": url, "fields": fields}


def parse_stats(html):
    stats = []
    for li in BeautifulSoup(html, "html.parser").select("li.widgets-item"):
        span, text = li.select_one(".widgets-info"), li.select_one(".widgets-text")
        if span and text:
            value = span.get_text(strip=True)
            stats.append([text.get_text(" ", strip=True).replace(value, "", 1).strip(), value])
    return stats


def fetch_all(cfg, dump_dir=None):
    """Log in and fetch the newest leads. Returns (leads, stats, total_records)."""
    client = Extranet(cfg)
    rows, total = client.rows(dump_dir)
    leads = [parse_row(r, cfg) for r in rows]
    try:
        stats = parse_stats(client.leads_page_html())
    except Exception as ex:  # stats are a nice-to-have
        log.warning("Could not read pipeline stats: %s", ex)
        stats = []
    return leads, stats, total


# --------------------------------------------------------------------------- event detection
def _match(lead, needles):
    st = lead["fields"].get("status", "").lower()
    return any(s.lower() in st for s in needles)


def apply_ignore(cfg, leads):
    ign = cfg["notify"]["ignore_statuses"]
    return [l for l in leads if not _match(l, ign)] if ign else leads


def detect_events(cfg, leads, prev):
    """prev=None means first run (baseline)."""
    n = cfg["notify"]
    only = n["only_statuses"]
    wanted = lambda l: not only or _match(l, only)  # noqa: E731
    if prev is None:
        return [{"kind": "new", "lead": l} for l in leads if wanted(l)] if n["notify_on_first_run"] else []
    events = []
    for l in leads:
        old = prev.get(l["id"])
        if old is None:
            if n["on_new_lead"] and wanted(l):
                events.append({"kind": "new", "lead": l})
        elif n["on_status_change"] and old.get("status") != l["fields"].get("status", "") and wanted(l):
            events.append({"kind": "status", "lead": l, "old_status": old.get("status", "")})
    return events


# --------------------------------------------------------------------------- email
def build_message(cfg, events, stats):
    n, e = cfg["notify"], cfg["email"]
    labels, fields = n["field_labels"], n["fields"]
    label = lambda f: labels.get(f, f)  # noqa: E731
    lines = []
    for ev in events:
        lead = ev["lead"]
        lines.append("NEW LEAD" if ev["kind"] == "new"
                     else f"STATUS CHANGE ({ev['old_status']} -> {lead['fields'].get('status', '')})")
        lines += [f"  {label(f)}: {lead['fields'].get(f, '')}" for f in fields]
        if n["include_link"] and lead["url"]:
            lines.append(f"  Link: {lead['url']}")
        lines.append("")
    if n["include_stats"] and stats:
        lines.append("Pipeline overview:")
        lines += [f"  {lab}: {val}" for lab, val in stats]

    msg = EmailMessage()
    msg["Subject"] = n["subject"].format(count=len(events), dealer=n["dealer_name"])
    msg["From"] = e["from"] or e["smtp_user"]
    msg["To"] = ", ".join(e["to"])
    msg.set_content("\n".join(lines))

    if n["format"] == "html":
        h = ["<html><body style='font-family:Arial,sans-serif;font-size:14px'>",
             "<table cellpadding='6' cellspacing='0' style='border-collapse:collapse;border:1px solid #ddd'>",
             "<tr style='background:#012737;color:#fff'><th align='left'>Type</th>"
             + "".join(f"<th align='left'>{escape(label(f))}</th>" for f in fields)
             + ("<th></th>" if n["include_link"] else "") + "</tr>"]
        for ev in events:
            lead = ev["lead"]
            kind = "New" if ev["kind"] == "new" else (
                f"{escape(ev['old_status'])} &rarr; {escape(lead['fields'].get('status', ''))}")
            h.append(f"<tr style='border-top:1px solid #ddd'><td>{kind}</td>"
                     + "".join(f"<td>{escape(lead['fields'].get(f, ''))}</td>" for f in fields)
                     + (f"<td><a href='{escape(lead['url'], quote=True)}'>Open</a></td>" if n["include_link"] and lead["url"]
                        else ("<td></td>" if n["include_link"] else ""))
                     + "</tr>")
        h.append("</table>")
        if n["include_stats"] and stats:
            h.append("<p><b>Pipeline overview</b></p><ul>"
                     + "".join(f"<li>{escape(lab)}: {escape(val)}</li>" for lab, val in stats) + "</ul>")
        h.append("</body></html>")
        msg.add_alternative("\n".join(h), subtype="html")
    return msg


def send_email(cfg, msg):
    e = cfg["email"]
    if e["security"] == "ssl":
        server = smtplib.SMTP_SSL(e["smtp_host"], e["smtp_port"],
                                  context=ssl.create_default_context(), timeout=30)
    else:
        server = smtplib.SMTP(e["smtp_host"], e["smtp_port"], timeout=30)
        if e["security"] == "starttls":
            server.starttls(context=ssl.create_default_context())
    try:
        if e["smtp_user"]:
            server.login(e["smtp_user"], e["smtp_password"])
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


# --------------------------------------------------------------------------- telegram
TG_LIMIT = 4000  # Telegram max is 4096 characters per message


def build_telegram_messages(cfg, events, stats):
    n = cfg["notify"]
    labels = n["field_labels"]
    blocks = []
    for ev in events:
        lead = ev["lead"]
        lines = (["\U0001F195 <b>New lead</b>"] if ev["kind"] == "new" else
                 [f"\U0001F504 <b>Status change:</b> {escape(ev['old_status'])} \u2192 "
                  f"{escape(lead['fields'].get('status', ''))}"])
        lines += [f"<b>{escape(labels.get(f, f))}:</b> {escape(lead['fields'].get(f, ''))}" for f in n["fields"]]
        if n["include_link"] and lead["url"]:
            lines.append(f'<a href="{escape(lead["url"], quote=True)}">Open lead</a>')
        blocks.append("\n".join(lines))
    if n["include_stats"] and stats:
        blocks.append("\U0001F4CA <b>Pipeline</b>\n" + "\n".join(f"{escape(a)}: {escape(b)}" for a, b in stats))
    cur, messages = f"<b>{escape(n['dealer_name'])}</b> \u2013 {len(events)} update(s)", []
    for b in blocks:
        if len(cur) + len(b) + 2 > TG_LIMIT:
            messages.append(cur)
            cur = b
        else:
            cur += "\n\n" + b
    messages.append(cur)
    return messages


def tg_call(token, method, **payload):
    """Telegram Bot API call that never leaks the token in error messages."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=30)
    except requests.RequestException as ex:
        raise RuntimeError(f"Telegram request failed ({type(ex).__name__})") from None
    if not r.ok:
        raise RuntimeError(f"Telegram error {r.status_code}: {r.text[:200]}")
    return r.json()


def send_telegram(cfg, events, stats):
    t = cfg["telegram"]
    for text in build_telegram_messages(cfg, events, stats):
        for chat_id in t["chat_ids"]:
            tg_call(t["bot_token"], "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                    disable_web_page_preview=t["disable_link_preview"])


def telegram_chats(token):
    """Chats that recently messaged the bot: [(chat_id, name)]."""
    seen = {}
    for u in tg_call(token, "getUpdates").get("result", []):
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat")
        if chat:
            seen[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name", "")
    return list(seen.items())


# --------------------------------------------------------------------------- dispatch
def dispatch(cfg, events, stats):
    """Send to every enabled channel. Returns {channel: 'ok' | error}. Raises if all fail."""
    channels = []
    if cfg["email"]["enabled"]:
        channels.append(("email", lambda: send_email(cfg, build_message(cfg, events, stats))))
    if cfg["telegram"]["enabled"]:
        channels.append(("telegram", lambda: send_telegram(cfg, events, stats)))
    if not channels:
        raise RuntimeError("No notification channel is turned on. Enable email or Telegram in Settings.")
    results = {}
    for name, fn in channels:
        try:
            fn()
            results[name] = "ok"
        except Exception as ex:
            log.error("Sending via %s failed: %s", name, ex)
            results[name] = str(ex)[:200] or type(ex).__name__
    if all(v != "ok" for v in results.values()):
        raise RuntimeError("Sending failed. " + "; ".join(f"{k}: {v}" for k, v in results.items()))
    return results


def send_test(cfg):
    fake = {"id": "0", "url": cfg["extranet"]["base_url"],
            "fields": {f: f"Example {f}" for f in cfg["notify"]["fields"]}}
    return dispatch(cfg, [{"kind": "new", "lead": fake}], [["to consult", "1"], ["in exchange", "692"]])
