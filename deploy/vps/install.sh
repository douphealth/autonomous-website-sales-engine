#!/usr/bin/env bash
# Install or update the sales engine on a single Linux server with Docker (deploy/vps/docker-compose.yml).
#
#   sudo SITE_ADDRESS=203-0-113-7.sslip.io bash install.sh           first install
#   sudo bash /opt/sales-engine/deploy/vps/install.sh                 update to the latest code on the server's branch
#   sudo BRANCH=main bash /opt/sales-engine/deploy/vps/install.sh     switch branch (or: sudo sales-engine update main)
#
# Optional: APP_DIR (default /opt/sales-engine), REPO_URL, BRANCH. Without BRANCH an update stays on the branch the
# server has checked out (main when that branch no longer exists on the remote, for example after a merge); a first
# install uses main. An update never moves to code that lacks database changes the server already has.
# Idempotent: existing secrets in .env are never replaced; only the code and the containers are updated.
# It installs the `sales-engine` command (pair, status, logs, update, restart) and ends by printing a one-time
# pairing code for the dashboard. It never prints the access key (API_TOKEN).
#
# The whole script is one function, so bash has read all of it before the update below rewrites this file;
# after updating the code it re-runs itself, so the remaining steps always come from the new version.
set -euo pipefail

main() {
  local APP_DIR="${APP_DIR:-/opt/sales-engine}"
  local BRANCH="${BRANCH:-}"
  local REPO_URL="${REPO_URL:-https://github.com/douphealth/autonomous-website-sales-engine.git}"
  local ENV_FILE="$APP_DIR/.env"
  local COMPOSE=(docker compose --project-directory "$APP_DIR/deploy/vps" -f "$APP_DIR/deploy/vps/docker-compose.yml"
                 --env-file "$ENV_FILE")

  # Git writes the code with this shell's umask, and the engine reads it as its own unprivileged user: a private
  # umask (077 on a hardened server) must not make the code unreadable to it. .env is owner-only all the same.
  umask 022

  [ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
  command -v docker >/dev/null || die "Docker is not installed"
  docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is not installed"
  command -v git >/dev/null || die "git is not installed"
  command -v openssl >/dev/null || die "openssl is not installed"

  if [ -z "${WSE_INSTALL_UPDATED:-}" ]; then
    # Which branch: BRANCH when given; otherwise the one this server has checked out (an install from a test branch
    # stays on it, also through `sudo sales-engine update`, which drops BRANCH); main for a first install.
    local branch_given=1
    if [ -z "$BRANCH" ]; then
      branch_given=0
      if [ -d "$APP_DIR/.git" ]; then
        BRANCH="$(git -C "$APP_DIR" symbolic-ref --short -q HEAD 2>/dev/null || true)"
      fi
      BRANCH="${BRANCH:-main}"
    fi
    case "$BRANCH" in
      -* | *[!A-Za-z0-9._/-]*) die "BRANCH must be a branch name, for example main" ;;
    esac
    if [ -d "$APP_DIR/.git" ]; then
      # git ls-remote --exit-code: 2 = no such branch; anything else non-zero = the repository was not reachable.
      local remote_status=0
      git -C "$APP_DIR" ls-remote --quiet --exit-code --heads origin "refs/heads/$BRANCH" >/dev/null 2>&1 ||
        remote_status=$?
      if [ "$remote_status" -eq 2 ] && [ "$branch_given" -eq 0 ] && [ "$BRANCH" != main ]; then
        say "Branch $BRANCH no longer exists in the code repository (usually: it was merged); following main from now on"
        BRANCH=main
      elif [ "$remote_status" -eq 2 ]; then
        die "there is no branch '$BRANCH' in the code repository. Nothing was changed."
      elif [ "$remote_status" -ne 0 ]; then
        # (Not naming the remote's address: a clone made with a token keeps it in that address.)
        die "could not reach the code repository (network trouble?). Nothing was changed; try again later."
      fi
    fi
    say "Code: $REPO_URL ($BRANCH) in $APP_DIR"
    if [ "$BRANCH" = main ]; then
      echo "    Updates follow this branch. To follow another one: sudo sales-engine update <branch>"
    else
      echo "    Updates stay on $BRANCH. To go back to main: sudo sales-engine update main"
    fi
    if [ -d "$APP_DIR/.git" ]; then
      # An explicit refspec also updates origin/$BRANCH in a single-branch (for example shallow) clone.
      git -C "$APP_DIR" fetch --quiet origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
      # Older code cannot start on a database that newer code has already migrated (alembic: "Can't locate
      # revision"): refuse code that lacks a migration the current code has, before anything changes.
      local missing
      missing="$(LC_ALL=C comm -23 \
        <(git -C "$APP_DIR" ls-tree --name-only HEAD -- wse/app/migrations/versions/ |
            sed -n '/__init__/d; s#^.*/\([^/]*\.py\)$#\1#p' | LC_ALL=C sort) \
        <(git -C "$APP_DIR" ls-tree --name-only "origin/$BRANCH" -- wse/app/migrations/versions/ |
            sed -n '/__init__/d; s#^.*/\([^/]*\.py\)$#\1#p' | LC_ALL=C sort) | tr '\n' ' ')"
      if [ -n "$missing" ]; then
        local current stay="Keep the current code"
        current="$(git -C "$APP_DIR" symbolic-ref --short -q HEAD 2>/dev/null || true)"
        [ -z "$current" ] || stay="Stay on $current (sudo sales-engine update $current)"
        die "the code on $BRANCH lacks database changes this server already has (${missing% }), so the engine would not start on it. Nothing was changed; the engine keeps running. $stay, or switch once $BRANCH has these changes."
      fi
      git -C "$APP_DIR" checkout --quiet "$BRANCH"
      git -C "$APP_DIR" reset --quiet --hard "origin/$BRANCH"
    else
      git clone --quiet --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
      chmod 700 "$APP_DIR/.git"  # keeps the clone address, which may hold a token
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

  # The everyday commands (sales-engine pair | status | logs | update | restart), refreshed on every run.
  install -d -m 755 /usr/local/bin
  install -m 755 "$APP_DIR/deploy/vps/sales-engine" /usr/local/bin/sales-engine
  # sudo on RHEL, Rocky and Alma (secure_path=/sbin:/bin:/usr/sbin:/usr/bin) does not look in /usr/local/bin: link
  # the command into /usr/bin too. Best effort (/usr may be read-only) and never over somebody else's file.
  if [ ! -e /usr/bin/sales-engine ] || [ "$(readlink /usr/bin/sales-engine 2>/dev/null)" = /usr/local/bin/sales-engine ]; then
    ln -sfn /usr/local/bin/sales-engine /usr/bin/sales-engine 2>/dev/null || true
  fi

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

  say "Done. Your dashboard: https://$SITE/"
  echo
  # A fresh one-time code for connecting a browser or phone; the access key itself is never shown. The helper exits
  # with 3 only when this engine image has no pair command; anything else (the engine restarting at that moment,
  # Docker, the database) is passing trouble, so try once more and then point to the retry, not to the access key.
  local pair_status=0
  APP_DIR="$APP_DIR" /usr/local/bin/sales-engine pair 30 || pair_status=$?
  if [ "$pair_status" -ne 0 ] && [ "$pair_status" -ne 3 ]; then
    echo "    Trying once more in 10 seconds..."
    sleep 10
    pair_status=0
    APP_DIR="$APP_DIR" /usr/local/bin/sales-engine pair 30 || pair_status=$?
  fi
  case "$pair_status" in
    0)
      echo
      echo "    Run \`sudo sales-engine pair\` any time to connect another device." ;;
    3)
      echo "    No pairing code: this engine version cannot create one yet (the install itself succeeded)."
      echo "    Advanced fallback: connect with the access key, the API_TOKEN line in $ENV_FILE"
      echo "    (readable by root only; never share it)." ;;
    *)
      echo "    No pairing code right now (see the message above); the install itself succeeded."
      echo "    Try again in a minute: sudo sales-engine pair. If it keeps failing, look at: sudo sales-engine logs" ;;
  esac
  echo "    Everyday commands: sudo sales-engine status | logs | update | restart | help"
}

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

main "$@"
