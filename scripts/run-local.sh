#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

for env_file in src/surecall_backend/.env src/surecall_gateway/.env; do
  if [[ ! -f "$env_file" ]]; then
    echo "Missing $env_file; see docs/deployment.md for local setup." >&2
    exit 1
  fi
done

exec honcho start --env /dev/null --procfile scripts/Procfile.local
