#!/bin/sh
# The helper against the reference's own auth and payment middleware, locally.
# Needs node 22 or later and python3 with the helper's requirements. Installs the
# pinned packages (package-lock.json) into a scratch folder, never into the checkout.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/x402-reference-check.XXXXXX")
trap 'rm -rf "$work"' EXIT
cp "$here"/package.json "$here"/package-lock.json "$here"/*.mjs "$work"/
(cd "$work" && npm ci --no-audit --no-fund --silent)
python3 "$here/run.py" "$work"
