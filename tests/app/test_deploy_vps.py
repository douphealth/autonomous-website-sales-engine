"""Single-server deployment files (deploy/vps): safe defaults that must not regress."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

REPO = Path(__file__).resolve().parents[2]
VPS = REPO / "deploy" / "vps"
HELPER = VPS / "sales-engine"


def compose() -> dict[str, Any]:
    data = yaml.safe_load((VPS / "docker-compose.yml").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_engine_is_private_capped_and_needs_an_access_key() -> None:
    engine = compose()["services"]["engine"]
    # Only Caddy faces the internet; the engine port is bound to the host's loopback interface.
    assert engine["ports"] == ["127.0.0.1:8000:8000"]
    assert engine["environment"]["API_TOKEN"].startswith("${API_TOKEN:?")
    assert "REDIS_URL" not in engine["environment"] and "DATABASE_URL" not in engine["environment"]
    assert engine["mem_limit"] == "1536m" and float(engine["cpus"]) <= 2
    assert engine["cap_drop"] == ["ALL"] and "no-new-privileges:true" in engine["security_opt"]
    assert engine["restart"] == "unless-stopped"
    assert engine["logging"]["options"]["max-size"]


def test_engine_trusts_forwarded_addresses_only_from_private_networks() -> None:
    # Caddy (compose network) and the host loopback are the only peers; Caddy replaces any client-sent
    # X-Forwarded-For, so per-client limits (the pairing lockout) see the real client, not one shared bucket.
    engine = compose()["services"]["engine"]
    assert engine["environment"]["TRUSTED_PROXIES"] == "127.0.0.1/32,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
    assert engine["ports"] == ["127.0.0.1:8000:8000"]
    # Handled in the app (TRUSTED_PROXIES), not by uvicorn flags that would also rewrite the peer for auth.
    command = " ".join(engine["command"])
    assert "--proxy-headers" not in command and "--forwarded-allow-ips" not in command


def test_caddy_terminates_https_for_the_configured_address() -> None:
    services = compose()["services"]
    caddy = services["caddy"]
    assert re.fullmatch(r"caddy:\d+\.\d+\.\d+-alpine", caddy["image"])
    assert sorted(caddy["ports"]) == ["443:443", "443:443/udp", "80:80"]
    assert caddy["environment"]["SITE_ADDRESS"].startswith("${SITE_ADDRESS:?")
    caddyfile = (VPS / "Caddyfile").read_text(encoding="utf-8")
    assert "{$SITE_ADDRESS} {" in caddyfile and "reverse_proxy engine:8000" in caddyfile
    assert set(services) == {"engine", "caddy"}


def test_install_script_never_prints_or_replaces_the_access_key() -> None:
    script = (VPS / "install.sh").read_text(encoding="utf-8")
    assert "\r" not in script, "install.sh must keep LF line endings"
    assert script.startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in script
    # The update rewrites this file while it runs: everything lives in main(), read in full before it starts,
    # and the script re-runs itself after the update so the new version does the rest.
    assert script.rstrip().endswith('main "$@"') and "\nmain() {\n" in script
    assert 'exec bash "$APP_DIR/deploy/vps/install.sh"' in script and "WSE_INSTALL_UPDATED=1" in script
    assert 'if [ ! -f "$ENV_FILE" ]; then' in script  # existing secrets are kept
    assert "umask 077" in script and 'chmod 600 "$ENV_FILE"' in script
    # The documented status and log commands need the settings next to the compose file.
    assert 'ln -sfn ../../.env "$APP_DIR/deploy/vps/.env"' in script
    assert "DRY_RUN=true" in script and "REQUIRE_APPROVAL=true" in script
    # The key is generated straight into the owner-only .env and never read back for display.
    assert 'echo "API_TOKEN=$(openssl rand -hex 32)"' in script
    assert 'cat "$ENV_FILE"' not in script and "s/^API_TOKEN=" not in script
    assert not re.search(r"(sk_live_|whsec_|AKIA)[0-9A-Za-z]{8,}", script)


def test_install_script_installs_the_helper_and_prints_a_pairing_code_not_the_key() -> None:
    script = (VPS / "install.sh").read_text(encoding="utf-8")
    assert 'install -m 755 "$APP_DIR/deploy/vps/sales-engine" /usr/local/bin/sales-engine\n' in script
    # Installed after the re-run, so every run (first install and update) refreshes it from the new code.
    assert script.index("WSE_INSTALL_UPDATED=1") < script.index("/usr/local/bin/sales-engine\n")
    # A fresh 30-minute code at the end; a failure must not fail the install (status captured, set -e safe).
    assert 'APP_DIR="$APP_DIR" /usr/local/bin/sales-engine pair 30 || pair_status=$?' in script
    assert "Run \\`sudo sales-engine pair\\` any time to connect another device." in script
    assert "Access key:  the API_TOKEN line" not in script and "paste it into the dashboard" not in script
    # The access key is mentioned only for an engine image without the pair command (helper exit status 3).
    fallback = script[script.index('case "$pair_status" in'):script.index("esac", script.index('case "$pair_status"'))]
    three = fallback[fallback.index("\n    3)"):fallback.index("\n    *)")]
    assert "Advanced fallback" in three and "API_TOKEN" in three
    assert "API_TOKEN" not in fallback.replace(three, "")
    # sudo on RHEL-family servers does not search /usr/local/bin: a guarded, best-effort link in /usr/bin.
    assert ('if [ ! -e /usr/bin/sales-engine ] || [ "$(readlink /usr/bin/sales-engine 2>/dev/null)" = '
            "/usr/local/bin/sales-engine ]; then\n    ln -sfn /usr/local/bin/sales-engine /usr/bin/sales-engine "
            "2>/dev/null || true\n  fi\n") in script
    assert script.index("WSE_INSTALL_UPDATED=1") < script.index("ln -sfn /usr/local/bin/sales-engine")


def test_install_script_keeps_the_servers_branch_on_update() -> None:
    script = (VPS / "install.sh").read_text(encoding="utf-8")
    assert 'local BRANCH="${BRANCH:-}"' in script and 'BRANCH="${BRANCH:-main}"' not in script.split("\nmain() {")[0]
    assert 'BRANCH="$(git -C "$APP_DIR" symbolic-ref --short -q HEAD 2>/dev/null || true)"' in script
    assert 'ls-remote --quiet --exit-code --heads origin "refs/heads/$BRANCH"' in script
    # Checked before anything changes: the fetch, then the migration check, then checkout and reset.
    order = ["ls-remote", "fetch --quiet origin", "comm -23", "checkout --quiet", "reset --quiet --hard"]
    assert [script.index(part) for part in order] == sorted(script.index(part) for part in order)


def test_helper_is_a_safe_bash_script() -> None:
    script = HELPER.read_text(encoding="utf-8")
    assert "\r" not in script, "sales-engine must keep LF line endings"
    assert script.startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in script
    assert 'APP_DIR="${APP_DIR:-/opt/sales-engine}"' in script
    assert 'docker compose --project-directory "$APP_DIR/deploy/vps"' in script
    assert 'exec -T engine python -m wse.app.cli pair --minutes "$minutes"' in script
    assert 'exec bash "$APP_DIR/deploy/vps/install.sh"' in script
    for command in ("pair)", "status)", "logs)", "update)", "restart)", "restore)", "help | -h | --help)"):
        assert command in script
    # It reads only SITE_ADDRESS from the private settings file, never the key.
    code = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    assert not any("API_TOKEN" in line for line in code) and 'cat "$ENV_FILE"' not in script
    for line in script.splitlines():
        if '"$ENV_FILE"' in line and "sed" in line:
            assert "s/^SITE_ADDRESS=//p" in line


def test_install_script_and_helper_parse() -> None:
    bash = shutil.which("bash")
    if bash is None or subprocess.run([bash, "-c", "true"], capture_output=True).returncode != 0:
        pytest.skip("no working bash")
    for path in (VPS / "install.sh", HELPER):
        script = path.read_text(encoding="utf-8")
        subprocess.run([bash, "-n"], input=script, text=True, check=True)


# ------------------------------------------------------------------------------------- the helper, with stubs
def _stub_bash() -> str:
    """A bash whose PATH lookups see stubs in a temporary folder (Linux, macOS, Git Bash; not the WSL launcher)."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    try:
        result = subprocess.run([bash, "-c", "uname -s"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("no working bash")
    kernel = result.stdout.strip()
    if result.returncode != 0 or (sys.platform == "win32" and not kernel.startswith(("MINGW", "MSYS", "CYGWIN"))):
        pytest.skip("this bash cannot run the stubbed helper")
    return bash


# Records every docker call; answers like a server whose engine container is running a pairing-capable image.
# STUB_PAIR_HELP/STUB_PAIR_ERR: the status and stderr of the probe for the pair command; STUB_PAIR_FAIL: the pair
# command itself fails (a database problem, say).
DOCKER_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_LOG"
case "$*" in
  info) exit 0 ;;
  *" ps --status running --services") [ -n "${STUB_ENGINE_DOWN:-}" ] || echo engine ;;
  *" ps") echo "NAME STATUS" ;;
  *"wse.app.cli pair --help")
    [ "${STUB_PAIR_HELP:-0}" = 0 ] || { printf '%s\\n' "${STUB_PAIR_ERR:-}" >&2; exit "$STUB_PAIR_HELP"; } ;;
  *"wse.app.cli pair --minutes "*)
    [ -z "${STUB_PAIR_FAIL:-}" ] || { echo "error: could not create a pairing code" >&2; exit 1; }
    echo "Pairing code: TEST-CODE (valid ${*: -1} minutes, works once)" ;;
  *"wse.app.backups restore "*)
    [ -z "${STUB_RESTORE_FAIL:-}" ] || { echo "Restore refused: the integrity check failed"; exit 1; } ;;
  *"wse.app.backup_crypto export -")
    [ -z "${STUB_EXPORT_FAIL:-}" ] || { echo "Refused: disk full" >&2; exit 1; }
    [ -n "${BACKUP_PASSPHRASE:-}" ] || { echo "no passphrase in the environment" >&2; exit 3; }
    printf 'WSEBK1-encrypted-bytes' ;;
  *"wse.app.cli domain-book --url")
    [ -z "${STUB_NO_BOOK:-}" ] || { echo "invalid choice: 'domain-book'" >&2; exit 2; }
    echo "https://data.example.test/vertices.txt.gz" ;;
  *"wse.app.cli domain-book --source -")
    [ "$(cat)" = "stub-domain-list" ] || { echo "error: the domain list is incomplete" >&2; exit 1; }
    echo '{"domains": 3}' ;;
