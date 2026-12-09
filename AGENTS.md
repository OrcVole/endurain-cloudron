# AGENTS.md: Endurain Cloudron package working contract

The settled-decisions record for packaging **Endurain** (`endurain`, AGPL-3.0-or-later)
as a Cloudron community app. Read this before changing anything. Do not relitigate these
decisions without a concrete reason found on a running box. **The box is the authority,
not the docs.**

## What this package is

Endurain is a self-hosted fitness tracking platform (FastAPI backend serving a built
Vue single-page frontend from one process). This package builds upstream tag
`v0.21.2` from source onto `cloudron/base` and wires it to Cloudron addons.

Topology, all logging to stdout:

| Process | Role | Port |
|---|---|---|
| uvicorn (single worker) | API + SPA + in-process background scheduler | 8080 (the manifest httpPort) |

State: PostgreSQL via the `postgresql` addon; rate-limit and auth-security state via
the `redis` addon (upstream treats Redis as disposable); user files under `/app/data`;
outgoing mail via `sendmail`; SSO via the `oidc` addon into Endurain's native OIDC.
Nothing is bundled; no `persistentDirs`, no `backupCommand`.

## Golden rules

1. **Conformance to the Cloudron contract first.** Adapt the runtime environment only.
   Never patch the application itself.
2. **Pin everything**: the base image and the upstream tag (one `ARG
   ENDURAIN_VERSION`, mirrored in the manifest `upstreamVersion`); the build verifies
   the tag's commit hash; every downloaded tool is fetched by URL plus SHA256 (uv is
   pinned to the exact version the project's `required-version` demands).
3. **Persisted state only in `/app/data`.** Re-assert ownership and mode on **every**
   boot; a restore drifts them.
4. **Fail loud.** Never silently regenerate `FERNET_KEY` (data-loss-critical: it
   encrypts Strava and Garmin tokens, per-user Strava client credentials, MFA setup
   secrets, identity-provider link tokens and the tile-server key). Never clobber an
   operator's changed admin password (the neutralisation is marker-guarded, first run
   only).
5. **Code and docs ship together.** ADRs in `docs/decisions/`; the
   verified-versus-assumed log in `docs/PACKAGING-NOTES.md`, newest first; gate
   evidence in `docs/DEBUGGING.md`.
6. **`CMD`, never `ENTRYPOINT`.** Maintain `.dockerignore` (allowlist style) as
   carefully as `.gitignore`.
7. **Open source only.** Everything in upstream's AGPL tree ships; there is no
   commercial split. Branding is used nominatively per upstream's TRADEMARK.md; this
   package must stay free and non-commercial.
8. **Anonymise before every push.** `test/secret-scan.sh` over both surfaces (repo and
   image) is the release gate; `.anonymize-list` is gitignored.
9. **Git hygiene.** Commit as the maintainer identity, set repo-local. No AI
   co-authorship or tool-attribution trailers.

## Locked decisions (Phase 0/1, 2026-08-01)

- **Manifest id** `io.github.orcvole.endurain`; repo and image carry the `-cloudron`
  suffix; image `ghcr.io/orcvole/endurain-cloudron`, tags `<upstream>-<rev>`.
- **Build from source at the tag, not from the upstream image** (ADR 0001): upstream's
  image is Alpine/musl with an ENTRYPOINT-only contract, and its registry moved twice
  in a year. Two-stage build, both stages on the pinned `cloudron/base`; uv-managed
  CPython 3.13 venv from `uv.lock` (`uv sync --frozen`); frontend built with a pinned
  Node 24 fetched in the builder stage (`npm ci && npm run build`), because the base
  ships Node 22.
- **Auth topology** (ADR 0002): no `proxyAuth` anywhere; the app has real auth.
  `oidc` addon feeds a provisioned identity-provider record (slug `cloudron`, so the
  callback is `/api/v1/public/idp/callback/cloudron`); `optionalSso: true`; the
  upload endpoint, auth endpoints and public IdP routes stay open at the network
  layer, protected by Endurain's own JWT and API keys. Login requires the
  `X-Client-Type` header; a missing header 401s in a way that mimics bad credentials.
- **Secrets** (ADR 0003): `SECRET_KEY` and `FERNET_KEY` generated first run only into
  `/app/data/.secrets` (0700/0600, re-asserted every boot), delivered to the app via
  its `_FILE` convention through copies in `/run/secrets` (the app's safe-path roots
  do not include `/app/data`). `FERNET_KEY` byte-identity across restart, update and
  restore is a standing gate. Since 0.21 upstream seeds no account. When no user exists,
  `provision.py` creates the first administrator (`admin`) through upstream's own
  `stage_first_admin`, with a generated password written to
  `/app/data/.secrets/admin-initial-password` for the operator, before serving (upstream's
  alternative, a one-time setup token in the log, is not used). On an update it keeps the old
  safety net: a still-live `admin`/`admin` credential is replaced.
