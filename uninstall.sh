#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
#  Remove the LogSentry agent from this server.
#
#      sudo ./uninstall.sh            stops it and removes the software
#      sudo ./uninstall.sh --purge    ALSO deletes your config (every API key)
#                                     and the saved offsets
#
#  Without --purge, re-running install.sh later picks up exactly where this
#  server left off: same projects, same byte offsets, nothing re-sent.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

INSTALL_DIR=/opt/logsentry
CONFIG_DIR=/etc/logsentry
STATE_DIR=/var/lib/logsentry
UNIT=/etc/systemd/system/logsentry-agent.service
SERVICE=logsentry-agent
AGENT_USER=logsentry
SHIM=/usr/local/bin/logsentry

PURGE=0
[ "${1:-}" = "--purge" ] && PURGE=1
[ "${1:-}" = "--help" ] && { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }

echo
if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
  # A clean stop lets the agent flush what it is holding, so nothing in memory
  # is lost even if you reinstall later.
  systemctl stop "$SERVICE"
  echo "  ✓ stopped $SERVICE (it flushed on the way out)"
fi
systemctl disable "$SERVICE" >/dev/null 2>&1 || true

rm -f "$UNIT" "$SHIM"
systemctl daemon-reload 2>/dev/null || true
rm -rf "$INSTALL_DIR"
echo "  ✓ removed the agent, its venv and the 'logsentry' command"

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$CONFIG_DIR" "$STATE_DIR"
  userdel "$AGENT_USER" 2>/dev/null || true
  echo "  ✓ purged $CONFIG_DIR (API keys) and $STATE_DIR (offsets)"
  echo "  ✓ removed the '$AGENT_USER' user"
else
  echo
  echo "  Kept, so a reinstall resumes exactly where this left off:"
  echo "    $CONFIG_DIR/logsentry.yml   your projects and their API keys"
  echo "    $STATE_DIR                  byte offsets and any buffered records"
  echo
  echo "  To remove those too:  sudo ./uninstall.sh --purge"
fi
echo