esac
"""
FAKE_KEY = "feedface" * 8
# sudo: records the call and runs the command as root (STUB_UID=0), with SUDO_USER set like the real one.
SUDO_STUB = """#!/usr/bin/env bash
printf 'sudo %s\\n' "$*" >> "$STUB_LOG"
export STUB_UID=0 SUDO_USER=stub
exec env "$@"
"""
STUBS = {"docker": DOCKER_STUB, "id": '#!/usr/bin/env bash\necho "$STUB_UID"\n',
         "curl": "#!/usr/bin/env bash\n"
                 "case \"$*\" in '-fL https://data.example.test/vertices.txt.gz') "
                 "[ -n \"${STUB_OFFLINE:-}\" ] || { printf stub-domain-list; exit 0; } ;; esac\n"
                 "[ -z \"${STUB_HEALTHY:-}\" ] || { echo '{\"ok\":true}'; exit 0; }\nexit 7\n",
         "openssl": f"#!/usr/bin/env bash\necho {FAKE_KEY}\n", "sleep": "#!/usr/bin/env bash\nexit 0\n",
         "sudo": SUDO_STUB}
OLD_ENGINE_ERROR = ("usage: cli.py [-h] {campaign,status,professions} ...\ncli.py: error: argument command: "
                    "invalid choice: 'pair' (choose from 'campaign', 'status', 'professions')")


def make_stubs(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        for name, body in STUBS.items():
            stub = bin_dir / name
            stub.write_bytes(body.encode("ascii"))
            stub.chmod(0o755)
    return bin_dir


def stubbed(bash: str, script: Path, *args: str) -> list[str]:
    """The command that runs ``script`` with the stubs first on PATH. They are added inside bash: Git for Windows'
    bin/bash.exe is a launcher that puts its own /usr/bin (the real id and sudo) ahead of the PATH it is given."""
    setup = 'PATH="$(cd "$STUB_BIN" && pwd):$PATH"; umask "${STUB_UMASK:-$(umask)}"; exec bash "$@"'
    return [bash, "-c", setup, "bash", script.as_posix(), *args]


def run_helper(tmp_path: Path, *args: str, uid: str = "0", **extra: str) -> subprocess.CompletedProcess[str]:
    bash = _stub_bash()
    app = tmp_path / "app"
    bin_dir = make_stubs(tmp_path)
    if not app.exists():
        (app / "deploy" / "vps").mkdir(parents=True)
        # A stand-in settings file: the helper may read SITE_ADDRESS from it and nothing else.
        (app / ".env").write_bytes(b"API_TOKEN=stub-token-never-shown\nSITE_ADDRESS=engine.example.test\n")
    env = {**_clean_environ(), "STUB_BIN": bin_dir.as_posix(),
           "APP_DIR": app.as_posix(), "STUB_LOG": (tmp_path / "docker.log").as_posix(), "STUB_UID": uid, **extra}
    return subprocess.run(stubbed(bash, HELPER, *args), capture_output=True, text=True, env=env, timeout=60)


def _clean_environ() -> dict[str, str]:
    """os.environ without the variables the scripts read, so a developer's shell cannot change the outcome."""
    skip = {"BRANCH", "APP_DIR", "REPO_URL", "SITE_ADDRESS", "CORS_ORIGINS", "WSE_INSTALL_UPDATED", "SUDO_USER"}
    return {key: value for key, value in os.environ.items() if key.upper() not in skip}


