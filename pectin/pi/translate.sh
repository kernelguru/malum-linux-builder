#!/bin/sh
# Run on macOS 27.2.1 on ARM (your Pi with Malum or Pectin), in the folder pi-rosetta of the builder.
set -eu
cd "$(dirname "$0")"
[ "$(uname -s) $(uname -m)" = "Darwin arm64" ] || { echo "Das geht nur unter macOS auf ARM." >&2; exit 1; }
[ "$(sw_vers -buildVersion)" = 26B131 ] || { echo "Erwartet wird macOS 27.2.1 (26B131)." >&2; exit 1; }
exec python3 -B translate.py
