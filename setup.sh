#!/bin/sh
# setup.sh — start the guided setup (opens in a web browser).
#
#   ./setup.sh               # guided setup; prints the address to open
#   ./setup.sh --remote      # open it from another computer at home
#   ./setup.sh --dry-run     # practice run: go through every step, change nothing
#
# The installer creates jails, pf rules and system services, so it runs as
# root: as a normal user this asks doas or sudo first. Python 3.11 with PyYAML
# is installed with pkg if it isn't there yet.
set -eu
cd "$(dirname "$(realpath "$0")")"

if [ "$(id -u)" -ne 0 ]; then
    for t in doas sudo; do
        if command -v "$t" >/dev/null 2>&1; then
            echo "The setup needs root — asking $t."
            exec "$t" "$(realpath "$0")" "$@"
        fi
    done
    echo "Run this as root (su -m root -c ./setup.sh), or install doas/sudo."
    exit 1
fi

PY=""
for p in python3.11 python3.12 python3; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import yaml' 2>/dev/null; then PY=$p; break; fi
done
if [ -z "$PY" ]; then
    echo "Installing Python 3.11 + PyYAML (needed by the setup)…"
    env ASSUME_ALWAYS_YES=yes pkg install -y python311 py311-pyyaml
    PY=python3.11
fi

exec "$PY" installer/web.py "$@"
