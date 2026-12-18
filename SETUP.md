# Setting up LeadX's calling engine (Dograh) on a server

LeadX's AI calling runs on **stock Dograh** plus LeadX's 5 small patches. Customers never see Dograh:
LeadX drives it in the background. This guide is for the person setting up the server.

Repos:

| What | Where |
|---|---|
| LeadX (the app) | `anoopcyber18/leadx-crmvrm`, branch `voice-migration/phase2-dograh-gateway` |
| Dograh + LeadX patches, ready to build | `cyberframein/dograh`, branch **`leadx/carry-set`** |
| This kit (version pin, patch files, `apply.sh`) | `cyberframein/dograh`, branch `leadx/deploy` |

---

## 1. Build Dograh with LeadX's patches

> **Do not use the public image.** Dograh's `docker-compose.yaml` pulls `dograhai/dograh-api:latest`
> by default. That image does **not** have LeadX's patches, and calls will misbehave
> (no hang-up button, no spam protection, no listen-in, no billing limits, no polite transfer refusal).

```bash
git clone --branch leadx/carry-set https://github.com/cyberframein/dograh.git
cd dograh
docker build -f api/Dockerfile -t leadx/dograh-api:latest .
```

The compose file names the image `${REGISTRY}/dograh-api:latest`, so with `REGISTRY=leadx` it uses the image just built.
The UI image (`dograh-ui`) needs no patches; set it from the public image as below.

## 2. Configure

In the `dograh` folder, create `.env` (Dograh's own settings; see Dograh's README for the full list). LeadX needs at least:

```bash
REGISTRY=leadx                         # use the image built in step 1
PUBLIC_BASE_URL=https://calls.example.in   # the server's public HTTPS address
PUBLIC_HOST=calls.example.in
```

`PUBLIC_BASE_URL` must be reachable from the internet over HTTPS: Plivo sends every incoming call there,
and phones' audio flows through it. Dograh derives its API address, file-storage address and TURN host from it.

Because `REGISTRY=leadx` also renames the other Dograh images (`minio`, `dograh-ui`), tag the public ones locally once:

```bash
docker pull dograhai/dograh-ui:latest && docker tag dograhai/dograh-ui:latest leadx/dograh-ui:latest
docker pull dograhai/minio:2026.09.22 && docker tag dograhai/minio:2026.09.22 leadx/minio:2026.09.22
```

## 3. Start and check

```bash
docker compose up -d
docker compose ps          # every service "running" / "healthy"
```

**Check the background worker is running.** The API image runs the web server **and** a background worker
(`arq api.tasks.arq.WorkerSettings`). The worker sends LeadX the "call finished" report after every call.
If it is not running, calls work but **no call ever shows up in LeadX**.

```bash
docker compose logs api | grep -i "arq\|worker" | tail
```

## 4. Connect LeadX to it

In LeadX's production `.env`:

| Setting | Value |
|---|---|
| `DOGRAH_BASE_URL` | the Dograh address from step 2, e.g. `https://calls.example.in` |
| `DOGRAH_ACCOUNT_EMAIL_DOMAIN` | a domain LeadX controls, e.g. `calls.cyberframe.in`. LeadX creates one Dograh account per workspace as `leadx-ws-<id>@<domain>` |
| `VOICE_DEFAULT_BACKEND` | `dograh` (new workspaces start on the new engine) |
| `LEADX_SUPPORT_WHATSAPP` / `_PHONE` / `_EMAIL` | support contacts shown to customers |

Then, in LeadX:

```bash
php artisan migrate --force
php artisan config:cache
```

and make sure LeadX's **queue worker and scheduler** run (the scheduler runs the sweep that files any call
whose report went missing).

Nothing else is connected by hand: LeadX creates each workspace's Dograh account and key, publishes each
agent (which also tells Dograh where to send call results), and points numbers at Dograh during the switch.

## 5. Final check: one real call

1. In LeadX, pick one test workspace with a number on the new engine.
2. Ring that number from a phone, talk for 20 seconds, hang up.
3. Within a minute the call must appear in LeadX → AI Calling → Calls, with its length.
4. On the agent's page, "Hear <agent> now" must ring your phone.

If step 3 fails: check the Dograh worker (step 3), and that `DOGRAH_BASE_URL` is set in LeadX.

---

## Upgrading Dograh later

```bash
./apply.sh <a clean checkout of the new Dograh release> --check
```

It lists each patch as `applies` or `FAILS` and changes nothing. A failing patch is re-made on top of the
new release in the `leadx/carry-set` branch (usually a small "both sides added a line" fix), re-exported
here with `git format-patch <new-tag>..leadx/carry-set`, and checked again before upgrading the server.
