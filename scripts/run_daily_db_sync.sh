#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$project_root"

if [[ ! -r .env ]]; then
  echo "missing private environment file: $project_root/.env" >&2
  exit 2
fi

set -a
# shellcheck disable=SC1091
source .env
set +a

unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy

if ! command -v flock >/dev/null 2>&1; then
  echo "required command not found: flock" >&2
  exit 2
fi
lock_file="${PATIENT_ARCHIVE_SYNC_LOCK_FILE:-/tmp/icu_patient_archive_daily_sync.lock}"
exec 9>"$lock_file"
if ! flock -n 9; then
  echo "daily database sync is already running" >&2
  exit 75
fi

exec .venv/bin/python scripts/sync_patient_archives_db.py "$@"
