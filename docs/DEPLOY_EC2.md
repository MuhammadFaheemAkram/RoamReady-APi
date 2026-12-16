# ☁️ Deployment: RoamReady API on AWS EC2 (next to the other APIs)

> **Goal:** run this API and its worker on the same EC2 instance as SpendWise and the other APIs, at its own path:
> **`https://<domain>/roamready/`** (SpendWise: `/spendwise/`, Movie Explorer: `/movieexplorer/`, Evently: `/evently/`, Momentum: `/momentum/`, ConnectHub: `/connecthub/`, DevJourney: `/devjourney/`).
>
> **Stack:** git pull + Python venv + systemd + Nginx + HTTPS, the same scripts-over-SSH setup as the other APIs, plus Redis on the server. The instance itself and every concept are explained in SpendWise-APi's [docs/DEPLOY_EC2.md](https://github.com/MuhammadFaheemAkram/SpendWise-APi/blob/main/docs/DEPLOY_EC2.md). This page covers what's different for RoamReady.

---

## 🏗 The picture

```
 phone ──HTTPS──► Nginx :443  (one site, one certificate: /etc/nginx/sites-available/apis)
                    ├─ /spendwise/...  ──► spendwise-api.service   127.0.0.1:8000
                    ├─ ...
                    └─ /roamready/...  ──► roamready-api.service   127.0.0.1:8010 ──┬─► Neon (RoamReady DB, PostGIS)
                                           roamready-worker.service (arq jobs) ─────┤
                                                                                     └─► Redis 127.0.0.1:6379, database 6
```

| File | Role |
|---|---|
| `deploy/ec2/setup_server.sh` | **Once per server:** packages (with **Redis**, localhost only), swap and uv (skipped if another API already did them), the `roamready` user, clone + venv in `/opt/roamready/roamready-api`, the `var/packs` folder, secrets file, both systemd units, this API's Nginx path, first deploy. Safe to run again |
| `deploy/ec2/deploy.sh` | **Every deploy:** `git pull --ff-only` → `uv pip install -r requirements.txt` → `alembic upgrade head` → **import the catalog and build the offline packs** (`scripts.import_content`) → restart the API **and** the worker → wait for `/health` |
| `deploy/ec2/run.sh` | **One-off commands** with the server's settings, as the `roamready` user: give someone a role (`scripts.set_role`), seed demo data, check the content files, `alembic current` |
| `deploy/ec2/roamready-api.service` | systemd unit: `uvicorn app.main:app` on `127.0.0.1:8010 --root-path /roamready`, one process, restart on crash, sandboxed |
| `deploy/ec2/roamready-worker.service` | systemd unit: `arq app.jobs.worker.WorkerSettings` (pushes, trip reminders, offline packs, OpenStreetMap imports, account deletion); 40 s to stop so running jobs can finish |
| `deploy/ec2/nginx-apis.conf` | The shared Nginx site (same file as in the other repos; whichever API is set up first creates it) |
| `deploy/ec2/nginx-location-roamready.conf` | This API's path: `/roamready/` → `127.0.0.1:8010` (`/etc/nginx/apis.d/roamready.conf`) |
| `deploy/ec2/roamready.env.example` | Template for `/etc/roamready/roamready.env` (`DATABASE_URL`, `PGSSLMODE`, `REDIS_URL`, `JWT_SECRET_KEY`, `PACK_DIR`, `PACK_URL_PREFIX`, `OSM_PROVIDER`, `PUSH_PROVIDER`) |

**How the path works:** Nginx strips `/roamready` before passing the request on, so the API's routes don't change (`/roamready/api/v1/cities` reaches the app as `/api/v1/cities`). `--root-path /roamready` makes Swagger at `/roamready/docs` load `/roamready/openapi.json`. The pack URLs are a setting, not built from the request: `PACK_URL_PREFIX=/roamready/static/packs/` in the env file makes the manifest say `"url": "/roamready/static/packs/lisbon.<hash>.json.gz"` and `GET /api/v1/packs/lisbon` redirect there.

**What runs, compared with docker-compose.yml:** the API (one process instead of two replicas, for memory) and the worker. Neon replaces the PostGIS `db` container, the server's Redis replaces `redis`, and `migrate` and `catalog` are steps of `deploy.sh`. Not on the server: the `proxy` container's cache, so the API itself serves the pack files (`Cache-Control: public, max-age=31536000, immutable`, so a phone downloads each pack once) and the catalog (ETags, so a repeat request is a small `304`), and Jaeger (`OTEL_ENABLED=false`).

---

## 🛠 Deploy it (once)

**0. Order matters on the existing server.** SpendWise must be on the shared site first (its `setup_server.sh` moves it from `/` to `/spendwise/`). This script checks and stops with that instruction if SpendWise still has its old site. On a fresh server it doesn't matter.

