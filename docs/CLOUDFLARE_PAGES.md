# Cloudflare hosting

Cloudflare Pages and Workers serve static files and edge code. They cannot run the campaign app's API, database or job workers: those run on your machine or a VPS (`uvicorn` or Docker Compose, see the README). Three static things can live on Cloudflare, each in its own place:

| | Control-plane UI | Campaign-app previews | Engine previews (legacy) |
|---|---|---|---|
| What | The web UI in `api/static/` (the same files the API serves at `/`) | QA-passed preview sites from the campaign app's database | Preview sites from the evidence engine's private store |
| Where | The **Git-connected Pages project** (this repository) | A **Worker + Workers KV** at `preview.<your-domain>/<slug>/` | A separate **Direct Upload Pages project** |
| Deploys | Automatically on every push | `python scripts/deploy_preview_cf.py` | `python -m wse export-demos --upload --project <name>` |
| Holds business data | No | Yes (one preview per business) | Yes |

A Git build never contains previews or any business data: those come from the operator's private database, and committing them would publish raw business data in a public repository.

## 1. Git-connected project: the control-plane UI

Build settings (Workers & Pages → the project → Settings → Build):

| Setting | Value |
|---|---|
| Framework preset | None |
| Build command | `npm run build` |
| Build output directory | `dist` |
| Root directory | *(empty)* |

Environment variable (Settings → Variables and Secrets, for the Production environment; redeploy after changing it):

| Variable | Value |
|---|---|
| `WSE_API_URL` | The public https address of your engine, for example `https://engine.<your-domain>` (your Cloudflare Tunnel hostname; no path). Optional but recommended. |

