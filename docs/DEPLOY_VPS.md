# Running the engine on your own server (VPS)

The engine needs one always-on Linux server with Docker. `deploy/vps/` runs it as two containers:

| Container | What it does | Reachable from |
|---|---|---|
| `engine` | API, dashboard, job queue, scheduler (autopilot, follow-ups, sends, daily backups), SQLite database | the server only (`127.0.0.1:8000`) |
| `caddy` | HTTPS for your address, with automatic certificates | the internet (ports 80 and 443) |

The engine is capped at 1.5 GB of memory and 2 CPUs so other services on the server keep their room. Both containers restart automatically after a crash or a reboot.

## Install

On the server, as root, with a hostname that points at the server. Without a domain, use the free
`<ip-with-dashes>.sslip.io` name (for 203.0.113.7: `203-0-113-7.sslip.io`):

```bash
git clone https://github.com/douphealth/autonomous-website-sales-engine.git /opt/sales-engine
SITE_ADDRESS=203-0-113-7.sslip.io \
CORS_ORIGINS=https://<your-project>.pages.dev \
bash /opt/sales-engine/deploy/vps/install.sh
```

The script creates `/opt/sales-engine/.env` (owner-only) with a new access key (`API_TOKEN`), builds the image, starts
both containers and waits until the engine is healthy. It never prints the key. The engine starts in practice mode
(dry run) with approval required and autopilot off.

Then open `https://<SITE_ADDRESS>/` and paste the access key once per device. Everything else (your business
details, email sending, search keys, payments, autopilot, going live) is set in the dashboard.

To use the Cloudflare Pages dashboard instead, set `WSE_API_URL=https://<SITE_ADDRESS>` in the Pages project
(Settings, Variables and secrets, for Production and Preview) and redeploy; its origin must be in `CORS_ORIGINS`.

## Update

```bash
bash /opt/sales-engine/deploy/vps/install.sh
```

It pulls the latest code on the branch (`BRANCH`, default `main`), rebuilds and restarts. `.env` and the data volume
are kept.

## Day-to-day

- Logs: `docker compose --project-directory /opt/sales-engine/deploy/vps logs -f engine` (reads `.env` through the link the installer creates)
- Status: `docker compose --project-directory /opt/sales-engine/deploy/vps ps`
- Backups: the engine writes a daily SQLite backup into its data volume (`backups/`, newest 14 kept); the
  System page shows them and has "Back up now". They live on the same server: copy them elsewhere for
  disaster recovery.

## Limits

- A `*.sslip.io` address works without a domain, but prospects see it in their preview links. A domain of your own
  looks more trustworthy; switch by changing `SITE_ADDRESS` and `PUBLIC_BASE_URL` in `.env` and re-running the script.
- No screenshots of previews in the container (no browser is installed in the image).