- **PG14 is proven**: the full Alembic chain, boot, health and an authenticated login
  ran against Postgres 14 (2026-08-01, workstation). The addon suffices; no bundled
  Postgres.
- **Health**: `healthCheckPath /api/v1/public/server-settings` (unauthenticated, reads one
  row, so it touches the database: ADR 0004; renamed from `server_settings` in 0.21). The
  alternative upstream added in 0.20.2 is `/api/v1/health`, which checks the database and the
  state store.
- **memoryLimit**: provisional 1.5 GiB; Gate 4 sets the shipped value from
  `memory.stat` anon plus file, not `memory.peak` alone.
- **Frontend runtime config**: `FRONTEND_DIR=/run/endurain/frontend`, a per-boot
  symlink farm over the read-only built dist with real copies of `index.html` and
  `env.js`, reproducing upstream's env.js write and CSP connect-src rewrite
  (`https://api.github.com` stays allow-listed for the SPA's update check; documented).

## Pinned upstream

- `docker.io/cloudron/base:6.0.2@sha256:3b2c72e405f6e04abd52d22fc285e08710df9e6bdaef3c1850b0c27f00d5bc7b`
- Endurain `v0.21.2`, commit `9c943b7e6d7689b9087bcdf81e40ec263e5276dd`, AGPL-3.0-or-later,
  from `https://github.com/endurain-project/endurain.git` (upstream moved from Codeberg in 0.19.3)
- uv `0.13.9` (project-pinned), tarball sha256
  `a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5`
- Node `24.22.1`, builder stage only, from
  `https://nodejs.org/dist/v24.22.1/node-v24.22.1-linux-x64.tar.xz`, tarball sha256
  `6c172a9ab6718f7b801fb5a7bd486af2ee5e32758086a04b84fcce2aa77095e6`. Not supplied by
  `cloudron/base`, which ships Node 22.14.0: below upstream's declared floor, and with an
  npm too old to read upstream's lockfile.

## Environment mapping (translated on every boot)

| Application variable | Source |
|---|---|
| `DB_HOST/PORT/USER/PASSWORD/DATABASE` | `CLOUDRON_POSTGRESQL_*` |
| `STATE_URI` | `CLOUDRON_REDIS_URL` (never `REDIS_URL`; `RATE_LIMIT_STORAGE_URI` and `AUTH_SECURITY_STORAGE_URI` are refused by 0.20 if present at all) |
| `JOBS_ENABLED` | `true` (durable uploads, imports, mail on PostgreSQL) |
| `SMTP_HOST/PORT/USERNAME/PASSWORD/FROM` | `CLOUDRON_MAIL_STARTTLS_PORT` with the addon credentials; `SMTP_HOST` is chosen at boot by `mailhost.py` (a name the mail certificate covers that passes a verified STARTTLS handshake); `SMTP_SECURE=true` |
| `ENDURAIN_HOST` | `CLOUDRON_APP_ORIGIN` |
| `BEHIND_PROXY` | `true` |
| `TRUSTED_PROXIES` | `CLOUDRON_PROXY_IP` |
| `ENVIRONMENT` | `production` |
| `DATA_DIR` | `/app/data/storage` |
| `SECRET_KEY_FILE`, `FERNET_KEY_FILE` | `/run/secrets/*` copies of `/app/data/.secrets/*` |

## Backup and restore

Platform-native: the addon dumps Postgres logically; `/app/data` rides the file
backup; Redis state is disposable by upstream's own guidance. The restore gate proves
`FERNET_KEY` byte-identity and ownership re-assertion.

## Future compatibility

Version bumps: change `ARG ENDURAIN_VERSION` (and the expected commit), rebuild,
re-ladder. Alembic migrates forward automatically at boot, and since 0.20 the application also runs its own substrate migration and data migrations (thumbnails to WebP, media and photo paths to keys) inside start-up before the port opens, so the app is unhealthy for a while after a major update. Those migrations delete the old PNG thumbnails: restoring a backup is the only way back. Watch: upstream's declared
monthly cadence; the uv `required-version` pin moves with upstream; the frontend
rewrite at 0.19.0 means UI-level docs and screenshots date quickly.
