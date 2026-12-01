"""Export preview sites for private (unlisted) hosting.

Previews are rebuilt with the real base URL so canonical links and JSON-LD are
correct, then written to ``data/deploy/<root>/<token>/``. Each preview is
noindex + robots-disallowed and reachable only through its unguessable token.
"Unlisted" is not access control: put the host behind an access policy (e.g.
Cloudflare Access) if previews must be strictly private.

Upload is a separate, explicit step (``--upload``, see docs/CLOUDFLARE_PAGES.md):

1. ``preview_target`` resolves the Pages project through the Cloudflare API
   (creating a Direct Upload project if it does not exist) *before* anything is
   exported. It refuses a Git-connected project, whose pushes would deploy over the
   previews, and a ``demo_base_url`` whose host that project does not serve.
2. ``upload_cloudflare`` runs ``npx wrangler pages deploy`` with ``--branch`` set to
   the project's production branch. Without it Wrangler infers the branch from the
   current Git checkout, and from any other branch the previews would land on a
   preview alias while every link in outreach pointed at production.
3. ``smoke_check`` fetches one live preview and one unknown path.

Credentials come only from the environment (CLOUDFLARE_API_TOKEN with
Account > Cloudflare Pages > Edit, and CLOUDFLARE_ACCOUNT_ID).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from .. import config
from ..privacy import private_dir
from ..store import Store, now_iso
from . import qa
from .build import write_site
from .content import facts_from_business
from .render import render_site


SHELL_DIR = Path(__file__).resolve().parents[2] / "site-shell"
SHELL_FILES = ("404.html", "_headers", "index.html", "robots.txt")


def write_shell(root: Path) -> None:
    """Copy the repository's site-shell into the export root.

    It is the same shell the Git-connected Pages project serves: a noindex index and
    404 page (a mistyped token gets a real 404, and hosts with directory listing show
    nothing), a disallow-all robots.txt and a ``_headers`` file that sends
    X-Robots-Tag: noindex and Referrer-Policy: no-referrer, so a preview's token URL is
    never passed on to other sites in the Referer header.
    """
    for name in SHELL_FILES:
        src = SHELL_DIR / name
        if not src.is_file():
            raise RuntimeError(f"site-shell/{name} is missing; run from a full repository checkout")
        # LF only: _headers and robots.txt are served exactly as written.
        (root / name).write_bytes(src.read_bytes().replace(b"\r\n", b"\n"))


def demo_base_url() -> str:
    url = (os.environ.get("WSE_DEMO_BASE_URL") or config.settings().get("deploy", {}).get("demo_base_url", "")).strip()
    if not url.startswith("https://") or url.startswith("https://preview.invalid"):
        raise RuntimeError("Set deploy.demo_base_url (https://...) in data/settings.json or WSE_DEMO_BASE_URL")
    if re.search(r"[\s\x00-\x1f\x7f\"'<>\\]", url):
        # urlparse silently drops CR/LF/tab, so such a value would pass host checks and then
        # be written into every canonical link.
        raise RuntimeError("deploy.demo_base_url contains whitespace, control or quote characters")
    return url.rstrip("/") + "/"


def export_demos(store: Store, out_root: Path | None = None) -> dict:
    base = demo_base_url()
    root = private_dir(out_root or config.data_dir() / "deploy" / "previews")
    rows = store.q("""SELECT s.business_id, s.demo_token FROM sites s WHERE s.status='qa_passed'
                      AND s.version=(SELECT MAX(version) FROM sites x WHERE x.business_id=s.business_id)""")
    out = {"exported": 0, "qa_failed": 0, "root": str(root)}
    keep = set()
    for r in rows:
        b = dict(store.one("SELECT * FROM businesses WHERE id=?", (r["business_id"],)))
        facts = facts_from_business(b)
        url = base + r["demo_token"] + "/"
        files = render_site(facts, demo=True, base_url=url)
        if not qa.static_checks(files, facts, base_url=url, demo=True)["passed"]:
            out["qa_failed"] += 1
            continue
        write_site(files, root / r["demo_token"])
        keep.add(r["demo_token"])
        out["exported"] += 1
    for stale in root.iterdir():
        if stale.is_dir() and stale.name not in keep:
            shutil.rmtree(stale)   # withdrawn / suppressed previews are removed from the export
    write_shell(root)
    store.log("deploy", "demos_exported", None, {"count": out["exported"], "at": now_iso()})
    return out


CF_API = "https://api.cloudflare.com/client/v4"
# Pages project names: lowercase letters, digits and dashes, at most 58 characters.
PROJECT_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,56}[a-z0-9])?$")
TOKEN_DIR_RE = re.compile(r"^[A-Za-z0-9_-]{24}$")   # secrets.token_urlsafe(18), see build.py
DEFAULT_PRODUCTION_BRANCH = "main"
UPLOAD_TIMEOUT_S = 900


def _credentials() -> tuple[str, str]:
    """Token and account ID from the environment, stripped and validated.

    Error messages never include the values: a token with a trailing newline (e.g. read
    with PowerShell ``Get-Content -Raw``) would otherwise be echoed in full by http.client.
    """
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    if not (token and account):
        raise RuntimeError("CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID are required for upload")
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
        raise RuntimeError("CLOUDFLARE_API_TOKEN contains whitespace or unexpected characters "
                           "(a line break copied from a file?)")
    if not re.fullmatch(r"[0-9a-f]{32}", account):
        raise RuntimeError("CLOUDFLARE_ACCOUNT_ID must be the 32-character account ID")
    return token, account


def _cf_api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """One Cloudflare API call; returns (HTTP status, parsed JSON body). The token is never logged."""
    token, _ = _credentials()
    req = Request(CF_API + path, method=method, data=None if body is None else json.dumps(body).encode(),
                  headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except URLError as exc:
        raise RuntimeError(f"Cloudflare API unreachable: {exc.reason}") from None
    except (ValueError, http.client.HTTPException, OSError):
        # Messages from these can quote request headers; never let them surface.
        raise RuntimeError(f"Cloudflare API request failed ({method} {path.split('/pages/')[-1]})") from None


def _api_errors(payload: dict) -> str:
    errors = payload.get("errors") or []
    return "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errors if isinstance(e, dict)) or "no detail"


def preview_target(project: str, base_url: str) -> dict:
    """Resolve the Direct Upload project that serves previews, creating it if absent.

    Called before exporting, so a wrong project or base URL fails before any work is done.
    """
    if not PROJECT_RE.fullmatch(project or ""):
        raise ValueError("Pages project names use lowercase letters, digits and dashes (max 58 characters)")
    _, account = _credentials()
    path = f"/accounts/{account}/pages/projects/{quote(project)}"
    status, payload = _cf_api("GET", path)
    created = False
    if status == 404:
        status, payload = _cf_api("POST", f"/accounts/{account}/pages/projects",
                                  {"name": project, "production_branch": DEFAULT_PRODUCTION_BRANCH})
        if status not in (200, 201) or not payload.get("success"):
            raise RuntimeError(f"Could not create Pages project {project!r} (HTTP {status}): {_api_errors(payload)}")
        created = True
    elif status != 200 or not payload.get("success"):
        raise RuntimeError(f"Could not read Pages project {project!r} (HTTP {status}): {_api_errors(payload)}")
    proj = payload.get("result") or {}
    if proj.get("source"):
        raise RuntimeError(
            f"Pages project {project!r} is connected to Git; its pushes would deploy over the previews. "
            "Use a separate Direct Upload project, e.g. --project wse-previews (docs/CLOUDFLARE_PAGES.md).")
    hosts = sorted({h.lower() for h in [proj.get("subdomain"), *(proj.get("domains") or [])] if h})
    parts = urlparse(base_url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port or parts.username or parts.password or parts.query \
            or parts.fragment or parts.path not in ("", "/"):
        raise RuntimeError("deploy.demo_base_url must be https://<host>/ with no port, path, query or fragment: "
                           "Pages serves the uploaded previews at the root of the host")
    if host not in hosts:
        raise RuntimeError(
            f"deploy.demo_base_url host {host!r} is not served by Pages project {project!r} "
            f"(it serves: {', '.join(hosts) or 'nothing yet'}). Set demo_base_url to one of those and re-run.")
    branch = proj.get("production_branch") or DEFAULT_PRODUCTION_BRANCH
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", branch):
        raise RuntimeError(f"Unexpected production branch name on {project!r}")
    return {"project": project, "production_branch": branch, "hosts": hosts, "created": created}


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill a process and its children (npx -> npm -> node wrangler); killing only the
    top process on Windows leaves Wrangler holding the output pipes open."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=60)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            proc.kill()   # at least the direct child, whatever happened above
        except OSError:
            pass


def _run_bounded(cmd: list[str], *, timeout: float, env: dict, cwd: str) -> tuple[int | None, str]:
    """Run with a hard timeout over the whole process tree; output is decoded as UTF-8
    (Wrangler prints emoji, which the Windows cp1252 locale cannot decode).

    On Windows the child stays in the console's process group so Ctrl+C reaches Wrangler
    (taskkill /T needs no separate group). On POSIX it gets its own session so the whole
    group can be killed. Any exception here, KeyboardInterrupt included, kills the tree.
    """
    extra = {} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            env=env, cwd=cwd, **extra)
    try:
        output, _ = proc.communicate(timeout=timeout)
        code: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            output, _ = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            output = b""
        code = None
    except BaseException:
        _kill_tree(proc)
        raise
    return code, (output or b"").decode("utf-8", "replace")


def upload_cloudflare(root: Path, project: str, production_branch: str) -> dict:
    """Deploy the export root to the project's production branch with Wrangler."""
    token, account = _credentials()
    if not PROJECT_RE.fullmatch(project or ""):
        raise ValueError("invalid Pages project name")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise RuntimeError("npx not found: install Node.js 22.12 or later to upload previews")
    root = Path(root).resolve()
    tools = private_dir(config.data_dir().resolve() / "tools")
    env = dict(os.environ, CLOUDFLARE_API_TOKEN=token, CLOUDFLARE_ACCOUNT_ID=account)
    # Keep Wrangler's state out of the upload directory, and use a private npm cache
    # (a damaged global cache fails with EEXIST on Windows).
    env.setdefault("WRANGLER_CACHE_DIR", str(tools / "wrangler-cache"))
    env.setdefault("npm_config_cache", str(tools / "npm-cache"))
    cmd = [npx, "--yes", "wrangler@4", "pages", "deploy", str(root), "--project-name", project,
           "--branch", production_branch, "--commit-dirty=true", "--commit-message", f"wse previews {now_iso()}"]
    code, output = _run_bounded(cmd, timeout=UPLOAD_TIMEOUT_S, env=env, cwd=str(tools))
    for token_dir in (p.name for p in root.iterdir() if p.is_dir()):
        output = output.replace(token_dir, "<token>")   # redact before truncating, so no token is cut in half
    return {"returncode": code, "timed_out": code is None, "branch": production_branch,
            "tail": output[-800:].strip()}