def docker_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "docker.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_helper_pair_runs_the_cli_in_the_engine_container(tmp_path: Path) -> None:
    result = run_helper(tmp_path, "pair", "30")
    assert result.returncode == 0, result.stderr
    assert "Pairing code: TEST-CODE (valid 30 minutes" in result.stdout
    app = (tmp_path / "app").as_posix()
    expected = (f"compose --project-directory {app}/deploy/vps -f {app}/deploy/vps/docker-compose.yml "
                f"--env-file {app}/.env exec -T engine python -m wse.app.cli pair --minutes 30")
    assert expected in docker_calls(tmp_path)
    assert "stub-token" not in result.stdout + result.stderr


def test_helper_pair_defaults_to_15_minutes_and_refuses_bad_values(tmp_path: Path) -> None:
    assert run_helper(tmp_path, "pair").returncode == 0
    assert docker_calls(tmp_path)[-1].endswith("wse.app.cli pair --minutes 15")
    assert run_helper(tmp_path, "pair", "08").returncode == 0  # not read as octal
    assert docker_calls(tmp_path)[-1].endswith("wse.app.cli pair --minutes 8")
    for bad in ("0", "61", "999", "abc", "-5", "1.5", " 7"):
        (tmp_path / "docker.log").unlink(missing_ok=True)
        result = run_helper(tmp_path, "pair", bad)
        assert result.returncode == 2, bad
        assert "from 1 to 60" in result.stderr
        assert docker_calls(tmp_path) == []


