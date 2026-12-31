#!/bin/sh
set -eu

mkdir -p "$(dirname "${HAUSHALTSBUCH_DB:-/data/haushaltsbuch.db}")"
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