def exported_tokens(root: Path) -> list[str]:
    """Preview token directories in an export root (ignores tool directories such as .wrangler)."""
    return sorted(p.name for p in Path(root).iterdir() if p.is_dir() and TOKEN_DIR_RE.fullmatch(p.name))


def _http_status(url: str) -> tuple[int, str]:
    try:
        with urlopen(Request(url, headers={"User-Agent": "wse-smoke-check"}), timeout=20) as resp:
            return resp.status, resp.read(200_000).decode("utf-8", "replace")
    except HTTPError as exc:
        return exc.code, ""
    except (URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return 0, ""


def smoke_check(root: Path, base_url: str, attempts: int = 4, wait_s: float = 5.0) -> dict:
    """After upload: one exported preview must answer 200 and name its own URL as canonical,
    and an unknown path must answer 404. Reports booleans only, never tokens."""
    tokens = exported_tokens(root)
    out = {"preview_ok": None, "unknown_path_404": None}
    for attempt in range(attempts):
        if tokens:
            url = base_url + tokens[0] + "/"
            status, body = _http_status(url)
            out["preview_ok"] = status == 200 and f'href="{url}"' in body
        out["unknown_path_404"] = _http_status(base_url + "wse-smoke-check-missing/")[0] == 404
        if out["preview_ok"] is not False and out["unknown_path_404"]:
            break
        if attempt + 1 < attempts:
            time.sleep(wait_s)
    return out
