#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  LogSentry agent installer.
#
#  RUN THE SAME COMMAND EVERY TIME:
#
#      sudo ./install.sh
#
#  First run on a server : installs the agent, then adds your first project.
#  Every run after that  : notices the agent is already installed, skips the
#                          install, lists the projects already collecting, and
#                          goes straight to "add another project?".
#
#  Nothing it does interrupts a project that is already shipping: adding a
#  project appends to the config and restarts the service, and every existing
#  project resumes at the exact byte it stopped at.
#
#  Scripted / Ansible use:
#      sudo ./install.sh --server-url https://logs.example.com \
#                        --key "$KEY" --path /var/www/app/storage/logs/app.log --yes
#      sudo ./install.sh --no-project        # install or upgrade only
#      sudo ./install.sh --upgrade           # re-copy the code and restart
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

INSTALL_DIR=/opt/logsentry
CONFIG_DIR=/etc/logsentry
CONFIG="$CONFIG_DIR/logsentry.yml"
STATE_DIR=/var/lib/logsentry
UNIT=/etc/systemd/system/logsentry-agent.service
SERVICE=logsentry-agent
AGENT_USER=logsentry
SHIM=/usr/local/bin/logsentry
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SERVER_URL=""
API_KEY=""
KEY_ENV=""
KEY_FILE=""
PROJECT_NAME=""
declare -a LOG_PATHS=()
ASSUME_YES=0
NO_PROJECT=0
UPGRADE_ONLY=0

GREEN=$'\033[32m'; RED=$'\033[31m'; DIM=$'\033[2m'; BOLD=$'\033[1m'; OFF=$'\033[0m'
[ -t 1 ] || { GREEN=""; RED=""; DIM=""; BOLD=""; OFF=""; }

ok()   { printf '  %s✓%s %s\n' "$GREEN" "$OFF" "$*"; }
bad()  { printf '  %s✗%s %s\n' "$RED" "$OFF" "$*" >&2; }
info() { printf '  %s\n' "$*"; }
head_() { printf '\n%s%s%s\n' "$BOLD" "$*" "$OFF"; }
die()  { bad "$*"; exit 1; }

usage() {
  sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    --server-url) SERVER_URL="$2"; shift 2 ;;
    --key)        API_KEY="$2";    shift 2 ;;
    --key-env)    KEY_ENV="$2";    shift 2 ;;
    --key-file)   KEY_FILE="$2";   shift 2 ;;
    --name)       PROJECT_NAME="$2"; shift 2 ;;
    --path)       LOG_PATHS+=("$2"); shift 2 ;;
    --yes|-y)     ASSUME_YES=1;    shift ;;
    --no-project) NO_PROJECT=1;    shift ;;
    --upgrade)    UPGRADE_ONLY=1; NO_PROJECT=1; shift ;;
    --help|-h)    usage ;;
    *) die "unknown option: $1  (try --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "this needs root — run:  sudo ./install.sh"

# ─────────────────────────────────────────────────────────────────────────────
#  What is already here?
# ─────────────────────────────────────────────────────────────────────────────
installed_version() {
  [ -f "$INSTALL_DIR/logsentry_agent.py" ] || return 1
  grep -m1 '^AGENT_VERSION' "$INSTALL_DIR/logsentry_agent.py" 2>/dev/null \
    | sed 's/.*"\(.*\)".*/\1/'
}
NEW_VERSION="$(grep -m1 '^AGENT_VERSION' "$SRC/logsentry_agent.py" | sed 's/.*"\(.*\)".*/\1/')"
OLD_VERSION="$(installed_version || true)"

HAS_VENV=0;    [ -x "$INSTALL_DIR/venv/bin/python" ] && HAS_VENV=1
HAS_CONFIG=0;  [ -f "$CONFIG" ] && HAS_CONFIG=1
HAS_UNIT=0;    [ -f "$UNIT" ] && HAS_UNIT=1
RUNNING=0;     systemctl is-active --quiet "$SERVICE" 2>/dev/null && RUNNING=1

printf '\n  %sLogSentry Agent%s  v%s\n' "$BOLD" "$OFF" "$NEW_VERSION"

