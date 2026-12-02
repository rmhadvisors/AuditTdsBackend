#!/usr/bin/env bash
# Pull both repos, rebuild, restart. Run on the server as a sudo user:  bash /opt/audittds/backend/deploy/update.sh
#   backend  -> /opt/audittds/backend   (this repo)
#   frontend -> /opt/audittds/frontend  (separate repo; its build in frontend/dist is served by the backend)
set -euo pipefail
ROOT=/opt/audittds
as() { sudo -u audittds "$@"; }

echo "== backend";  as git -C "$ROOT/backend" pull --ff-only
as "$ROOT/backend/venv/bin/pip" install -q -r "$ROOT/backend/requirements.txt"

echo "== frontend"; as git -C "$ROOT/frontend" pull --ff-only
(cd "$ROOT/frontend" && as npm ci --silent && as npm run build)

sudo systemctl restart audittds
sleep 2 && curl -fsS http://127.0.0.1:8000/api/health && echo "  ✓ Audit TDS is up"
