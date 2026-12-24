# Running the engine on your own server (VPS)

This is the recommended way to run the Sales Engine: it works 24/7, also while your computer is off, and you can
use the dashboard from your phone. You need one Linux server with Docker (any small VPS will do) and about ten
minutes.

`deploy/vps/` runs the engine as two containers:

| Container | What it does | Reachable from |
|---|---|---|
| `engine` | API, dashboard, job queue, scheduler (autopilot, follow-ups, sends, daily backups), SQLite database | the server only (`127.0.0.1:8000`) |
| `caddy` | HTTPS for your address, with automatic certificates | the internet (ports 80 and 443) |

The engine is capped at 1.5 GB of memory and 2 CPUs so other services on the server keep their room. Both containers
restart automatically after a crash or a reboot.

## 1. Install

Log in to the server (PuTTY on Windows, or `ssh root@<server ip>` on a Mac or Linux) and run these lines as root.
Replace `203-0-113-7` with your server's IP address written with dashes: that gives you a free address,
`203-0-113-7.sslip.io`, with no domain to buy. If you have a domain pointing at the server, use it instead.

```bash
git clone https://github.com/douphealth/autonomous-website-sales-engine.git /opt/sales-engine
SITE_ADDRESS=203-0-113-7.sslip.io bash /opt/sales-engine/deploy/vps/install.sh
```

If you will also use the hosted dashboard on Cloudflare Pages (see section 5), add its address on the second line,
before `bash`: `CORS_ORIGINS=https://<your-project>.pages.dev`.

The installer builds and starts everything, waits until the engine is healthy, and ends like this:

```
==> Done. Your dashboard: https://203-0-113-7.sslip.io/

Pairing code: K7QM-4XPA (valid 30 minutes, works once)
Enter it on your dashboard's connect screen.
Or open one of these links on the device you want to connect:
  https://203-0-113-7.sslip.io/#/connect?code=K7QM-4XPA

    Run `sudo sales-engine pair` any time to connect another device.
```

The engine starts safely: in practice mode (nothing is sent to anyone), with approval required and the autopilot
off. Everything else (your business details, email sending, search keys, payments, autopilot, going live) is set in
the dashboard.

## 2. Connect your browser and your phone

1. Open the dashboard address on the device (computer, phone or tablet).
2. Enter the pairing code, for example `K7QM-4XPA` (capital letters or not, with or without the dash), and press
   **Connect**.

That device is now connected and stays connected. Each code works once and expires after 15 minutes (30 for the one
the installer prints), so for the next device make a new code in either way:

* On the server: `sudo sales-engine pair`
* On a device that is already connected: **System > Connect another device**. It shows a code and a link you can
  send to your phone.

Every device gets its own device key. It is kept in that browser only, is never shown on any page, and can be
removed at any time on **System > Devices** (**Revoke**): that device is disconnected at once, the others keep
working. Revoke a lost phone there.

Only enter codes you made yourself. A link that brings a code always asks before connecting.

## 3. Everyday commands

The installer adds the `sales-engine` command to the server. Run it from any folder:

| Command | What it does |
|---|---|
| `sudo sales-engine pair` | A new one-time pairing code (`sudo sales-engine pair 60` keeps it valid for 60 minutes, the maximum) |
| `sudo sales-engine status` | Is the engine running and healthy, and the dashboard address |
| `sudo sales-engine logs` | Follow the engine's log (Ctrl+C stops following; the engine keeps running) |
| `sudo sales-engine update` | Download the latest version, rebuild and restart; settings and data are kept (section 4) |
| `sudo sales-engine domain-book` | Once, optional: read a free public list of web addresses (about 1 GB, not stored) and keep the part the website check can use. More businesses can then be settled without a paid search key; the engine keeps running meanwhile |
| `sudo sales-engine restart` | Restart the engine and Caddy, for example after editing the `.env` file |
| `sales-engine help` | The list above |

