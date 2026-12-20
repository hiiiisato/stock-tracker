#!/bin/sh
set -e
[ -d next/ingest/node_modules/fflate ] || npm ci --ignore-scripts --prefix next/ingest
node --test next/*.test.mjs next/ingest/*.test.mjs
JQUANTS_API_KEY=test TIDB_HOST=localhost TIDB_USER=test TIDB_PASSWORD=test GEMINI_API_KEY=test EDINET_API_KEY=test EDINETDB_API_KEY=test python -m unittest discover -s tests -v
