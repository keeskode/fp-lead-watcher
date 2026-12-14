"""Background scheduler. Runs checks at the configured interval and records the results."""
import copy
import json
import logging
import os
import threading
import time
from pathlib import Path

from . import core
from .config import ConfigStore

log = logging.getLogger("lead_watcher")

MAX_HISTORY = 100
MAX_ERRORS = 20
RETRY_AFTER = 300  # seconds to wait before retrying after a failed check

DEFAULT_STATUS = {
    "last_run_ts": 0, "last_ok": None, "last_message": "Waiting for the first check.",
    "last_duration": 0.0, "leads_on_page": 0, "total_records": 0,
    "stats": [], "latest_leads": [], "history": [], "errors": [],
    "next_due_ts": 0, "running": False,
}


def _write_json(path, data):
    tmp = Path(str(path) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def _interval(cfg):
    return max(1, int(cfg["schedule"]["interval_minutes"])) * 60


class Service:
    def __init__(self, home):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.store = ConfigStore(self.home)
        self.state_path = self.home / "state.json"
        self.status_path = self.home / "status.json"
        self._slock = threading.RLock()      # guards self.status
        self._run_lock = threading.Lock()    # one check at a time
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._force = False
        self.status = copy.deepcopy(DEFAULT_STATUS)
        try:
            self.status.update(json.loads(self.status_path.read_text(encoding="utf-8")))
        except (FileNotFoundError, ValueError):
            pass
        self.status["running"] = False

    # ------------------------------------------------------------ state files
    def _load_state(self):
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def _save_state(self, leads):
        state = self._load_state() or {}  # merge: never forget leads that fell off page 1
        state.update({l["id"]: {"status": l["fields"].get("status", "")} for l in leads})
        _write_json(self.state_path, state)

    def reset_baseline(self):
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass

    def _persist(self):
        with self._slock:
            _write_json(self.status_path, self.status)

    # ------------------------------------------------------------ control
    def start(self):
        threading.Thread(target=self._loop, name="scheduler", daemon=True).start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def request_check(self):
        self._force = True
        self._wake.set()

    def config_changed(self):
        """Re-plan the next check after settings were saved."""
        cfg = self.store.get()
        with self._slock:
            if self.status["last_run_ts"] and self.status["last_ok"]:
                self.status["next_due_ts"] = self.status["last_run_ts"] + _interval(cfg)
            self._persist()
        self._wake.set()

    def snapshot(self):
        cfg = self.store.get()
        ex = cfg["extranet"]
        with self._slock:
            s = copy.deepcopy(self.status)
        s["configured"] = bool(ex["email"] and ex["password"])
        s["enabled"] = cfg["schedule"]["enabled"]
        s["interval_minutes"] = cfg["schedule"]["interval_minutes"]
        if s["running"]:
            s["state"] = "running"
        elif not s["configured"]:
            s["state"] = "unconfigured"
        elif not s["enabled"]:
            s["state"] = "paused"
        elif s["last_ok"] is None:
            s["state"] = "waiting"
        else:
            s["state"] = "ok" if s["last_ok"] else "error"
        return s

    # ------------------------------------------------------------ scheduler
    def _loop(self):
        log.info("Scheduler started")
        while not self._stop.is_set():
            wait = 30
            try:
                cfg = self.store.get()
                ex = cfg["extranet"]
                configured = bool(ex["email"] and ex["password"])
                enabled = cfg["schedule"]["enabled"]
                with self._slock:
                    due_ts = self.status["next_due_ts"]
                now = time.time()
                if self._force:
                    self._force = False
                    self.run_check()
                    continue
                if configured and enabled and now >= due_ts:
                    self.run_check()
                    continue
                wait = min(60, max(1, due_ts - now)) if configured and enabled else 60
            except Exception:
                log.exception("Scheduler error")
            self._wake.wait(wait)
            self._wake.clear()

    # ------------------------------------------------------------ one check
    def run_check(self):
        if not self._run_lock.acquire(blocking=False):
            return
        try:
            with self._slock:
                self.status["running"] = True
            t0 = time.time()
            cfg = self.store.get()
            ok, message, extra = True, "", {}
            try:
                ex = cfg["extranet"]
                if not (ex["email"] and ex["password"]):
                    raise RuntimeError("Not set up yet. Enter your extranet login in Settings.")
                all_leads, stats, total = core.fetch_all(cfg)
                leads = core.apply_ignore(cfg, all_leads)
                prev = self._load_state()
                events = core.detect_events(cfg, leads, prev)
                results = core.dispatch(cfg, events, stats) if events else {}
                self._save_state(leads)
                if prev is None:
                    message = (f"First check done: remembered {len(leads)} existing leads. "
                               "You'll be notified about leads that arrive from now on.")
                    if events:
                        message = f"First check done: sent {len(events)} notification(s) for existing leads."
                elif events:
                    message = f"{len(events)} new notification(s) sent."
                else:
                    message = "No new leads."
                extra = {"all_leads": all_leads, "stats": stats, "total": total,
                         "events": events, "results": results}
            except Exception as ex:
                ok, message = False, str(ex) or type(ex).__name__
                log.error("Check failed: %s", message)
            self._record(cfg, ok, message, extra, time.time() - t0)
        finally:
            with self._slock:
                self.status["running"] = False
            self._persist()
            self._run_lock.release()

    def _record(self, cfg, ok, message, extra, duration):
        now = time.time()
        with self._slock:
            s = self.status
            s["last_run_ts"], s["last_ok"] = now, ok
            s["last_message"], s["last_duration"] = message, round(duration, 1)
            if ok:
                s["next_due_ts"] = now + _interval(cfg)
                s["stats"] = extra["stats"]
                s["leads_on_page"] = len(extra["all_leads"])
                s["total_records"] = extra["total"]
                s["latest_leads"] = [{"id": l["id"], "url": l["url"], "fields": l["fields"]}
                                     for l in extra["all_leads"][:15]]
                for ev in reversed(extra["events"]):
                    f = ev["lead"]["fields"]
                    s["history"].insert(0, {
                        "ts": now, "kind": ev["kind"], "id": ev["lead"]["id"], "url": ev["lead"]["url"],
                        "name": f.get("name", ""), "model": f.get("model", ""),
                        "status": f.get("status", ""), "old_status": ev.get("old_status", ""),
                        "channels": extra["results"],
                    })
                del s["history"][MAX_HISTORY:]
            else:
                s["next_due_ts"] = now + min(_interval(cfg), RETRY_AFTER)
                s["errors"].insert(0, {"ts": now, "message": message})
                del s["errors"][MAX_ERRORS:]
        self._persist()