**1. A Neon database for RoamReady** (its own project or database, not another API's). Copy its **direct** connection string (the host without `-pooler`). The first migration turns on **PostGIS** (`CREATE EXTENSION postgis`), and later ones `pg_trgm` and `unaccent` (search). Neon has all three; the migration turns them on by itself.

**2. Log in and run the setup:**

```bash
ssh spendwise-ec2
curl -fsSLO https://raw.githubusercontent.com/MuhammadFaheemAkram/RoamReady-APi/main/deploy/ec2/setup_server.sh
sudo bash setup_server.sh
```

It installs Redis if it isn't there yet (`redis-cli ping` → `PONG`), and reuses the shared site's domain and HTTPS certificate.

**3. Fill in the secrets:**

```bash
sudo nano /etc/roamready/roamready.env
```

- `DATABASE_URL`: Neon's URL **changed in two places**, because RoamReady's async driver (asyncpg) refuses Neon's `?sslmode=require&channel_binding=require`:

  ```
  Neon gives:  postgresql://USER:PASSWORD@ep-xxxx.eu-central-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require
  Use:         postgresql+asyncpg://USER:PASSWORD@ep-xxxx.eu-central-1.aws.neon.tech/neondb
  ```

  Keep `PGSSLMODE=require` (already in the file): asyncpg reads it, so every connection still uses TLS.
- `JWT_SECRET_KEY`: generate it with the command in the file.
- `REDIS_URL`, `PACK_DIR`, `PACK_URL_PREFIX`, the pool sizes and `WORKER_MAX_JOBS` are already right for this server. `OSM_PROVIDER=overpass` lets the worker fetch places from OpenStreetMap (see below).

**4. First deploy:**

```bash
sudo bash /opt/roamready/roamready-api/deploy/ec2/deploy.sh
```

Step 3 runs the migrations, then imports `content/cities/*.yaml` as catalog version 1 and builds every city's pack (`Packs built: barcelona v1, ...`). Then → `Healthy: {"status":"ok","database":"ok"}` and the public URL. From your Mac: `https://<domain>/roamready/docs`, `https://<domain>/roamready/api/v1/cities` and `https://<domain>/roamready/api/v1/packs/manifest`.

**5. Your admin account.** Register in the app (or in Swagger: `POST /api/v1/auth/register`), then make it an admin (only an admin can start an OpenStreetMap import; the API has no endpoint that changes roles):

```bash
sudo bash /opt/roamready/roamready-api/deploy/ec2/run.sh scripts.set_role you@example.com ADMIN
```

Optional, demo data: add `DEMO_USER_PASSWORD=...` to the env file, then `sudo bash /opt/roamready/roamready-api/deploy/ec2/run.sh scripts.seed_demo_data` (demo travellers with a shared Lisbon trip, an editor and an admin, all with that password; for a test server, not a real one).

---

## 🔁 Every deploy after that

Push to GitHub, then:

```bash
ssh spendwise-ec2 'sudo bash /opt/roamready/roamready-api/deploy/ec2/deploy.sh'
```

It only restarts `roamready-api` and `roamready-worker`; the other APIs keep running. A job cut off by the restart runs again later.

**The catalog on every deploy.** `scripts.import_content` imports `content/cities/*.yaml` only where a file changed, and builds any missing pack (otherwise it's a no-op). Cities an editor changed through the admin API are **skipped**, so a deploy never overwrites their work. If the import fails (a mistake in a YAML file, say), the deploy still restarts the new code, prints the error again at the end and exits with an error: fix the file, then run `deploy.sh` again. To overwrite the editors' changes with the files on purpose:

```bash
sudo bash /opt/roamready/roamready-api/deploy/ec2/run.sh scripts.import_content --force
```

**OpenStreetMap.** With `OSM_PROVIDER=overpass` the worker calls the public Overpass API every Monday at 03:00 UTC and when an admin starts an import (`POST /api/v1/admin/imports`). New places wait for an editor's approval (`/api/v1/admin/candidates`); nothing reaches the apps by itself.

| Task | Command |
|---|---|
| Status | `sudo systemctl status roamready-api roamready-worker` |
| Live logs (API / worker) | `sudo journalctl -u roamready-api -f` / `sudo journalctl -u roamready-worker -f` |
| Restart without deploying | `sudo systemctl restart roamready-api roamready-worker` |
| Ready? (Postgres) | `curl -s http://127.0.0.1:8010/ready` |
| Jobs waiting in the queue | `redis-cli -n 6 zcard arq:queue` |
| Check the content files (no database) | `sudo bash /opt/roamready/roamready-api/deploy/ec2/run.sh scripts.import_content --check` |
| Which migration the database is on | `sudo bash /opt/roamready/roamready-api/deploy/ec2/run.sh alembic current` |
| All APIs' paths | `ls /etc/nginx/apis.d/` |
| Memory with all APIs | `free -h` |

---

## 🔔 Push notifications (FCM), when you want real ones

Until then `PUSH_PROVIDER=log`: trip reminders and "Ali changed Lisbon weekend" updates still run on time, and each push is written to the worker's log instead of being sent.

1. In the Firebase console: Project settings → Service accounts → **Generate new private key** (a JSON file; a secret).
2. Copy it to the server and put it where the services can read it but not change it:

   ```bash
   scp firebase-service-account.json spendwise-ec2:/tmp/
   ssh spendwise-ec2
   sudo install -d -o root -g roamready -m 750 /opt/roamready/roamready-api/secrets
   sudo install -o root -g roamready -m 640 /tmp/firebase-service-account.json /opt/roamready/roamready-api/secrets/
   rm /tmp/firebase-service-account.json
   ```

   (`secrets/` is in `.gitignore`, so `git pull` never touches it.)
3. In `/etc/roamready/roamready.env`: `PUSH_PROVIDER=fcm` and `FIREBASE_CREDENTIALS_FILE=secrets/firebase-service-account.json`, then `sudo systemctl restart roamready-api roamready-worker`.
4. Check it: `sudo bash /opt/roamready/roamready-api/deploy/ec2/run.sh scripts.check_fcm` (a dry run that sends nothing).

---

**The app:** the base URL for the EC2 server is `https://<domain>/roamready/`.