`sudo` is needed because the engine's settings file is readable by the administrator only. As root you can leave it
out; without it, the command asks for `sudo` itself. The installer puts the command in `/usr/local/bin` and links it
from `/usr/bin`, so `sudo` finds it on every distribution (on RHEL, Rocky and Alma, `sudo` does not look in
`/usr/local/bin`). If `sudo sales-engine` ever says *command not found*, run `sudo /usr/local/bin/sales-engine ...`
or the installer again.

## 4. Update

```bash
sudo sales-engine update
```

It pulls the latest code, rebuilds the engine and restarts it. `.env`, your data and your connected devices are
kept, and it prints a fresh pairing code at the end (which you can ignore).
`sudo bash /opt/sales-engine/deploy/vps/install.sh` does the same.

**Which code.** An update stays on the branch the server was installed from: `main` normally, or the branch you
installed to try something early (`BRANCH=<name>` before `bash` on the install line). The first lines of the output
name it. When that branch no longer exists on GitHub (usually because it was merged), the update says so and follows
`main` from then on. To switch, name the branch:

```bash
sudo sales-engine update main
```

(`sudo BRANCH=main sales-engine update` does the same.) An update never moves the server to code that lacks
database changes it already has, because the engine could not start on it: it stops with a message, changes
nothing, and the engine keeps running.

## 5. The hosted dashboard (Cloudflare Pages)

You can also use the dashboard published on Cloudflare Pages (for example
`https://<your-project>.pages.dev`) with this engine:

1. Allow its address on the engine: in `/opt/sales-engine/.env` (`sudo nano /opt/sales-engine/.env`), set
   `CORS_ORIGINS=https://<your-project>.pages.dev` (several addresses are separated by commas), save, then run
   `sudo sales-engine restart`. You can skip this if you gave `CORS_ORIGINS` to the installer. The project's
   deployment and branch addresses (`https://<label>.<your-project>.pages.dev`) are then allowed too.
2. Let the dashboard find the engine by itself: in the Cloudflare Pages project, open **Settings > Variables and
   Secrets**, add `WSE_API_URL` = `https://203-0-113-7.sslip.io` (your engine address, no path) for Production and
   Preview, and redeploy. Without it the connect screen asks for the engine address too.
3. Open the Pages address and enter a pairing code.

`sales-engine pair` also prints a ready link for each https dashboard in `CORS_ORIGINS`: open it on the device and
the engine address and code are filled in for you.

## Backups

The engine writes a daily SQLite backup into its data volume (`backups/`, newest 14 kept); the System page shows
them and has **Back up now**. They live on the same server: copy them elsewhere for disaster recovery.

## Security notes

* The engine's port is reachable from the server itself only; everything from outside goes through Caddy's HTTPS.
* Pairing codes are short-lived and single use, stored only as a fingerprint, and guessing is cut off: after 5 wrong
  codes from one address (or 1000 from everyone together) within 15 minutes, pairing pauses for new devices;
  devices that are already connected keep working and can still make codes. The engine sees each
  visitor's real address because Caddy passes it on, and it trusts that header only from the private networks
  listed in `TRUSTED_PROXIES` in `deploy/vps/docker-compose.yml`.
* Device keys are stored on the engine only as a fingerprint, too; the engine's event log records when a code was
  made and when a device was connected or revoked, never the codes or keys.
* The master access key (`API_TOKEN` in `/opt/sales-engine/.env`) is created by the installer and never printed. You
  do not need it: pairing codes connect your devices with their own revocable keys. It remains an advanced fallback
  (the field on the connect screen also accepts it) and is what an engine version without pairing needs. Never
  share it; to replace it, change the line in `.env` and run `sudo sales-engine restart` (browsers that used it must
  connect again).

## Limits

- A `*.sslip.io` address works without a domain, but prospects see it in their preview links. A domain of your own
  looks more trustworthy; switch by changing `SITE_ADDRESS` and `PUBLIC_BASE_URL` in `.env` and running
  `sudo sales-engine update`.
- No screenshots of previews in the container (no browser is installed in the image).
- Docker commands without the helper: `docker compose --project-directory /opt/sales-engine/deploy/vps ps` (or
  `logs -f engine`) works as root, because the installer links the settings next to the compose file.
