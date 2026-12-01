"""Single-server deployment files (deploy/vps): safe defaults that must not regress."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

REPO = Path(__file__).resolve().parents[2]
VPS = REPO / "deploy" / "vps"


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


def test_install_script_parses() -> None:
    bash = shutil.which("bash")
    if bash is None or subprocess.run([bash, "-c", "true"], capture_output=True).returncode != 0:
        pytest.skip("no working bash")
    script = (VPS / "install.sh").read_text(encoding="utf-8")
    subprocess.run([bash, "-n"], input=script, text=True, check=True)