def test_helper_explains_old_engines_and_stopped_engines(tmp_path: Path) -> None:
    result = run_helper(tmp_path, "pair", STUB_PAIR_HELP="2", STUB_PAIR_ERR=OLD_ENGINE_ERROR)
    assert result.returncode == 3 and "sudo sales-engine update" in result.stderr
    assert not any("--minutes" in call for call in docker_calls(tmp_path))

    result = run_helper(tmp_path, "pair", STUB_ENGINE_DOWN="1")
    assert result.returncode == 1 and "not running" in result.stderr


def test_helper_reports_passing_pairing_trouble_as_such_not_as_an_old_engine(tmp_path: Path) -> None:
    # Exit status 3 means only "this image has no pair command": install.sh points to the access key only then.
    for status, error in (("1", "Error response from daemon: container abc is restarting, wait until it is running"),
                          ("2", "unexpected error"), ("126", "")):
        (tmp_path / "docker.log").unlink(missing_ok=True)
        result = run_helper(tmp_path, "pair", STUB_PAIR_HELP=status, STUB_PAIR_ERR=error)
        assert result.returncode == 1, (status, result.stderr)
        assert "try again in a minute" in result.stderr.lower() and "sudo sales-engine logs" in result.stderr
        assert "update" not in result.stderr
        assert not any("--minutes" in call for call in docker_calls(tmp_path))

    result = run_helper(tmp_path, "pair", STUB_PAIR_FAIL="1")  # the pair command itself failed (database trouble)
    assert result.returncode == 1 and "sudo sales-engine logs" in result.stderr
    assert "stub-token" not in result.stdout + result.stderr


def test_helper_asks_sudo_itself_by_its_own_path(tmp_path: Path) -> None:
    # Not root: it re-runs itself through sudo by its absolute path, so sudo's secure_path (RHEL, Rocky, Alma: no
    # /usr/local/bin) does not matter, and a non-default APP_DIR is passed on.
    result = run_helper(tmp_path, "pair", "30", uid="1000")
    assert result.returncode == 0, result.stderr
    assert "Pairing code: TEST-CODE (valid 30 minutes" in result.stdout
    sudo = [call for call in docker_calls(tmp_path) if call.startswith("sudo ")]
    assert len(sudo) == 1, docker_calls(tmp_path)
    assert f"APP_DIR={(tmp_path / 'app').as_posix()} " in sudo[0]
    assert sudo[0].endswith("/deploy/vps/sales-engine pair 30")
    assert re.search(r" (/|[A-Za-z]:/)\S*deploy/vps/sales-engine pair 30$", sudo[0]), sudo[0]

    # sudo drops BRANCH from the environment: the branch travels as an argument instead.
    (tmp_path / "docker.log").unlink(missing_ok=True)
    run_helper(tmp_path, "update", uid="1000", BRANCH="main")
    sudo = [call for call in docker_calls(tmp_path) if call.startswith("sudo ")]
    assert len(sudo) == 1 and sudo[0].endswith("/deploy/vps/sales-engine update main"), docker_calls(tmp_path)

    # Already run through sudo but still not root (a sudo rule for another user): explain, never loop.
    (tmp_path / "docker.log").unlink(missing_ok=True)
    result = run_helper(tmp_path, "pair", uid="1000", SUDO_USER="someone")
    assert result.returncode == 1 and "administrator" in result.stderr
    assert docker_calls(tmp_path) == []

    # Bad input is refused before sudo is asked.
    (tmp_path / "docker.log").unlink(missing_ok=True)
    assert run_helper(tmp_path, "pair", "99", uid="1000").returncode == 2
    assert run_helper(tmp_path, "update", "-x", uid="1000").returncode == 2
    assert docker_calls(tmp_path) == []


