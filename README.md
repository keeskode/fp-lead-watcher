# Lead Watcher

Checks the Fountaine Pajot dealer extranet for new leads on a schedule and notifies you by **email** and/or **Telegram**.
It runs as a service with its own web page: see the latest check, and change every setting (including how often it checks) without touching a file or a cron job.

## What you get

- Checks every N minutes (default 60). Change the interval on the settings page; it applies immediately.
- Notifies about new leads, and optionally about status changes (for example a colleague takes a lead).
- Choose what the message contains: which columns, their labels, a link to the lead, pipeline totals.
- Email, Telegram, or both. If one channel is down, the other still delivers.
- Dashboard: status of the last check, next check, latest leads, notifications sent, recent problems.
- Starts at boot, restarts if it crashes.

## Install on Debian (Proxmox LXC or VM)

A small **Debian 12 LXC container** is enough (1 core, 256 MB RAM, 2 GB disk). A VM works the same.

```bash
apt update && apt install -y pipx git
pipx ensurepath && source ~/.bashrc

# from your GitHub repository (private repos: use a deploy key with git+ssh://git@github.com/YOU/lead-watcher.git)
pipx install "git+https://github.com/YOU/lead-watcher.git"

# installs the systemd service, starts it, and prints the web address and first password
sudo $(which lead-watcher) install-service      # (just `lead-watcher install-service` when you are root)
```

Open the printed address (for example `http://192.168.1.50:8080`), log in, fill in your **extranet login** and **email/Telegram**, press **Send test notification**, then **Save settings**. The first check remembers the leads that already exist and does not notify about them; from then on you are told about new ones.

### Telegram in two minutes

1. In Telegram, talk to `@BotFather`, send `/newbot`, copy the token.
2. Send any message to your new bot (or add it to a group and write there).
3. In Settings, paste the token and press **Find my chat ID**. Paste the ID into *Chat IDs*.

### Gmail as the email sender

Use `smtp.gmail.com`, port 587, STARTTLS, your address as username, and an **app password** (Google account > Security > App passwords).

## Everyday use

| What | How |
|---|---|
| Open the UI | `http://<server-ip>:8080` |
| See logs | `journalctl -u lead-watcher -f` |
| Restart | `systemctl restart lead-watcher` |
| Forgot the web password | `lead-watcher set-password` then restart |
| Update | `pipx install --force "git+https://github.com/YOU/lead-watcher.git" && systemctl restart lead-watcher` |
| Remove the service | `lead-watcher uninstall-service` (your data stays) |
| Try without notifying | `lead-watcher --data-dir /var/lib/lead-watcher dry-run` |

Data lives in `/var/lib/lead-watcher` (`config.yaml`, `state.json`, `status.json`). Back up `config.yaml` to keep your settings. To migrate to another machine, copy that folder.

## Good to know

- **Security.** The web UI holds your extranet and SMTP passwords, so it has a login (random password at install, changeable in Settings) and the files are readable by the service user only. Keep it on your local network; don't port-forward it to the internet. Set *Listen on* to `127.0.0.1` if you only want local access (for example behind a reverse proxy).
- **Time zone.** Times on the dashboard use the server's time zone: `timedatectl set-timezone Europe/Amsterdam`.
- **Failed checks** are retried after 5 minutes (or the interval if shorter) and shown on the dashboard.
- **Selling it.** Each dealer installs their own copy with their own login, so nobody's credentials leave their server. Fountaine Pajot's extranet terms may restrict automated access; check that before commercial use.

## Troubleshooting

- *Login failed:* try the same email and password in the browser; use **Test login** in Settings.
- *"The extranet did not return lead data":* the site may have changed. Run `lead-watcher dry-run --raw` and look in `./dump`.
- *Nothing arrives:* use **Send test notification**. For Gmail check the app password; for Telegram make sure you messaged the bot first.
- *Can't reach the page:* check `systemctl status lead-watcher` and that the LXC firewall allows port 8080.

## Development

```bash
pip install -e .
python tests/test_e2e.py          # end-to-end test against a fake extranet
lead-watcher --data-dir ./data run --port 8080
```
