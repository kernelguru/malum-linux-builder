#!/bin/sh
# Run on macOS (your Pi with Malum): packs the macOS SDK of your own Xcode for the Linux builder.
# The archive is Apple's software: keep it to yourself, never put it on GitHub.
set -eu
out=${1:-$HOME/pectin-sdk.tar.gz}
sdk=$(cd "$(xcrun --sdk macosx --show-sdk-path)" && pwd -P)
rt=$(xcrun clang -print-resource-dir)/lib/darwin/libclang_rt.osx.a
[ -f "$rt" ] || { echo "libclang_rt.osx.a fehlt in Xcode" >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/rt/lib/darwin"
cp "$rt" "$work/rt/lib/darwin/"
echo "Packe $sdk"
# Swift modules and manuals aren't needed.
COPYFILE_DISABLE=1 tar -czf "$out" --exclude '*.swiftmodule' --exclude '*/usr/share' --exclude '*/usr/lib/swift' \
    -C "$work" rt -C "$(dirname "$sdk")" "$(basename "$sdk")"
ls -lh "$out"
