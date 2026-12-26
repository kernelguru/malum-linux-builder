#!/bin/bash
# Everything the builder prints also goes to /data/logs.
set -o pipefail
mkdir -p /data/logs
log="/data/logs/$(date +%Y%m%d-%H%M%S)-${1:-all}.log"
python3 /app/builder.py "$@" 2>&1 | tee "$log"
code=$?
echo "Log: data/logs/$(basename "$log")"
exit $code
