# Cloudflare Pages

There are two different things to host, and they need two separate Pages projects.

| | Git-connected project | Preview project |
|---|---|---|
| Serves | `site-shell/` only: a noindex "Not found" page, a 404 page, a disallow-all `robots.txt` and security headers | The generated preview websites, one per unguessable token: `https://<host>/<token>/` |
| Built from | This public repository | `data/deploy/previews/`, generated from private business data that is never committed |
| Deploys | Automatically on every push | `python -m wse export-demos --upload` (Wrangler Direct Upload) |
| Example | `autonomous-website-sales-engine` | `wse-previews`, or a custom domain |

A Git build can never contain the previews: they come from the operator's private store, and committing them would publish raw business data in a public repository.

## 1. Git-connected project (this repository)

Build settings (Workers & Pages → the project → Settings → Build):

| Setting | Value |
|---|---|
| Framework preset | None |
| Build command | `npm run build` |
| Build output directory | `dist` |
| Root directory | *(empty)* |

`npm run build` runs `scripts/build-pages.mjs`, which copies the four allowlisted files in `site-shell/` to `dist/`. It has no dependencies and needs no network. It fails the deployment if `site-shell/` holds any other file, is missing one, or would allow indexing or load an external resource. `test_pages_build.py` runs the real build in a temporary copy.

The `_headers` rule matters: Cloudflare adds `X-Robots-Tag: noindex` to preview deployments only, not to the production `*.pages.dev` address. With a top-level `404.html`, unknown paths return a real 404 instead of the single-page-app fallback.

Optional tuning:

* Cloudflare installs `requirements.txt` before the build because it detects Python. The build needs no packages; the environment variable `SKIP_DEPENDENCY_INSTALL=1` turns automatic dependency installation off and shortens builds.
* Every pushed branch also gets a preview build by default (Free plan: 500 builds a month). Settings → Build → Branch control → Preview branch → *None* limits builds to `main`.

Every commit gets a **Cloudflare Pages** check on GitHub with a link to its build log.

## 2. Preview project (Direct Upload)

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

The export root is the same `site-shell/`, so previews also get `X-Robots-Tag: noindex`, a disallow-all `robots.txt`, a real 404 for mistyped tokens and `Referrer-Policy: no-referrer`, which keeps a preview's token URL out of the Referer header sent to other sites.

Limits: a preview is about 10 files and 0.1 MB; a deployment may hold 20,000 files (Free plan) of up to 25 MiB each, so roughly 2,000 previews fit in one deployment.

### Privacy

"Unlisted" is not access control: anyone with a link can open that preview, which is intended, because the prospect has to open it. Withdrawn or suppressed previews disappear with the next upload. Older deployments stay reachable through their own hash URLs until Cloudflare deletes them (after 30 days, except the 100 most recent); delete a deployment in the dashboard if a preview must disappear immediately.

To make previews viewable only by you (internal review), protect the preview project's domain with a Cloudflare Zero Trust Access application. The project's built-in *Enable access policy* toggle covers preview deployments only, and previews here are the project's production deployment.

## Why not deploy previews to the Git-connected project?

* Its name would appear in every preview link.
* Pushes to its production branch would deploy the repository's shell over the uploaded previews.
* Its builds run on Cloudflare from public code only; preview data must stay on the operator's machine.
