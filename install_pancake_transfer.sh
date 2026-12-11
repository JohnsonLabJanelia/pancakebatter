#!/usr/bin/env bash
# Install, check or remove the pancake-transfer service. See pancake_transfer_install.py and
# docs/pancake_transfer.md (Install).
#
#   sudo ./install_pancake_transfer.sh install --user DOMAIN_USER --config CONFIG.json \
#        --citrus-repo CITRUS_CHECKOUT --citrus-commit SHA [--group pancake-transfer] [--member NAME ...]
#   ./install_pancake_transfer.sh check
#   sudo ./install_pancake_transfer.sh uninstall
#
# Deliberately not routed through the passwordless admin helper: installing this needs a person with sudo.
# Nothing is enabled or started; the install prints the next steps.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
case "${1:-}" in
    check) exec /usr/bin/python3 -E -s "$HERE/pancake_transfer_install.py" "$@" ;;
    install|uninstall) [[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; } ;;
    *) echo "usage: $0 install|check|uninstall ..." >&2; exit 2 ;;
esac
exec /usr/bin/python3 -E -s "$HERE/pancake_transfer_install.py" "$@"
