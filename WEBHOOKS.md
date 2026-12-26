# PrintShare: deploy and connect printers

- [Deploy with Docker](#deploy-with-docker): [Cloudflare Tunnel](#option-a-cloudflare-tunnel-simplest), [web app on Cloudflare Pages](#option-b-web-app-on-cloudflare-pages), [Caddy](#option-c-your-own-domain-with-caddy), or [Tailscale](#option-d-private-with-tailscale)
- [Backups, updates, and accounts](#operations)
- [Connect a printer or share tool](#connect-a-printer-or-share-tool): [Bambu](#bambu-lab-with-bambu-pp-cli), [Home Assistant](#home-assistant), [OctoEverywhere](#octoeverywhere), [bookmarklet](#makerworld-and-printables-bookmarklet), [iOS Shortcut](#ios-shortcut), [anything else](#anything-else)

## Deploy with Docker

One container serves the API, the photos, and the web app on port 4000. The options below differ only in how friends reach it. You need Docker with Compose v2.

```bash
cd infra
cp .env.example .env     # set INVITE_CODE; try: openssl rand -hex 8
```

The image is built from the whole repository. `.dockerignore` in the repository root and `infra/Dockerfile.dockerignore` keep `.git`, `.env` and `.dev.vars` files, databases, backups, and key or certificate files out of the build, so none of them can end up in an image. BuildKit reads the second file and other builders the first, so change both together.

| Option | Opens ports | Use it when |
| :--- | :--- | :--- |
| [A. Cloudflare Tunnel](#option-a-cloudflare-tunnel-simplest) | None | The domain is on Cloudflare. Start here |
| [B. Pages + Tunnel](#option-b-web-app-on-cloudflare-pages) | None | You want the web app served from Cloudflare's edge |
| [C. Caddy](#option-c-your-own-domain-with-caddy) | 80, 443 | The server has a public address |
| [D. Tailscale](#option-d-private-with-tailscale) | None | Only your tailnet should reach it |

### Option A: Cloudflare Tunnel (simplest)

Everything runs on one address, `https://printshare.app`, so there is no CORS to set up and no second deploy.

1. In the Cloudflare dashboard, open **Zero Trust > Networks > Tunnels** and create a **Cloudflared** tunnel named `printshare`.
2. Copy the token from the install command it shows (the long text after `--token`) into `CLOUDFLARE_TUNNEL_TOKEN` in `infra/.env`.
3. In the tunnel, add a **public hostname**: domain `printshare.app`, no subdomain, no path, service type **HTTP**, URL `api:4000`. The tunnel runs next to the API, so the service is `http://api:4000`, not `localhost`.
4. For the mobile apps, which use `https://api.printshare.app`, add a second public hostname with subdomain `api` and the same service.
5. Start it, then check that `https://printshare.app/v1/health` answers:

```bash
docker compose --profile cloudflare up -d --build
```

Cloudflare refuses uploads above 100 MB on its Free and Pro plans. PrintShare's own limits stay below that: 15 MB images, 30 MB videos, 80 MB `.3mf` files.

### Option B: web app on Cloudflare Pages

The web app is served by Pages at `https://printshare.app`, and the API by the tunnel at `https://api.printshare.app`.

1. Set up the tunnel as in option A, but with only the `api.printshare.app` hostname.
2. In `infra/.env`, allow the web app's address, then run `docker compose --profile cloudflare up -d --build`:

   ```
   CORS_ORIGINS=https://printshare.app,https://www.printshare.app
   ```

3. In **Workers & Pages**, create a Pages project from this repository:

   | Setting | Value |
   | :--- | :--- |
   | Framework preset | None |
   | Root directory | `/` (the repository root, where the lockfile is) |
   | Build command | `pnpm --filter @printshare/web build` |
   | Build output directory | `apps/web/dist` |
   | Environment variable `VITE_API_URL` | `https://api.printshare.app` |
   | Environment variable `NODE_VERSION` | `22` |

4. Add `printshare.app` as the project's custom domain.

`VITE_API_URL` has no `/v1` at the end. It is built into the app, so redeploy after changing it. Pages preview addresses (`*.pages.dev`) cannot sign in unless you add them to `CORS_ORIGINS`.

### Option C: your own domain with Caddy

1. Point the domain's DNS at the server, and open ports 80 and 443.
2. Set `PRINTSHARE_DOMAIN=prints.example.com` in `.env`.
3. Run `docker compose --profile caddy up -d --build`. Caddy obtains the certificate by itself.
4. Check `https://prints.example.com/v1/health`, then create your account with the invite code.

### Option D: private with Tailscale

Only devices on your tailnet can reach the server, and no ports are opened. Friends need to be on your tailnet or have the machine shared with them.

```bash
docker compose up -d --build         # no profile: only 127.0.0.1:4000
tailscale serve --bg 4000            # HTTPS at https://<machine>.<tailnet>.ts.net
```

OctoEverywhere's cloud webhooks cannot reach a private server; use its LAN webhook mode.

### Who can see what

Accounts need the invite code, and every API call needs a login. Photo files under `/media/` are the exception: like most photo apps, they have long unguessable names but no login check, so anyone given a photo's direct link can open it.

Do not run the demo seed on a real server. Its password is public, so the seed refuses to run when `NODE_ENV=production`.

## Operations

Run these from `infra/`. Add the profile you deployed with, for example `--profile cloudflare`, to `up`.

| Task | Command |
| :--- | :--- |
| Update | `git pull && docker compose --profile cloudflare up -d --build` |
| Logs | `docker compose logs -f api` |
| Reset a forgotten password | `docker compose exec api node dist/admin.js reset-password <handle> <newPassword>` |
| Sign someone out everywhere | `docker compose exec api node dist/admin.js revoke-sessions <handle>` |
| Delete an account and all its posts and photos | `docker compose exec api node dist/admin.js remove-user <handle>` |

Resetting a password also signs that person out everywhere. Back up before `remove-user`; it cannot be undone. Without Docker, use `pnpm --filter @printshare/api admin <command>` with the server's `DATA_DIR`.

Sign-in and sign-up allow 15 attempts a minute per address and per account. Change that with `AUTH_RATE_LIMIT` in `.env`.

### Back up

The API is stopped for a moment, so the database and photos match each other:

```bash
mkdir -p backup
docker compose stop api
docker compose cp api:/data "backup/$(date +%F)"
docker compose start api
```

Copy the new folder in `infra/backup/` to another machine. It holds password hashes and private photos, so treat it as confidential. With `STORAGE_DRIVER=s3`, photos are in your bucket and need their own backup.

### Restore

This replaces everything on the server with the backup. It stops without changing anything if the folder does not hold one:

```bash
docker compose stop api
docker compose run --rm --no-deps --user root -v "$PWD/backup/2026-12-25:/restore:ro" api \
  sh -c 'test -f /restore/printshare.db && find /data -mindepth 1 -delete && cp -R /restore/. /data/ && chown -R node:node /data'
docker compose start api
```

### Photos and running without Docker

**Photos on S3 or R2.** Set `STORAGE_DRIVER=s3` and the `S3_*` values in `.env`. The bucket must be publicly readable at `S3_PUBLIC_BASE_URL`. When switching an existing server, first copy the files in `/data/uploads` into the root of the bucket. Photos may stay in browser and CDN caches for up to an hour after they are deleted.

**Running without Docker.** Node 22.18 or newer: `pnpm install && pnpm --filter @printshare/api build && pnpm --filter @printshare/api start`. The same environment variables apply, plus `PORT`, `HOST`, `DATA_DIR`, and `WEB_DIST_DIR`.

## Connect a printer or share tool

Everything below posts to your personal webhook. Find it in PrintShare under **Profile > Connect Printer**:

```
https://prints.example.com/v1/ingest/webhook?token=ing_...
```

Treat the token like a password: it can post as you. Rotate it on the same screen if it leaks, then update your tools.

### Bambu Lab with bambu-pp-cli

[`bambu-pp-bridge.sh`](bambu-pp-bridge.sh) watches the printer over your LAN and posts each finished print with its plate preview, weight, and print time. It needs `bambu-pp-cli` set up for your printer, plus `jq` and `curl`.

```bash
export PRINTSHARE_URL=https://prints.example.com
export PRINTSHARE_INGEST_TOKEN=ing_...
./infra/ingestors/bambu-pp-bridge.sh
```

- Failed and canceled prints are not posted.
- If the server is unreachable, prints wait in `~/.local/state/printshare-bridge/outbox` and are sent once it is back.
- Print time is what the bridge observed. It survives a lost connection or a bridge restart, but if the bridge first sees a print halfway through, that post shows less than the full time.
- Arguments are passed to the CLI: `./bambu-pp-bridge.sh --printer office`. For two printers, run two copies with different `PRINTSHARE_BRIDGE_DIR` values.
- `PRINTSHARE_URL` has to start with `https://`, unless the server runs on the same computer (`http://localhost:4000`, `http://127.0.0.1:4000`, or `http://[::1]:4000`). For an `http://` server elsewhere on your own network, also set `PRINTSHARE_ALLOW_INSECURE_HTTP=1`. The token is then sent unencrypted, so anyone on that network can read it.
- Only a preview that `bambu-pp-cli` wrote into the bridge's own `assets` folder is posted, and only if it is a PNG or JPEG of at most 15 MB. For any other file an event names, the print is posted without a picture and the log says so.

To keep it running on Linux, put the two settings in a file only you can read, since unit files are readable by everyone on the computer:

```bash
umask 077
printf 'PRINTSHARE_URL=https://prints.example.com\nPRINTSHARE_INGEST_TOKEN=ing_...\n' > ~/.config/printshare-bridge.env
```

Then create `~/.config/systemd/user/printshare-bridge.service` and run `systemctl --user enable --now printshare-bridge`:

```ini
[Service]
EnvironmentFile=%h/.config/printshare-bridge.env
ExecStart=/path/to/infra/ingestors/bambu-pp-bridge.sh
Restart=always

[Install]
WantedBy=default.target
```

### Home Assistant

[`home-assistant-automation.yaml`](home-assistant-automation.yaml) is a ready-made package for the [ha-bambulab](https://github.com/greghesp/ha-bambulab) integration. Setup steps are at the top of the file. If Home Assistant is on a LAN address, set `INGEST_ALLOW_PRIVATE_URLS=true` on the PrintShare server so it can fetch the picture.

The package sends the token in the `X-Ingest-Token` header, from its own entry in `secrets.yaml`. Home Assistant writes the address of a failed call to its log, so a token in the address would end up there. If you set this up from an earlier version of the file, move the token out of `printshare_webhook` into `printshare_token` and copy the `headers` lines.

### OctoEverywhere

For OctoPrint, Klipper, Bambu, and Elegoo printers connected to [OctoEverywhere](https://octoeverywhere.com):

1. Open OctoEverywhere's webhook notification setup page.
2. Paste your webhook URL, token included. Use LAN mode if PrintShare is only reachable on your network.
3. Save.

Only **Print Complete** becomes a post, with OctoEverywhere's camera snapshot. Every other event, including the **Test** button, gets HTTP 422 with `EVENT_IGNORED`. That reply means the URL and token are correct. Free OctoEverywhere accounts are limited to 3 webhook notifications a day, so turn off the events you do not need.

### MakerWorld and Printables bookmarklet

Starts a **Found** post from the model page you are looking at. It opens PrintShare's new-post page in a new tab with the page's title and link filled in, and you share it from there, signed in as yourself.

The web app's Setup page has the button ready to drag to your bookmarks bar. To make one by hand, give the script the address you open PrintShare at:

```bash
node infra/ingestors/make-bookmarklet.mjs https://prints.example.com
```

Create a browser bookmark named "Share to PrintShare" and paste the output as its URL. On a model page, click it, check the post, and share it.

- It holds no token and calls no API. A bookmarklet runs inside the model site's page, where that site's scripts can read everything in it.
- Earlier versions posted straight to the webhook and had your ingest token inside. They no longer work, because the server stopped accepting webhook calls from other sites' pages. Delete the old bookmark, and replace your ingest token on the Setup page if you used one.
- The post no longer takes the model page's picture by itself. Add a photo in the composer if you want one.

### iOS Shortcut

Shares a photo from the iPhone share sheet without the app. In **Shortcuts**, create a shortcut named "Share to PrintShare":

1. In the shortcut's details, turn on **Show in Share Sheet** and accept only **Images**.
2. **Ask for Input**: Text, prompt "What did you print?"
3. **Get Contents of URL**: your webhook URL, with
   - Method: **POST**
   - Request Body: **Form**
   - `title` (Text): Provided Input
   - `type` (Text): `printed`, or `made` or `found`
   - `file` (File): Shortcut Input
4. **Show Notification**: "Shared to PrintShare"

### Anything else

Send JSON, or a form with a `payload` JSON field and image files:

```bash
curl "https://prints.example.com/v1/ingest/webhook" \
  -H "X-Ingest-Token: ing_..." \
  -F 'payload={"type":"printed","title":"Cable tray","metadata":{"weightGrams":68.5,"durationSeconds":8040}}' \
  -F "file=@photo.jpg"
```

- Add an `eventId` that is unique to the print, and sending the same print twice creates only one post.
- To check a token without posting: `curl -H "X-Ingest-Token: ing_..." https://prints.example.com/v1/ingest/verify`

The accepted formats are in [API_CONTRACT.md](../../docs/API_CONTRACT.md), section 9.

## Tests

From the repository root. They run the bridge against a stand-in for `bambu-pp-cli` and a local server, and need `bash`, `jq`, and `curl`:

```bash
python3 -m unittest discover -s infra/ingestors/tests -v
```