def test_helper_status_help_and_unknown_commands(tmp_path: Path) -> None:
    result = run_helper(tmp_path, "status")
    assert result.returncode == 0, result.stderr
    assert "Dashboard: https://engine.example.test/" in result.stdout
    assert "stub-token" not in result.stdout + result.stderr

    (tmp_path / "docker.log").unlink(missing_ok=True)
    result = run_helper(tmp_path, "help", uid="1000")  # help needs no rights and touches nothing
    assert result.returncode == 0
    for command in ("pair [minutes]", "status", "logs", "update", "restart"):
        assert command in result.stdout
    assert docker_calls(tmp_path) == []

    result = run_helper(tmp_path, "explode")
    assert result.returncode == 2 and "unknown command" in result.stderr
    assert run_helper(tmp_path, "logs", "postgres").returncode == 2
    assert run_helper(tmp_path, "pair", "5", "6").returncode == 2
    for bad in ("a", "b"), ("x;reboot",), ("--upload-pack=x",), ("a b",):
        assert run_helper(tmp_path, "update", *bad).returncode == 2, bad
    assert not any(call.startswith(("sudo", "compose")) or "install.sh" in call for call in docker_calls(tmp_path))


# ------------------------------------------------------------------------------------- install.sh, end to end
class Server:
    """The real install.sh and helper on a throwaway server: an origin repository in a temporary folder, real git,
    stubbed docker, id, curl, openssl, sudo and sleep, and /usr/local/bin and /usr/bin inside the temporary folder."""

    def __init__(self, tmp_path: Path) -> None:
        self.bash = _stub_bash()
        if shutil.which("git") is None:
            pytest.skip("no git")
        if " " in tmp_path.as_posix():
            pytest.skip("the patched install.sh needs a temporary folder without spaces")
        self.tmp = tmp_path
        self.root = tmp_path / "root"
        (self.root / "usr" / "bin").mkdir(parents=True)
        self.origin = tmp_path / "origin"
        self.app = tmp_path / "app"
        gitconfig = tmp_path / "gitconfig"
        gitconfig.write_bytes(b"")
        bin_dir = make_stubs(tmp_path)
        # No system or user git configuration (core.autocrlf would turn the scripts' LF into CRLF on Windows).
        self.env = {**_clean_environ(), "STUB_BIN": bin_dir.as_posix(),
                    "STUB_LOG": (tmp_path / "docker.log").as_posix(), "STUB_UID": "0", "STUB_HEALTHY": "1",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": gitconfig.as_posix(),
                    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
                    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
                    "APP_DIR": self.app.as_posix(), "REPO_URL": self.origin.as_posix()}
        install = (VPS / "install.sh").read_text(encoding="utf-8")
        install = install.replace("/usr/local/bin", f"{self.root.as_posix()}/usr/local/bin")
        install = install.replace("/usr/bin/sales-engine", f"{self.root.as_posix()}/usr/bin/sales-engine")
        files = {"deploy/vps/install.sh": install, "deploy/vps/sales-engine": HELPER.read_text(encoding="utf-8"),
                 "deploy/vps/Caddyfile": "{$SITE_ADDRESS} {\n}\n", "deploy/vps/docker-compose.yml": "services: {}\n",
                 "wse/app/migrations/versions/__init__.py": "",
                 "wse/app/migrations/versions/v0001_initial.py": 'revision = "0001"\n',
                 "wse/app/migrations/versions/v0002_more.py": 'revision = "0002"\n'}
        for path, text in files.items():
            (self.origin / path).parent.mkdir(parents=True, exist_ok=True)
            (self.origin / path).write_bytes(text.encode("utf-8"))
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run(["git", *args], cwd=cwd or self.origin, env=self.env, capture_output=True, text=True,
                                timeout=60)
        assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr}"
        return result.stdout.strip()

    def commit(self, branch: str, path: str, text: str) -> str:
        """A new commit on ``branch`` in the origin repository (made from main when new); returns its hash."""
        exists = self.git("branch", "--list", branch) != ""
        self.git("checkout", "-q", *([branch] if exists else ["-b", branch, "main"]))
        (self.origin / path).parent.mkdir(parents=True, exist_ok=True)
        (self.origin / path).write_bytes(text.encode("utf-8"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", f"change {path}")
        commit = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        return commit

    def tip(self, branch: str) -> str:
        return self.git("rev-parse", branch)

    def checkout(self) -> tuple[str, str]:
        """The server's branch and commit."""
        return self.git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.app), self.git("rev-parse", "HEAD", cwd=self.app)

    def _run(self, script: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(stubbed(self.bash, script, *args), capture_output=True, text=True,
                                env={**self.env, **extra}, timeout=300)
        assert FAKE_KEY not in result.stdout + result.stderr, "the access key must never be printed"
        return result

    def install(self, **extra: str) -> subprocess.CompletedProcess[str]:
        """First install: the installer from the origin repository, which clones the code into APP_DIR."""
        return self._run(self.origin / "deploy" / "vps" / "install.sh", **extra)

    def rerun(self, **extra: str) -> subprocess.CompletedProcess[str]:
        """`bash /opt/sales-engine/deploy/vps/install.sh`: the installed copy, as the docs show for updates."""
        return self._run(self.app / "deploy" / "vps" / "install.sh", **extra)

    def helper(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        """The installed `sales-engine` command; like `sudo sales-engine ...`, without BRANCH in the environment."""
        return self._run(self.root / "usr" / "local" / "bin" / "sales-engine", *args, **extra)


def _out(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def test_update_stays_on_the_branch_the_server_was_installed_from(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.commit("next", "wse/app/migrations/versions/v0003_devices.py", 'revision = "0003"\n')
    result = server.install(BRANCH="next", SITE_ADDRESS="engine.example.test")
    assert result.returncode == 0, _out(result)
    assert "fatal" not in _out(result)  # no stray git error while APP_DIR does not exist yet
    assert server.checkout() == ("next", server.tip("next"))

    # `sudo sales-engine update` (sudo drops BRANCH): the newest code of the same branch, never back to main.
    newer = server.commit("next", "NEWS.md", "newer\n")
    result = server.helper("update")
    assert result.returncode == 0, _out(result)
    assert server.checkout() == ("next", newer)
    assert "(next)" in result.stdout and "sudo sales-engine update main" in result.stdout
    assert "fatal" not in _out(result)

    # `bash /opt/sales-engine/deploy/vps/install.sh` does the same.
    newest = server.commit("next", "NEWS.md", "newest\n")
    result = server.rerun()
    assert result.returncode == 0, _out(result)
    assert server.checkout() == ("next", newest)


@pytest.mark.skipif(os.name == "nt", reason="NTFS has no POSIX permission bits")
def test_a_private_umask_leaves_the_code_readable_for_the_engine_and_the_settings_private(tmp_path: Path) -> None:
    server = Server(tmp_path)

    def assert_readable() -> None:
        for name in server.git("ls-files", cwd=server.app).splitlines():
            path = server.app / name
            assert path.stat().st_mode & 0o044 == 0o044, f"{name} is not readable for the engine"
            assert path.parent.stat().st_mode & 0o055 == 0o055, f"the folder of {name} is closed to the engine"
        assert (server.app / ".env").stat().st_mode & 0o777 == 0o600

    result = server.install(SITE_ADDRESS="engine.example.test", STUB_UMASK="077")
    assert result.returncode == 0, _out(result)
    assert_readable()

    assert (server.app / ".git").stat().st_mode & 0o777 == 0o700  # the clone address may hold a token

    server.commit("main", "wse/app/settings.py", "CHANGED = True\n")
    result = server.rerun(STUB_UMASK="077")
    assert result.returncode == 0, _out(result)
    assert (server.app / "wse" / "app" / "settings.py").is_file()
    assert_readable()


def test_the_image_makes_the_code_readable_whatever_the_checkouts_file_modes() -> None:
    lines = (REPO / "Dockerfile").read_text(encoding="utf-8").splitlines()
    readable = lines.index("RUN chmod -R a+rX /app")  # read access only, never write
    copies = [i for i, line in enumerate(lines) if line.startswith(("COPY ", "ADD "))]
    assert max(copies) < readable < lines.index("USER wse:wse")


def test_update_refuses_code_that_lacks_the_servers_database_changes(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.commit("next", "wse/app/migrations/versions/v0003_devices.py", 'revision = "0003"\n')
    assert server.install(BRANCH="next", SITE_ADDRESS="engine.example.test").returncode == 0
    before = server.checkout()
    # main has no migration 0003: the engine would not start on the newer database, so nothing changes.
    for result in (server.helper("update", "main"), server.helper("update", BRANCH="main")):
        assert result.returncode != 0, _out(result)
        assert "v0003_devices.py" in result.stderr and "Nothing was changed" in result.stderr
        assert server.checkout() == before

    # Once main has the change (the branch was merged), switching works.
    server.git("merge", "-q", "--ff-only", "next")
    result = server.helper("update", "main")
    assert result.returncode == 0, _out(result)
    assert server.checkout() == ("main", server.tip("main"))


def test_update_goes_back_to_main_when_the_branch_is_gone_but_never_on_a_network_error(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.commit("next", "wse/app/migrations/versions/v0003_devices.py", 'revision = "0003"\n')
    assert server.install(BRANCH="next", SITE_ADDRESS="engine.example.test").returncode == 0

    # Merged and deleted on GitHub: the plain update notices, says so, and follows main from then on.
    server.git("merge", "-q", "--ff-only", "next")
    server.git("branch", "-q", "-D", "next")
    result = server.helper("update")
    assert result.returncode == 0, _out(result)
    assert "next no longer exists" in result.stdout
    assert server.checkout() == ("main", server.tip("main"))

    # A branch asked for by name that does not exist: a plain error, nothing changed.
    result = server.helper("update", "nope")
    assert result.returncode != 0 and "nope" in result.stderr and "Nothing was changed" in result.stderr
    assert server.checkout() == ("main", server.tip("main"))

    # The repository cannot be reached: an error, never a silent switch to main.
    server.commit("other", "NEWS.md", "other\n")
    assert server.helper("update", "other").returncode == 0
    server.git("remote", "set-url", "origin", (tmp_path / "unreachable").as_posix(), cwd=server.app)
    result = server.helper("update")
    assert result.returncode != 0 and "could not reach" in result.stderr
    assert server.checkout() == ("other", server.tip("other"))


def test_install_pairs_links_the_command_and_tells_passing_trouble_from_an_old_engine(tmp_path: Path) -> None:
    server = Server(tmp_path)
    result = server.install(SITE_ADDRESS="engine.example.test")
    assert result.returncode == 0, _out(result)
    assert "Pairing code: TEST-CODE (valid 30 minutes" in result.stdout
    assert "Run `sudo sales-engine pair` any time" in result.stdout and "API_TOKEN" not in _out(result)
    # sudo on RHEL-family servers does not search /usr/local/bin: the command is linked into /usr/bin as well.
    command = server.root / "usr" / "local" / "bin" / "sales-engine"
    link = server.root / "usr" / "bin" / "sales-engine"
    assert command.is_file() and link.exists()

    # The engine restarting at that moment, Docker trouble, a database error: try again, not the access key.
    for extra in ({"STUB_PAIR_HELP": "1", "STUB_PAIR_ERR": "Error response from daemon: container is restarting"},
                  {"STUB_PAIR_FAIL": "1"}):
        (tmp_path / "docker.log").unlink(missing_ok=True)
        result = server.rerun(**extra)
        assert result.returncode == 0, _out(result)  # the install itself succeeded
        assert "No pairing code right now" in result.stdout and "sudo sales-engine pair" in result.stdout
        assert "sudo sales-engine logs" in result.stdout
        assert "API_TOKEN" not in result.stdout and "engine version" not in result.stdout
        assert sum("pair --help" in call for call in docker_calls(tmp_path)) == 2  # tried once more
        if sys.platform != "win32":  # the link is refreshed on every run (Git Bash copies instead of linking)
            assert link.is_symlink() and os.readlink(link) == command.as_posix()

    # An engine image without the pair command: the old hint, with the key file as the advanced fallback. A
    # /usr/bin/sales-engine that is not this link is somebody else's and stays as it is.
    link.unlink()
    link.write_bytes(b"#!/bin/sh\necho somebody else's program\n")
    result = server.rerun(STUB_PAIR_HELP="2", STUB_PAIR_ERR=OLD_ENGINE_ERROR)
    assert result.returncode == 0, _out(result)
    assert "cannot create one yet" in result.stdout and "Advanced fallback" in result.stdout
    assert "API_TOKEN line in" in result.stdout
    assert link.read_bytes() == b"#!/bin/sh\necho somebody else's program\n"


BACKUP = "app-20261211-031500-abc123.sqlite3"


def compose_calls(tmp_path: Path) -> list[str]:
    return [call for call in docker_calls(tmp_path) if call != "info"]  # need_admin's docker check


def test_helper_restore_lists_then_restores_with_the_engine_stopped(tmp_path: Path) -> None:
    """Regression: daily backups had no restore command (recovery meant copying files by hand on the server)."""
    app = (tmp_path / "app").as_posix()
    base = (f"compose --project-directory {app}/deploy/vps -f {app}/deploy/vps/docker-compose.yml "
            f"--env-file {app}/.env")
    result = run_helper(tmp_path, "restore")
    assert result.returncode == 0, result.stderr
    assert compose_calls(tmp_path) == [f"{base} run --rm --no-deps -T engine python -m wse.app.backups list"]

    (tmp_path / "docker.log").unlink()
    result = run_helper(tmp_path, "restore", BACKUP, STUB_HEALTHY="1")
    assert result.returncode == 0, result.stderr
    assert compose_calls(tmp_path) == [
        f"{base} stop engine",
        f"{base} run --rm --no-deps -T engine python -m wse.app.backups restore {BACKUP}",
        f"{base} up -d --no-build engine"]

    # A refused restore still starts the engine again and says the database was not changed.
    (tmp_path / "docker.log").unlink()
    result = run_helper(tmp_path, "restore", BACKUP, STUB_HEALTHY="1", STUB_RESTORE_FAIL="1")
    assert result.returncode == 1 and "was not changed" in result.stderr
    assert compose_calls(tmp_path)[-1] == f"{base} up -d --no-build engine"


@pytest.mark.parametrize("name", ["../wse.sqlite3", "-rf", "app-x;rm.sqlite3"])
def test_helper_restore_refuses_other_names(tmp_path: Path, name: str) -> None:
    result = run_helper(tmp_path, "restore", name)
    assert result.returncode == 2 and "not a backup name" in result.stderr
    assert compose_calls(tmp_path) == []


def test_helper_export_backup_writes_a_private_encrypted_copy(tmp_path: Path) -> None:
    """Daily backups stay on the server's own disk: export-backup makes an encrypted copy to download elsewhere."""
    exports = tmp_path / "exports"
    result = run_helper(tmp_path, "export-backup", EXPORT_DIR=exports.as_posix())
    assert result.returncode == 0, result.stderr
    files = sorted(exports.glob("sales-engine-*.wsebk"))
    assert len(files) == 1 and files[0].read_bytes() == b"WSEBK1-encrypted-bytes"
    assert (exports / "latest.wsebk").read_bytes() == b"WSEBK1-encrypted-bytes"
    assert "scp root@" in result.stdout and "latest.wsebk" in result.stdout
    passphrase = (tmp_path / "app" / "backup-passphrase").read_text(encoding="ascii").strip()
    assert len(passphrase) >= 40
    calls = "\n".join(docker_calls(tmp_path))
    assert "run --rm --no-deps -T -e BACKUP_PASSPHRASE engine python -m wse.app.backup_crypto export -" in calls
    assert passphrase not in calls + result.stdout + result.stderr  # never on a command line or printed

    shown = run_helper(tmp_path, "backup-passphrase")
    assert shown.returncode == 0 and passphrase in shown.stdout
    again = run_helper(tmp_path, "export-backup", EXPORT_DIR=exports.as_posix())
    assert again.returncode == 0
    assert (tmp_path / "app" / "backup-passphrase").read_text(encoding="ascii").strip() == passphrase  # kept


def test_helper_builds_the_domain_book_from_a_stream(tmp_path: Path) -> None:
    result = run_helper(tmp_path, "domain-book")
    assert result.returncode == 0, result.stderr
    assert '{"domains": 3}' in result.stdout and "Done" in result.stdout
    assert any(c.endswith("exec -T engine python -m wse.app.cli domain-book --source -")
               for c in docker_calls(tmp_path))
    assert not list((tmp_path / "app").rglob("*vertices*"))  # streamed, never stored

    offline = run_helper(tmp_path, "domain-book", STUB_OFFLINE="1")
    assert offline.returncode == 1 and "works as before" in offline.stderr and "Done" not in offline.stdout
    old = run_helper(tmp_path, "domain-book", STUB_NO_BOOK="1")
    assert old.returncode == 1 and "sudo sales-engine update" in old.stderr
    assert run_helper(tmp_path, "domain-book", "extra").returncode == 2


def test_helper_export_backup_failure_leaves_no_partial_file(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    result = run_helper(tmp_path, "export-backup", EXPORT_DIR=exports.as_posix(), STUB_EXPORT_FAIL="1")
    assert result.returncode != 0 and "export failed" in result.stderr
    assert not list(exports.glob("*.wsebk*"))