# ─────────────────────────────────────────────────────────────────────────────
#  A. INSTALL   (every step re-checks itself, so this is safe to re-run)
# ─────────────────────────────────────────────────────────────────────────────
head_ "1. Agent"

if [ -n "$OLD_VERSION" ] && [ "$OLD_VERSION" = "$NEW_VERSION" ] && [ "$HAS_VENV" -eq 1 ] \
   && [ "$UPGRADE_ONLY" -eq 0 ]; then
  ok "agent v$OLD_VERSION already installed — skipping install"
else
  if [ -n "$OLD_VERSION" ] && [ "$OLD_VERSION" != "$NEW_VERSION" ]; then
    info "↑ upgrading agent v$OLD_VERSION → v$NEW_VERSION"
  elif [ -n "$OLD_VERSION" ]; then
    info "re-installing agent v$NEW_VERSION"
  else
    info "installing agent v$NEW_VERSION"
  fi

  PYBIN=""
  for cand in python3 python3.12 python3.11 python3.10 python3.9; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c 'import sys; sys.exit(0 if sys.version_info>=(3,9) else 1)'; then
        PYBIN="$(command -v "$cand")"; break
      fi
    fi
  done
  [ -n "$PYBIN" ] || die "Python 3.9+ is required. Install it:
       Debian/Ubuntu   apt-get install -y python3 python3-venv
       RHEL/Rocky      dnf install -y python3
       Alpine          apk add python3"
  ok "python $("$PYBIN" -c 'import platform;print(platform.python_version())') at $PYBIN"

  if id "$AGENT_USER" >/dev/null 2>&1; then
    ok "user '$AGENT_USER' exists"
  else
    useradd --system --no-create-home --shell /usr/sbin/nologin "$AGENT_USER" \
      2>/dev/null || useradd --system --no-create-home --shell /bin/false "$AGENT_USER"
    ok "created system user '$AGENT_USER'"
  fi

  # Reading /var/log usually needs the adm group on Debian-likes. Not root.
  if getent group adm >/dev/null 2>&1; then
    usermod -aG adm "$AGENT_USER" 2>/dev/null || true
  fi

  install -d -m 755 "$INSTALL_DIR"
  install -m 644 "$SRC/logsentry_agent.py" "$SRC/logsentry_tail.py" \
                 "$SRC/logsentry_ship.py" "$SRC/requirements.txt" "$INSTALL_DIR/"
  ok "copied the agent to $INSTALL_DIR"

  if [ "$HAS_VENV" -eq 0 ]; then
    "$PYBIN" -m venv "$INSTALL_DIR/venv" \
      || die "could not create a venv. On Debian/Ubuntu: apt-get install -y python3-venv"
    ok "created $INSTALL_DIR/venv"
  fi
  "$INSTALL_DIR/venv/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 || true
  "$INSTALL_DIR/venv/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt"
  ok "dependencies installed"

  install -d -m 750 -o "$AGENT_USER" -g "$AGENT_USER" "$CONFIG_DIR"
  install -d -m 750 -o "$AGENT_USER" -g "$AGENT_USER" "$STATE_DIR" "$STATE_DIR/buffer"
  ok "$CONFIG_DIR and $STATE_DIR ready"

  cat > "$SHIM" <<'SHIM_EOF'
#!/bin/sh
# LogSentry CLI. Every command in PROD_README.md starts with `logsentry`.
: "${LOGSENTRY_CONFIG:=/etc/logsentry/logsentry.yml}"
export LOGSENTRY_CONFIG
exec /opt/logsentry/venv/bin/python /opt/logsentry/logsentry_agent.py "$@"
SHIM_EOF
  chmod 755 "$SHIM"
  ok "installed the 'logsentry' command"

  install -m 644 "$SRC/deploy/logsentry-agent.service" "$UNIT"
  systemctl daemon-reload
  ok "systemd unit installed"
fi

# ─────────────────────────────────────────────────────────────────────────────
#  B. CONFIGURE
# ─────────────────────────────────────────────────────────────────────────────
head_ "2. Configuration"

