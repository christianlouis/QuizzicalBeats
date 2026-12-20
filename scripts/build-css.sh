#!/bin/sh
# Build the static Tailwind stylesheet the templates load.
# Usage: scripts/build-css.sh   (needs Node.js; the Docker build runs the same command)
set -eu
cd "$(dirname "$0")/.."
npx --yes tailwindcss@3.4.17 \
  --config tailwind.config.js \
  --input musicround/static/css/tailwind.input.css \
  --output musicround/static/css/tailwind.css \
  --minify
