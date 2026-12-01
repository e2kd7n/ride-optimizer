#!/bin/bash
# Install Ride Optimizer cron jobs for Smart Static architecture
#
# Usage: cron/install_cron.sh [--yes] [--with-maintenance]
#   --yes               don't ask before replacing the installed block
#   --with-maintenance  also install cron/crontab.maintenance.template
#                       (weekly log triage, which files GitHub issues, and
#                       weekly maintenance, which commits and pushes)

set -e

ASSUME_YES=false
WITH_MAINTENANCE=false
for arg in "$@"; do
    case "$arg" in
        --yes) ASSUME_YES=true ;;
        --with-maintenance) WITH_MAINTENANCE=true ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

# Get project root directory
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONTAINER_NAME="${RIDE_OPTIMIZER_CONTAINER:-ride-optimizer}"

echo "=========================================="
echo "Ride Optimizer Cron Installation"
echo "=========================================="
echo "Project root: $PROJECT_ROOT"
echo "Container name: $CONTAINER_NAME"
echo ""

# Jobs run inside the app container (podman exec) so they share its uid and
# see the same bind-mounted data/config the app itself owns (#543) — warn
# early if that container isn't up rather than failing silently at 2 AM.
if command -v podman >/dev/null 2>&1 && ! podman container exists "$CONTAINER_NAME"; then
    echo "WARNING: container '$CONTAINER_NAME' not found (podman container exists failed)."
    echo "Cron jobs will fail until it's running. Set RIDE_OPTIMIZER_CONTAINER if it's named differently."
    echo ""
fi

# No chmod +x here: every entry runs `python cron/<script>.py`, and flipping
# the mode of these tracked files left the Pi checkout dirty, which blocks
# pi-auto-update.sh's fast-forward.

# Create crontab file from template
echo "Creating crontab configuration..."
CRONTAB_FILE="$PROJECT_ROOT/cron/crontab.generated"
TEMPLATES=("$PROJECT_ROOT/cron/crontab.template")
if [ "$WITH_MAINTENANCE" = true ]; then
    TEMPLATES+=("$PROJECT_ROOT/cron/crontab.maintenance.template")
fi
for template in "${TEMPLATES[@]}"; do
    sed -e "s|PROJECT_PATH|$PROJECT_ROOT|g" \
        -e "s|CONTAINER_NAME|$CONTAINER_NAME|g" \
        "$template"
    echo ""
done > "$CRONTAB_FILE"

echo ""
echo "Generated crontab configuration:"
echo "=========================================="
cat "$CRONTAB_FILE"
echo "=========================================="
echo ""

# The installed block sits between these markers, so a re-install replaces
# it instead of appending a second copy. The old installer appended, which
# is how the Pi kept a pre-#553 rotation entry after the template changed.
BEGIN_MARK="# >>> ride-optimizer cron jobs (managed by cron/install_cron.sh) >>>"
END_MARK="# <<< ride-optimizer cron jobs <<<"

# Remove the managed block, plus anything an older (marker-less) install
# left: every entry that cds into this checkout, and the comment/blank lines
# directly above such an entry.
strip_ride_optimizer_entries() {
    awk -v b="$BEGIN_MARK" -v e="$END_MARK" -v root="cd $PROJECT_ROOT " '
        $0 == b { skip = 1; next }
        $0 == e { skip = 0; next }
        skip { next }
        /^[[:space:]]*(#|$)/ { buf = buf $0 "\n"; next }
        index($0, root) { buf = ""; next }
        { printf "%s", buf; buf = ""; print }
        END { printf "%s", buf }
    '
}

EXISTING="$(crontab -l 2>/dev/null || true)"
KEPT="$(printf '%s\n' "$EXISTING" | strip_ride_optimizer_entries | cat -s)"
NEW_CRONTAB="$(printf '%s\n\n%s\n%s\n%s\n' "$KEPT" "$BEGIN_MARK" "$(cat "$CRONTAB_FILE")" "$END_MARK")"

echo "Ride Optimizer entries that will be removed from the current crontab:"
echo "=========================================="
diff <(printf '%s\n' "$EXISTING") <(printf '%s\n' "$KEPT") | grep '^<' || echo "(none)"
echo "=========================================="
echo ""

# Ask user to confirm installation (--yes skips the prompt)
if [ "$ASSUME_YES" != true ]; then
    read -p "Replace them with the jobs above? (y/n) " -n 1 -r
    echo
    if [[ ! $REPLY =~ ^[Yy]$ ]]; then
        echo "Installation cancelled."
        exit 0
    fi
fi

# Backup existing crontab
echo "Backing up existing crontab..."
printf '%s\n' "$EXISTING" > "$PROJECT_ROOT/cron/crontab.backup.$(date +%Y%m%d_%H%M%S)"

# The trailing newline matters — crontab refuses files without one
# ("missing newline before EOF").
echo "Installing cron jobs..."
printf '%s\n' "$NEW_CRONTAB" | crontab -

echo ""
echo "=========================================="
echo "Installation complete!"
echo "=========================================="
echo ""
echo "Installed cron jobs:"
crontab -l | awk -v b="$BEGIN_MARK" -v e="$END_MARK" '$0 == b { p = 1 } p { print } $0 == e { p = 0 }'
echo ""
echo "Re-run this script after changing cron/crontab.template; it replaces"
echo "the block above. To remove the jobs, delete that block with crontab -e."
echo ""
echo "Log rotation is the host's logrotate: sudo ./scripts/install-log-rotation.sh"
echo ""
echo "To view cron logs:"
echo "  tail -f $PROJECT_ROOT/logs/cron.log"
echo ""

