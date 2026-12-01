#!/usr/bin/env bash
# Install or update the sales engine on a single Linux server with Docker (deploy/vps/docker-compose.yml).
#
#   sudo SITE_ADDRESS=203-0-113-7.sslip.io bash install.sh           first install
#   sudo bash /opt/sales-engine/deploy/vps/install.sh                 update to the latest code on the branch
#
# Optional: APP_DIR (default /opt/sales-engine), BRANCH (default main), REPO_URL.
# Idempotent: existing secrets in .env are never replaced; only the code and the containers are updated.
# It prints where the access key is, never the key itself.
#
# The whole script is one function, so bash has read all of it before the update below rewrites this file;
# after updating the code it re-runs itself, so the remaining steps always come from the new version.
set -euo pipefail

main() {
  local APP_DIR="${APP_DIR:-/opt/sales-engine}"
  local BRANCH="${BRANCH:-main}"
  local REPO_URL="${REPO_URL:-https://github.com/douphealth/autonomous-website-sales-engine.git}"
  local ENV_FILE="$APP_DIR/.env"
  local COMPOSE=(docker compose --project-directory "$APP_DIR/deploy/vps" -f "$APP_DIR/deploy/vps/docker-compose.yml"
                 --env-file "$ENV_FILE")

  [ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
  command -v docker >/dev/null || die "Docker is not installed"
  docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is not installed"
  command -v git >/dev/null || die "git is not installed"
  command -v openssl >/dev/null || die "openssl is not installed"

  if [ -z "${WSE_INSTALL_UPDATED:-}" ]; then
    say "Code: $REPO_URL ($BRANCH) in $APP_DIR"
    if [ -d "$APP_DIR/.git" ]; then
      git -C "$APP_DIR" fetch --quiet origin "$BRANCH"
      git -C "$APP_DIR" checkout --quiet "$BRANCH"
      git -C "$APP_DIR" reset --quiet --hard "origin/$BRANCH"
    else
      git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
    fi
    git -C "$APP_DIR" log -1 --format='    at %h %s'
    # Continue with the version of this script that was just checked out.
    WSE_INSTALL_UPDATED=1 APP_DIR="$APP_DIR" BRANCH="$BRANCH" REPO_URL="$REPO_URL" \
      exec bash "$APP_DIR/deploy/vps/install.sh"
  fi

  if [ ! -f "$ENV_FILE" ]; then
    [ -n "${SITE_ADDRESS:-}" ] || die "first install: set SITE_ADDRESS (for example 203-0-113-7.sslip.io)"
    case "$SITE_ADDRESS" in
      *[!A-Za-z0-9.-]* | "" | .* | *. ) die "SITE_ADDRESS must be a plain hostname, without https:// or a path" ;;
    esac
    say "Creating $ENV_FILE (owner-only) with a new access key"
    umask 077
    {
      echo "# Created by deploy/vps/install.sh. Keep this file private: API_TOKEN is the dashboard access key."
      echo "# Most settings (business details, email, API keys, safety switches) are edited in the dashboard."
      echo "API_TOKEN=$(openssl rand -hex 32)"
      echo "SITE_ADDRESS=$SITE_ADDRESS"
      echo "PUBLIC_BASE_URL=https://$SITE_ADDRESS"
      echo "CORS_ORIGINS=${CORS_ORIGINS:-}"
      echo "DRY_RUN=true"
      echo "REQUIRE_APPROVAL=true"
    } > "$ENV_FILE"
  fi
  chmod 600 "$ENV_FILE"
  # Plain `docker compose --project-directory .../deploy/vps <command>` (logs, ps, restart) reads the same settings.
  ln -sfn ../../.env "$APP_DIR/deploy/vps/.env"
  grep -q '^API_TOKEN=.\{16,\}' "$ENV_FILE" || die "$ENV_FILE has no API_TOKEN"
  grep -q '^SITE_ADDRESS=.' "$ENV_FILE" || die "$ENV_FILE has no SITE_ADDRESS"

  say "Checking the Caddy configuration"
  local SITE
  SITE="$(sed -n 's/^SITE_ADDRESS=//p' "$ENV_FILE" | tail -1)"
  docker run --rm -e SITE_ADDRESS="$SITE" -v "$APP_DIR/deploy/vps/Caddyfile:/etc/caddy/Caddyfile:ro" \
    caddy:2.10.2-alpine caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null

  say "Building and starting the containers"
  "${COMPOSE[@]}" up -d --build --remove-orphans

  say "Waiting for the engine to report healthy"
  local ok=0
  for _ in $(seq 1 60); do
    if curl -fsS --max-time 4 http://127.0.0.1:8000/api/health 2>/dev/null | grep -q '"ok":true'; then
      ok=1; break
    fi
    sleep 3
  done
  [ "$ok" = 1 ] || { "${COMPOSE[@]}" logs --tail 50 engine >&2; die "the engine did not become healthy"; }

  docker image prune -f >/dev/null 2>&1 || true

  say "Done"
  echo "    Dashboard:   https://$SITE/"
  echo "    Access key:  the API_TOKEN line in $ENV_FILE (paste it into the dashboard once per device)"
  echo "    Logs:        docker compose --project-directory $APP_DIR/deploy/vps logs -f engine"
}

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

main "$@"