With `WSE_API_URL` set, the dashboard already knows where your engine is and only asks for the **access key** (the engine's `API_TOKEN`) the first time you open it on a device. Without it, the dashboard shows a "Your engine isn't connected yet" screen that asks for the engine's address too. That screen is what you see when the engine is not running, not reachable from your browser, or not set up yet: it explains each case, offers the start commands to copy, and its *Test connection* button says exactly what failed (engine unreachable, this site missing from `CORS_ORIGINS`, or a wrong access key). The variable is not a secret: the address ends up in the public `config.json`, never the key.

`npm run build` runs `scripts/build-pages.mjs`. It has no dependencies and needs no network. It copies the UI from `api/static/` to `dist/` (`index.html` at the root, the stylesheet, scripts and icon under `/static/`, the same paths FastAPI serves) and writes `config.json` (`{"api_url": "<WSE_API_URL>"}`, or `""` when the variable is unset or not a valid https origin; served with `Cache-Control: no-cache`), `_headers`, a disallow-all `robots.txt` and a real `404.html`. When the engine serves the dashboard itself (`http://127.0.0.1:8000/`), its own `GET /config.json` answers `{"api_url": ""}` and the dashboard talks to that same origin, with no form at all when the API has no token. It fails closed: a file in `api/static/` outside its allowlist, a missing file or symlink, an external resource, an inline script or style, an HTML-parsing sink in the scripts, or anything that looks like a secret stops the deployment before `dist/` is written. `test_pages_build.py` runs the real build in a temporary copy.

The published UI is code only. It holds no data and no credentials (at most your engine's address, from `WSE_API_URL`): every number it shows comes from your API, and it does nothing until you give it the access key. `_headers` sends `X-Robots-Tag: noindex` (Cloudflare adds it to preview deployments only, not to the production `*.pages.dev` address), `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and a Content-Security-Policy that allows scripts and styles from the UI's own origin only; `connect-src` allows any http(s) address because your API may be on localhost or a tunnel host.

Optional tuning:

* Cloudflare installs `requirements.txt` before the build because it detects Python. The build needs no packages; the environment variable `SKIP_DEPENDENCY_INSTALL=1` turns automatic dependency installation off and shortens builds.
* Every pushed branch also gets a preview build by default (Free plan: 500 builds a month). Settings → Build → Branch control → Preview branch → *None* limits builds to `main`.

Every commit gets a **Cloudflare Pages** check on GitHub with a link to its build log.

### Connecting the hosted UI to your API safely

1. **Set a token.** In the API's `.env`, set `API_TOKEN` to a long random value (`python -c "import secrets; print(secrets.token_urlsafe(32))"`). Every `/api/*` route except `GET /api/health` and the signed webhooks then requires `Authorization: Bearer <API_TOKEN>`; the comparison is constant-time. Without a token the API serves loopback clients only.
2. **Allow the UI's origin.** Set `CORS_ORIGINS=https://<project>.pages.dev` (exact origins, comma-separated, no trailing slash; add your custom domain if the project has one). Other origins get no CORS headers, so browsers refuse to let their pages read the API. Restart the API after changing `.env`.
3. **Make the API reachable from the browser**, in one of two ways:
   * **Same computer**: the UI calls `http://127.0.0.1:8000` directly. Browsers treat loopback addresses as potentially trustworthy ([MDN](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Secure_Contexts)), so an https page may call them, and Chrome 142 and later show a one-time *local network access* permission prompt for the `pages.dev` site ([Chrome's announcement](https://developer.chrome.com/blog/local-network-access)); allow it. For allowed origins the API also answers the older Private Network Access preflight with `Access-Control-Allow-Private-Network: true`. If your browser still blocks the request, use the tunnel below.
   * **Any computer**: publish the API through a [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/) at a hostname such as `https://api.<your-domain>`, and set `PUBLIC_BASE_URL` to the same address so claim, unsubscribe and webhook links work for prospects and providers. Without `API_TOKEN` the API refuses tunneled `/api` requests (403): besides a loopback peer it requires a loopback `Host` header and no proxy forwarding headers. **Never weaken that by rewriting the Host header in the tunnel; set `API_TOKEN`.** [Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) (`trycloudflare.com`) are for testing only.
4. **Preset the address (recommended).** Set `WSE_API_URL` to the engine's public address in the Pages project (see the table above) and redeploy: the dashboard then asks only for the access key.
5. **Connect.** Open the Pages address and enter the access key (and the engine's address, when `WSE_API_URL` is not set). *Remember on this device* is ticked by default: the address and key are then kept in the browser's local storage, so anyone with access to that browser profile can read the key; untick it on a shared computer to keep them only until the tab is closed (session storage). Rotate the key by changing `API_TOKEN` and restarting the API.

Once connected, everything else is managed from the dashboard, with no terminal: business details, email sender, search and payment keys, alerts and the safety switches (Setup, All settings; secrets are encrypted at rest and never shown again), the autopilot, approvals, replies and calls. Only `DATABASE_URL`, `REDIS_URL`, `API_TOKEN`, `CORS_ORIGINS` and `SECRET_KEY` stay in the engine's `.env`, because a wrong value could lock you out of the dashboard.

What stays public on the API even with a token, because prospects and providers must reach it: the UI itself (`/`, `/static/*`), previews (`/preview/{slug}/`), claim pages (`/claim/{slug}`), unsubscribe links (`/u/{token}`), `GET /api/health`, and the webhooks `POST /api/webhooks/reply` and `POST /api/webhooks/stripe`, which verify their own signatures (`REPLY_WEBHOOK_SECRET`, `STRIPE_WEBHOOK_SECRET`). If you add Cloudflare Access in front of the API hostname, exclude those paths, or prospects will hit a login page.

## 2. Campaign-app previews: Worker + KV

`scripts/deploy_preview_cf.py` exports the latest QA-passed preview of every lead that is not disqualified or suppressed to a Workers KV namespace and serves them with the Worker in `cf-worker/worker.js`: `https://preview.<your-domain>/<slug>/`, noindex, a strict Content-Security-Policy (inline styles and `data:` images only, no scripts), `Referrer-Policy: no-referrer`, and a 404 for anything else.

1. **Before building previews**, set `PREVIEW_BASE_URL=https://preview.<your-domain>/` and `PUBLIC_BASE_URL` to the API's public https address: the claim bar links to `PUBLIC_BASE_URL/claim/<slug>`, which records the click and redirects to Stripe or your booking page, so the API must be reachable (see the tunnel above) even when the previews are on the edge. Pages keep the URLs they were built with; rebuild older ones from the lead page in the UI (`POST /api/leads/{id}/rebuild-preview`). The export refuses pages whose canonical or claim link would not work on the public host, and lists how many and why.
2. Create an API token (My Profile → API Tokens → Create Token → *Create Custom Token*) with **Account · Workers Scripts · Edit** and **Account · Workers KV Storage · Edit**, plus **Zone · Workers Routes · Edit** on the zone for a custom hostname ([permission reference](https://developers.cloudflare.com/fundamentals/api/reference/permissions/)). Set `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` in `.env`.
3. See the plan without sending anything (this is also what every run does while `DRY_RUN=true`):
   ```bash
   python scripts/deploy_preview_cf.py --dry-run
   ```
4. Publish with `DRY_RUN=false`: run the same script without `--dry-run`, with `--hostname preview.<your-domain> --zone-name <your-domain>` (or `--workers-dev` for the `workers.dev` address). Stale keys are pruned, so withdrawn or suppressed previews disappear with the next run; `--skip-blocked` leaves out previews that would be broken instead of refusing the run.

Output is aggregate counts only; slugs are derived from business names and are never printed. The live publish needs your Cloudflare account and was not run while writing this guide; the dry run was.

## 3. Engine previews: Direct Upload project (legacy engine)

Use a separate project with a neutral name of your own choosing: the name is part of every preview link a prospect receives, so `autonomous-website-sales-engine.pages.dev` would tell them the outreach is automated. A custom domain you own (for example `previews.your-studio.example`) is better still. The examples below use `<project>`.

1. Create an API token: My Profile → API Tokens → Create Token → *Create Custom Token*, permission **Account · Cloudflare Pages · Edit**, limited to your account. Copy your Account ID from the dashboard (Account home, or the 32-character ID in the dashboard URL).
2. Choose the preview address **before exporting**, because canonical links and structured data are written into every page. It must be the bare host, with no path or port, because Pages serves the upload at the root. In `data/settings.json` (never committed):
   ```json
   {"deploy": {"demo_base_url": "https://<project>.pages.dev/"}}
   ```
   Pages subdomains are global: if `<project>.pages.dev` belongs to someone else, Cloudflare gives your project a suffixed one, and the first upload stops and names the host to use instead.
3. Export and upload (Node.js 22.12 or later is needed for `npx wrangler@4`):
   ```bash
   export CLOUDFLARE_API_TOKEN=…        # PowerShell: $env:CLOUDFLARE_API_TOKEN = "…"
   export CLOUDFLARE_ACCOUNT_ID=…
   python -m wse export-demos --upload --project <project>
   ```

What the upload does, in order:

1. Looks the project up through the Cloudflare API and creates it as a Direct Upload project (production branch `main`) if it does not exist. This happens **before** exporting, so mistakes fail fast.
2. Refuses a Git-connected project: pushes to its production branch would deploy over the previews.
3. Refuses a `demo_base_url` that is not a bare `https://` host served by the project (its `pages.dev` subdomain or one of its custom domains). The error lists the hosts the project does serve.
4. Exports every current QA-passed preview (withdrawn or suppressed ones are removed) and deploys with `wrangler pages deploy --branch <production branch>`. Without `--branch`, Wrangler takes the branch from the current Git checkout, so running from any other branch would create a preview deployment on a branch alias while every outreach link pointed at production. Wrangler runs outside the export directory and keeps its cache under `data/tools/`, with a 15-minute limit that stops its whole process tree.
5. Smoke-checks the live site: one preview must answer 200 with its own canonical URL, and an unknown path must answer 404. The result is printed and logged as booleans only; preview tokens are also removed from Wrangler's printed output.

Live outreach only links to previews that were in the **latest** upload, and only if that upload passed the smoke check (a real preview answered with its own canonical URL). If the latest upload failed or was interrupted, a draft points at a different host, or its preview was built after the upload, live sends of those drafts stop until the next verified upload. Re-draft after changing `demo_base_url`.

The engine's export root is `site-shell/`, so its previews get `X-Robots-Tag: noindex`, a disallow-all `robots.txt`, a real 404 for mistyped tokens and `Referrer-Policy: no-referrer`, which keeps a preview's token URL out of the Referer header sent to other sites.

Limits: a preview is about 10 files and 0.1 MB; a deployment may hold 20,000 files (Free plan) of up to 25 MiB each, so roughly 2,000 previews fit in one deployment.

### Privacy

"Unlisted" is not access control: anyone with a link can open that preview, which is intended, because the prospect has to open it. Withdrawn or suppressed previews disappear with the next upload. Older deployments stay reachable through their own hash URLs until Cloudflare deletes them (after 30 days, except the 100 most recent); delete a deployment in the dashboard if a preview must disappear immediately.

To make previews viewable only by you (internal review), protect the preview project's domain with a Cloudflare Zero Trust Access application. The project's built-in *Enable access policy* toggle covers preview deployments only, and previews here are the project's production deployment.

## Why not deploy previews to the Git-connected project?

* Its name would appear in every preview link.
* Pushes to its production branch would deploy the repository's UI over the uploaded previews.
* Its builds run on Cloudflare from public code only; preview data must stay on the operator's machine.
