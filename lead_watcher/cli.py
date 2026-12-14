"""Command line: run the service, install it as a systemd unit, and a few helpers."""
import argparse
import getpass
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from werkzeug.security import generate_password_hash

from . import __version__, core
from .config import ConfigStore, resolve_home

log = logging.getLogger("lead_watcher")

UNIT_PATH = Path("/etc/systemd/system/lead-watcher.service")
UNIT = """[Unit]
Description=Lead Watcher (Fountaine Pajot extranet lead notifications)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Environment=LEAD_WATCHER_HOME={home}
Environment=PYTHONUNBUFFERED=1
ExecStart={python} -m lead_watcher run
Restart=always
RestartSec=10
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "localhost"


def ensure_initial_setup(store):
    """Create config with a random web password on first start. Returns the password or None."""
    cfg = store.get()
    if cfg["web"]["password_hash"]:
        return None
    password = secrets.token_urlsafe(9)
    cfg["web"]["password_hash"] = generate_password_hash(password)
    store.save(cfg)
    return password


def cmd_run(args):
    from waitress import serve
    from .service import Service
    from .web import create_app

    home = resolve_home(args.data_dir)
    try:
        svc = Service(home)
        password = ensure_initial_setup(svc.store)
    except PermissionError:
        sys.exit(f"Can't write to {home}. Run as the service user or use --data-dir.")
    if password:
        log.warning("=" * 60)
        log.warning("First start. Web login:  %s  /  %s", svc.store.get()["web"]["username"], password)
        log.warning("Change it under Settings > This web page.")
        log.warning("=" * 60)
    web = svc.store.get()["web"]
    host, port = args.host or web["host"], args.port or web["port"]
    svc.start()
    app = create_app(svc)
    log.info("Lead Watcher %s: data in %s, web UI on http://%s:%s", __version__, home, local_ip() if host == "0.0.0.0" else host, port)
    serve(app, host=host, port=port, threads=4, ident="lead-watcher")


def cmd_install_service(args):
    if os.geteuid() != 0:
        sys.exit("Run this as root:  sudo $(which lead-watcher) install-service")
    if not shutil.which("systemctl"):
        sys.exit("systemd was not found on this system.")
    user = args.user or os.environ.get("SUDO_USER") or "root"
    home = Path(args.data_dir or "/var/lib/lead-watcher")
    import pwd
    try:
        pwd.getpwnam(user)
    except KeyError:
        sys.exit(f"User '{user}' does not exist.")

    home.mkdir(parents=True, exist_ok=True)
    store = ConfigStore(home)
    store.save(store.get())  # writes config.yaml if missing
    password = ensure_initial_setup(store)
    for p in [home, *home.iterdir()]:
        shutil.chown(p, user=user)
    os.chmod(home, 0o700)

    UNIT_PATH.write_text(UNIT.format(user=user, home=home, python=sys.executable))
    for cmd in (["daemon-reload"], ["enable", "lead-watcher"], ["restart", "lead-watcher"]):
        try:
            subprocess.run(["systemctl", *cmd], check=True)
        except subprocess.CalledProcessError:
            sys.exit(f"'systemctl {' '.join(cmd)}' failed. Is systemd running on this machine? "
                     f"(The unit file was written to {UNIT_PATH}.)")

    port = store.get()["web"]["port"]
    print(f"\nLead Watcher is installed and running as user '{user}'. It starts again after every reboot.")
    print(f"Open:  http://{local_ip()}:{port}")
    if password:
        print(f"Login: {store.get()['web']['username']}  /  {password}")
        print("Write this password down now. It is only shown once. You can change it in Settings.")
    else:
        print("The existing web login was kept.")
    print("Logs:  journalctl -u lead-watcher -f")


def cmd_uninstall_service(args):
    if os.geteuid() != 0:
        sys.exit("Run this as root.")
    subprocess.run(["systemctl", "disable", "--now", "lead-watcher"], check=False)
    UNIT_PATH.unlink(missing_ok=True)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    print("Service removed. Your settings and data in /var/lib/lead-watcher were kept.")


def cmd_set_password(args):
    store = ConfigStore(resolve_home(args.data_dir))
    cfg = store.get()
    pw = getpass.getpass("New web UI password: ")
    if len(pw) < 8 or pw != getpass.getpass("Repeat: "):
        sys.exit("Passwords must match and be at least 8 characters.")
    cfg["web"]["password_hash"] = generate_password_hash(pw)
    store.save(cfg)
    print(f"Password updated for user '{cfg['web']['username']}'.")


def cmd_test(args):
    cfg = ConfigStore(resolve_home(args.data_dir)).get()
    print("Sent:", core.send_test(cfg))


def cmd_dry_run(args):
    """Fetch and print what the service would see, without notifying or saving anything."""
    store = ConfigStore(resolve_home(args.data_dir))
    cfg = store.get()
    dump = None
    if args.raw:
        dump = "dump"
        Path(dump).mkdir(exist_ok=True)
    leads, stats, total = core.fetch_all(cfg, dump)
    print(f"{len(leads)} leads on this page, {total} in total.")
    for l in leads[:5]:
        print(" -", l["id"], l["fields"].get("name"), "|", l["fields"].get("model"), "|", l["fields"].get("status"))
    print("Pipeline:", ", ".join(f"{a}: {b}" for a, b in stats))
    if args.raw:
        print("Raw responses saved in ./dump")


def main():
    ap = argparse.ArgumentParser(prog="lead-watcher", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--data-dir", help="where config and state live (default: $LEAD_WATCHER_HOME, /var/lib/lead-watcher or ~/.lead-watcher)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="run the scheduler and web UI in the foreground")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("install-service", help="install and start a systemd service (needs root)")
    p.add_argument("--user", help="user to run as (default: the user who called sudo)")
    p.set_defaults(fn=cmd_install_service)

    sub.add_parser("uninstall-service", help="remove the systemd service").set_defaults(fn=cmd_uninstall_service)
    sub.add_parser("set-password", help="set the web UI password").set_defaults(fn=cmd_set_password)
    sub.add_parser("test", help="send a test notification to all enabled channels").set_defaults(fn=cmd_test)
    p = sub.add_parser("dry-run", help="fetch leads and print them, without notifying")
    p.add_argument("--raw", action="store_true", help="also save raw responses to ./dump")
    p.set_defaults(fn=cmd_dry_run)

    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        args.fn(args)
    except KeyboardInterrupt:
        pass
    except (RuntimeError, core.LoginError) as ex:
        sys.exit(f"Error: {ex}")


if __name__ == "__main__":
    main()
