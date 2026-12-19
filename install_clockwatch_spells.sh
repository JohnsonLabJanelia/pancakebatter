#!/usr/bin/env bash
# Install (or remove) the user unit clockwatch-spells.service: libexec/clockwatch_spells.c, built here,
# checking every non-isolated CPU once a second and logging each CPU's clock-fault spells (start, end,
# state) to one file per UTC day. clock-watch.service (install_clock_watch.sh) stays the rig-health
# gate; this is the detailed per-CPU record. Why: docs/time_and_clocks.md.
#
#   ./install_clockwatch_spells.sh            (as your own user, no sudo; needs Linger=yes to start at boot)
#   ./install_clockwatch_spells.sh --uninstall
#
# Logs: ~/.local/state/pancakebatter/clockwatch/clockwatch-YYYYMMDD.log (kept; nothing is deleted).
# Re-run after changing kernel_tuning.isolated_cores or clockwatch_spells.c.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_NAME=clockwatch-spells.service
UNIT="$HOME/.config/systemd/user/$UNIT_NAME"
BINARY="$HOME/.local/lib/pancakebatter/clockwatch_spells"
LOGDIR="$HOME/.local/state/pancakebatter/clockwatch"

[[ $EUID -ne 0 ]] || { echo "run as your own user, not root (this is a user unit)" >&2; exit 1; }

if [[ "${1:-}" == "--uninstall" ]]; then
    systemctl --user disable --now "$UNIT_NAME" 2>/dev/null || true
    rm -f "$UNIT" "$BINARY"
    systemctl --user daemon-reload
    echo "removed $UNIT_NAME and $BINARY ($LOGDIR kept)"
    exit 0
fi
[[ $# -eq 0 ]] || { echo "unknown argument: $1" >&2; exit 2; }

[[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" == yes ]] \
    || echo "warning: Linger is not yes for $USER; the unit will only run while you are logged in" >&2

read -r REF _PROBE SWEEP < <(/usr/bin/python3 "$HERE/rig_health_check.py" --print-clock-watch-cpus)
AFFINITY="$(/usr/bin/python3 "$HERE/rig_health_check.py" --print-affinity)"
for v in REF SWEEP AFFINITY; do
    [[ -n "${!v}" && "${!v}" =~ ^[0-9,\ -]+$ ]] || { echo "could not compute $v" >&2; exit 1; }
done

BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
cc -O2 -Wall -Werror -o "$BUILD/clockwatch_spells" "$HERE/libexec/clockwatch_spells.c"
install -D -m 0755 "$BUILD/clockwatch_spells" "$BINARY"
mkdir -p "$LOGDIR" "$(dirname "$UNIT")"

sed -e "s|@REPO@|$HERE|g" -e "s|@BINARY@|$BINARY|g" -e "s|@LOGDIR@|$LOGDIR|g" -e "s|@REF@|$REF|g" \
    -e "s|@CPUS@|$SWEEP|g" -e "s|@AFFINITY@|$AFFINITY|g" \
    "$HERE/systemd/clockwatch-spells.service.in" > "$UNIT"

systemctl --user daemon-reload
systemctl --user enable "$UNIT_NAME"
systemctl --user restart "$UNIT_NAME"
sleep 2
systemctl --user --no-pager status "$UNIT_NAME" | head -5
echo "logs: $LOGDIR"
