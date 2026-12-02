# Deploying Audit TDS on Ubuntu

Two GitHub repos, cloned side by side on the server:

```
/opt/audittds/backend    <- backend repo  (FastAPI, this file)
/opt/audittds/frontend   <- frontend repo (React; `npm run build` makes frontend/dist)
```

One process serves everything: FastAPI (uvicorn) answers `/api/*` and also serves the built React app from
`/opt/audittds/frontend/dist`. nginx sits in front for HTTPS and large uploads. Tested layout: Ubuntu 22.04 / 24.04.

```
internet ──HTTPS──> nginx (:443, 1 GB uploads) ──> uvicorn 127.0.0.1:8000 ──> /api/*  +  frontend/dist
```

## Server size
The uploaded Tally JSON is held in memory while it is analysed. A 550 MB Transactions file needs roughly
4–6 GB of RAM. With 2 uvicorn workers (two analyses at once) use **8 GB RAM or more**, or set `--workers 1`.

## 1. First install

```bash
# packages
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git nginx
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt install -y nodejs

# service user + code
sudo useradd --system --create-home --home-dir /opt/audittds --shell /usr/sbin/nologin audittds
sudo -u audittds git clone https://github.com/<your-account>/<backend-repo>.git  /opt/audittds/backend
sudo -u audittds git clone https://github.com/<your-account>/<frontend-repo>.git /opt/audittds/frontend
# private repos: use a deploy key per repo or a personal access token

cd /opt/audittds
sudo -u audittds python3 -m venv backend/venv
sudo -u audittds backend/venv/bin/pip install -r backend/requirements.txt
sudo -u audittds mkdir -p backend/output
cd frontend && sudo -u audittds npm ci && sudo -u audittds npm run build && cd ..

# app service
sudo cp backend/deploy/audittds.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now audittds
curl http://127.0.0.1:8000/api/health        # -> {"status":"ok"}

# nginx (edit server_name first)
sudo cp backend/deploy/nginx-audittds.conf /etc/nginx/sites-available/audittds
sudo nano /etc/nginx/sites-available/audittds
sudo ln -s /etc/nginx/sites-available/audittds /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

# HTTPS (needs a domain pointing at the server)
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d tds.example.com

# firewall
sudo ufw allow OpenSSH && sudo ufw allow 'Nginx Full' && sudo ufw enable
```

## 2. Updating after a `git push`

```bash
bash /opt/audittds/backend/deploy/update.sh
```
Pulls **both** repos, installs requirements, rebuilds the frontend and restarts the service. If you pushed only one
repo, the other pull is simply a no-op.

## Settings (in `backend/deploy/audittds.service`)

| Variable | Default | Meaning |
|---|---|---|
| `AUDITTDS_MAX_UPLOAD_MB` | 1024 | Largest file accepted, per file. Keep nginx `client_max_body_size` above it. Also `MAX_MB` in `frontend/src/App.jsx`. |
| `AUDITTDS_KEEP_DAYS` | 7 | Generated Excel workings older than this are deleted (on start-up and on every new analysis). |
| `AUDITTDS_FRONTEND_DIST` | ../frontend/dist | Where the built frontend is, if not cloned next to the backend. |
| `AUDITTDS_CORS_ORIGINS` | empty | Only if the frontend is hosted on a different domain. Comma-separated. |

After changing: `sudo systemctl daemon-reload && sudo systemctl restart audittds`.

## Data
* Uploaded Tally files are **never stored** – they are read in memory and discarded.
* Generated workings are stored in `backend/output` under an unguessable name and deleted after 7 days.
* There is **no login**. Anyone who can open the site can run an analysis. Restrict access (firewall / nginx
  `allow` + `deny` by office IP, or nginx basic auth) until a login is added.

## Troubleshooting

```bash
sudo systemctl status audittds
sudo journalctl -u audittds -f          # app logs
sudo tail -f /var/log/nginx/error.log   # 413 = upload limit, 504 = analysis took longer than 15 min
```
If a big file kills the process (`Killed` in the journal), the server ran out of memory: add RAM or swap, or
use `--workers 1`.

## Local development (Windows)
`start.bat` – backend with auto-reload on :8000 and the Vite dev server on :5173 (proxying `/api`).
