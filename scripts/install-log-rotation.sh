#!/bin/bash
# Install deploy/ride-optimizer.logrotate into /etc/logrotate.d (#691).
#
# Replaces the old weekly cron entry (scripts/rotate-logs.sh, and before it
# a `find -mtime +7` line that never fired): the logs grew from July 2026
# without ever rotating.
#
# Usage: sudo ./scripts/install-log-rotation.sh
# Re-run after changing deploy/ride-optimizer.logrotate.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$PROJECT_ROOT/deploy/ride-optimizer.logrotate"
TARGET=/etc/logrotate.d/ride-optimizer

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo $0" >&2
    exit 1
fi

# The host user that owns the checkout (and has rwx on logs/ via its ACL).
LOG_USER="${SUDO_USER:-$(stat -c %U "$PROJECT_ROOT")}"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
sed -e "s|@PROJECT_ROOT@|$PROJECT_ROOT|g" -e "s|@LOG_USER@|$LOG_USER|g" "$TEMPLATE" > "$tmp"

# Validate before installing: a broken file in logrotate.d is skipped
# silently by the daily run.
if ! logrotate -d "$tmp" >/dev/null 2>"$tmp.err" || grep -q '^error:' "$tmp.err"; then
    cat "$tmp.err" >&2
    rm -f "$tmp.err"
    echo "logrotate rejected the config; nothing installed." >&2
    exit 1
fi
rm -f "$tmp.err"

install -m 0644 -o root -g root "$tmp" "$TARGET"
echo "Installed $TARGET (rotating as $LOG_USER):"
cat "$TARGET"
echo ""
echo "To rotate now instead of waiting for the daily run:"
echo "  sudo logrotate -f $TARGET"