if [ "$HAS_CONFIG" -eq 0 ]; then
  if [ -z "$SERVER_URL" ]; then
    [ "$ASSUME_YES" -eq 1 ] && die "--yes needs --server-url on a first install"
    printf '  Where is your LogSentry backend?\n'
    printf '  e.g. https://logsentry.example.com\n'
    read -r -p "  Backend URL: " SERVER_URL
  fi
  [ -n "$SERVER_URL" ] || die "a backend URL is required"
  "$SHIM" init --server-url "$SERVER_URL" --config "$CONFIG"
else
  CURRENT_URL="$("$SHIM" paths 2>/dev/null | awk '/server_url/{print $2}')"
  ok "already configured — $CONFIG"
  [ -n "$CURRENT_URL" ] && info "backend: $CURRENT_URL"
  printf '\n'
  info "Projects already collecting on this server:"
  "$SHIM" list 2>/dev/null | sed 's/^/  /' || info "  (none yet)"
fi
chown -R "$AGENT_USER":"$AGENT_USER" "$CONFIG_DIR" "$STATE_DIR" 2>/dev/null || true
chmod 600 "$CONFIG" 2>/dev/null || true

# ─────────────────────────────────────────────────────────────────────────────
#  C. ADD A PROJECT   (offered on every run — this is the point of the script)
# ─────────────────────────────────────────────────────────────────────────────
if [ "$NO_PROJECT" -eq 0 ]; then
  head_ "3. Projects"

  add_one() {
    local -a args=(add-project --config "$CONFIG")
    [ -n "$API_KEY" ]      && args+=(--key "$API_KEY")
    [ -n "$KEY_ENV" ]      && args+=(--key-env "$KEY_ENV")
    [ -n "$KEY_FILE" ]     && args+=(--key-file "$KEY_FILE")
    [ -n "$PROJECT_NAME" ] && args+=(--name "$PROJECT_NAME")
    local p; for p in "${LOG_PATHS[@]:-}"; do [ -n "$p" ] && args+=(--path "$p"); done
    [ "$ASSUME_YES" -eq 1 ] && args+=(--yes)
    "$SHIM" "${args[@]}"
  }

  if [ "$ASSUME_YES" -eq 1 ] || [ -n "$API_KEY$KEY_ENV$KEY_FILE" ]; then
    add_one || die "could not add the project"
  else
    while true; do
      printf '\n'
      read -r -p "  Add a project to this server now? [Y/n] " reply
      case "${reply:-y}" in
        [Nn]*) break ;;
      esac
      if add_one; then
        API_KEY=""; KEY_ENV=""; KEY_FILE=""; PROJECT_NAME=""; LOG_PATHS=()
      else
        bad "that project was not added — nothing else was changed"
      fi
    done
  fi
  chown -R "$AGENT_USER":"$AGENT_USER" "$CONFIG_DIR" "$STATE_DIR" 2>/dev/null || true
  chmod 600 "$CONFIG" 2>/dev/null || true
fi

# ─────────────────────────────────────────────────────────────────────────────
#  D. START
# ─────────────────────────────────────────────────────────────────────────────
head_ "4. Service"

if [ "$RUNNING" -eq 1 ]; then
  systemctl restart "$SERVICE"
  ok "restarted $SERVICE — every project resumes at the byte it stopped at"
else
  systemctl enable --now "$SERVICE" >/dev/null 2>&1
  ok "enabled and started $SERVICE"
fi

sleep 2
if systemctl is-active --quiet "$SERVICE"; then
  ok "$SERVICE is running"
else
  bad "$SERVICE did not stay up. What went wrong:"
  journalctl -u "$SERVICE" -n 30 --no-pager | sed 's/^/      /'
  exit 1
fi

printf '\n'
"$SHIM" check || true

cat <<EOF

  ${BOLD}Done.${OFF}

    logsentry list                  what this server is collecting
    logsentry check                 health (the exit code says so too)
    journalctl -u $SERVICE -f       watch it work

  ${DIM}To add another project later — same command, it will skip the install:${OFF}
    sudo ./install.sh

  Everything else is in PROD_README.md
EOF
