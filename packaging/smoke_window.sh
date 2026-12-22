#!/usr/bin/env bash
# Check that the packed Linux app starts the way a user starts it: ./openswx FILE. It has no GTK or Qt, so it must
# serve its interface, open the browser on it (a stand-in records the call here) and hold the file it was given.
#
#   xvfb-run -a bash packaging/smoke_window.sh check/openswx/openswx tests/data/native/v1_bracket.oswprt
set -euo pipefail
app="$(realpath "$1")"; file="$(realpath "$2")"
tmp="$(mktemp -d)"
export OPENSWX_HOME="$tmp/home" OPENSWX_TOKEN="smoke-window-token-0123456789abcdefghijklmnopqrstu"
mkdir "$tmp/bin"
printf '#!/bin/sh\necho "$1" > "%s/url"\necho "${LD_LIBRARY_PATH-}" > "%s/libs"\n' "$tmp" "$tmp" > "$tmp/bin/xdg-open"
chmod +x "$tmp/bin/xdg-open"
PATH="$tmp/bin:$PATH" "$app" "$file" > "$tmp/log" 2>&1 &
pid=$!
trap 'kill $pid 2>/dev/null || true' EXIT
fail() { echo "$1"; cat "$tmp/log"; exit 1; }

for _ in $(seq 120); do
  kill -0 $pid 2>/dev/null || fail "openswx ended"
  if [ -s "$tmp/url" ] && [ -e "$tmp/libs" ] && curl -fsS "$(sed 's/?.*//' "$tmp/url")api/health" > "$tmp/health" 2>/dev/null; then break; fi
  sleep 0.5
done
[ -s "$tmp/health" ] || fail "no browser opened on a running openswx"
if grep -q "$(dirname "$app")" "$tmp/libs"; then fail "the browser got the app's own library path"; fi
base="$(sed 's/?.*//' "$tmp/url")"
curl -fsS -o /dev/null -L -c "$tmp/jar" "$(cat "$tmp/url")" || fail "the page does not load"
curl -fsS -H "Authorization: Bearer $OPENSWX_TOKEN" -H "Content-Type: application/json" \
  -d '{"name": "get_mass_properties", "args": {}}' "${base}api/command" > "$tmp/mass" || fail "no answer about the file"
python3 -c 'import json, sys; r = json.load(open(sys.argv[1])); sys.exit(not (r["ok"] and r["result"]["volume"] > 0))' \
  "$tmp/mass" || { cat "$tmp/mass"; fail "the file is not open"; }
echo "openswx runs in the browser with $(basename "$file") open"
