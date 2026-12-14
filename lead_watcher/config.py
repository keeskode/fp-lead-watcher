"""Configuration: defaults, normalisation, validation and the on-disk store."""
import copy
import os
import re
import threading
from pathlib import Path

import yaml

# Columns available in the extranet leads table (key, default label)
ALL_COLUMNS = [
    ("name", "Customer"),
    ("model", "Boat"),
    ("createdAt", "Created"),
    ("source", "Source"),
    ("configuration", "Configuration"),
    ("status", "Status"),
    ("sourcingCategory", "Request type"),
    ("user", "Assigned to"),
    ("dealership", "Dealer"),
]
COLUMN_KEYS = [k for k, _ in ALL_COLUMNS]

# Status codes understood by the datatable endpoint (code, label)
STATUS_CODES = [
    ("consult", "To consult"),
    ("qualify", "To qualify"),
    ("exchange", "In discussion"),
    ("negotiation", "In negotiation"),
    ("concluded", "Concluded"),
    ("finalized", "Finalized"),
    ("lost", "Lost"),
    ("stand-by", "Stand-by"),
]

DEFAULTS = {
    "extranet": {
        "base_url": "https://extranet.fountaine-pajot.com",
        "language": "en",
        "email": "",
        "password": "",
        "lead_type": "new",
        "page_size": 50,
        "max_pages": 1,
        "statuses": [c for c, _ in STATUS_CODES],
        "extra_params": {},
        "lead_link_regex": r"/leads/(\d+)",
        "timeout": 30,
        "user_agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"),
    },
    "schedule": {"enabled": True, "interval_minutes": 60},
    "notify": {
        "dealer_name": "My dealership",
        "subject": "[Leads] {count} new lead(s) - {dealer}",
        "on_new_lead": True,
        "on_status_change": False,
        "notify_on_first_run": False,
        "only_statuses": [],
        "ignore_statuses": ["lost"],
        "fields": ["name", "model", "createdAt", "sourcingCategory", "status", "user"],
        "field_labels": dict(ALL_COLUMNS),
        "include_stats": True,
        "include_link": True,
        "format": "html",
    },
    "email": {
        "enabled": False,
        "smtp_host": "",
        "smtp_port": 587,
        "security": "starttls",
        "smtp_user": "",
        "smtp_password": "",
        "from": "",
        "to": [],
    },
    "telegram": {
        "enabled": False,
        "bot_token": "",
        "chat_ids": [],
        "disable_link_preview": True,
    },
    "web": {"host": "0.0.0.0", "port": 8080, "username": "admin", "password_hash": ""},
}


def split_list(text):
    return [p for p in re.split(r"[,;\s]+", str(text or "")) if p]


def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def normalize(cfg):
    e, t, n, x, s = cfg["email"], cfg["telegram"], cfg["notify"], cfg["extranet"], cfg["schedule"]
    e["to"] = split_list(e["to"]) if isinstance(e["to"], str) else [str(a) for a in e["to"]]
    t["chat_ids"] = (split_list(t["chat_ids"]) if isinstance(t["chat_ids"], str)
                     else [str(a) for a in t["chat_ids"]])
    for key in ("only_statuses", "ignore_statuses"):
        if isinstance(n[key], str):
            n[key] = split_list(n[key])
    n["fields"] = [f for f in n["fields"] if f in COLUMN_KEYS] or list(DEFAULTS["notify"]["fields"])
    x["page_size"] = _int(x["page_size"], 50, 5, 200)
    x["max_pages"] = _int(x["max_pages"], 1, 1, 10)
    s["interval_minutes"] = _int(s["interval_minutes"], 60, 1, 1440)
    e["smtp_port"] = _int(e["smtp_port"], 587, 1, 65535)
    cfg["web"]["port"] = _int(cfg["web"]["port"], 8080, 1, 65535)
    return cfg


def validate(cfg):
    """Return a list of human-readable problems that should block saving."""
    errs = []
    n, e, t = cfg["notify"], cfg["email"], cfg["telegram"]
    try:
        n["subject"].format(count=1, dealer="x")
    except Exception:
        errs.append("Email subject may only use the placeholders {count} and {dealer}.")
    if e["enabled"]:
        if not e["smtp_host"]:
            errs.append("Email is on, but no SMTP server is set.")
        if not e["to"]:
            errs.append("Email is on, but no recipient is set.")
    if t["enabled"]:
        if not t["bot_token"]:
            errs.append("Telegram is on, but no bot token is set.")
        if not t["chat_ids"]:
            errs.append("Telegram is on, but no chat ID is set.")
    if not n["fields"]:
        errs.append("Select at least one field to include in notifications.")
    if not cfg["web"]["username"].strip():
        errs.append("The web UI username can't be empty.")
    return errs


def resolve_home(arg=None):
    if arg:
        return Path(arg).expanduser()
    env = os.environ.get("LEAD_WATCHER_HOME")
    if env:
        return Path(env).expanduser()
    system_dir = Path("/var/lib/lead-watcher")
    if system_dir.exists():
        return system_dir
    return Path.home() / ".lead-watcher"


class ConfigStore:
    """Reads/writes config.yaml, reloading automatically when the file changes."""

    def __init__(self, home):
        self.home = Path(home)
        self.path = self.home / "config.yaml"
        self._lock = threading.RLock()
        self._cache = None
        self._mtime = None

    def get(self):
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except FileNotFoundError:
                mtime = None
            if self._cache is None or mtime != self._mtime:
                raw = {}
                if mtime is not None:
                    raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
                self._cache = normalize(deep_merge(DEFAULTS, raw))
                self._mtime = mtime
            return copy.deepcopy(self._cache)

    def save(self, cfg):
        with self._lock:
            self.home.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                yaml.safe_dump(cfg, f, sort_keys=False, allow_unicode=True)
            os.replace(tmp, self.path)
            self._cache = None
