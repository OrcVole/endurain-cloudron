#!/bin/bash
# start.sh: Cloudron entrypoint for the Endurain package.
#
# Runs as root (the image sets no USER). Every persisted-state operation is
# re-applied on every boot, not only on first run, because a restore can
# reset ownership and mode. Every package-level log line is prefixed "==> "
# so it is easy to pick out of the combined Cloudron log stream.
#
# Secrets are generated once, on the first boot only, and are never
# regenerated afterwards. FERNET_KEY in particular encrypts Strava and
# Garmin Connect tokens, per-user Strava client credentials, MFA setup
# secrets, identity-provider link tokens and the map tile server key, so
# losing byte-identity across a restart, update or restore is a data-loss
# event, not a cosmetic one (ADR 0003).

set -euo pipefail

# --- signal handling for the whole boot sequence ---------------------------
#
# Re-exec under tini before doing anything else, so tini is PID 1 for the
# ENTIRE script rather than only for uvicorn at the end.
#
# Without this, bash is PID 1 for the whole pre-serve sequence (secret
# seeding, the frontend farm rebuild, `alembic upgrade head`, provision.py).
# Bash running non-interactively does not act on SIGTERM while it waits for a
# foreground child, and PID 1 has no default disposition for it either, so a
# stop or restart arriving in that window is not merely delayed: it is
# ignored until the platform gives up and sends SIGKILL. Cloudron restarts an
# app during updates and after configuration changes, and first-boot
# migrations are exactly when a restart is most likely, so this window is not
# theoretical. It was observed directly: a restart issued mid-boot sat out
# the full ten second grace period and ended in SIGKILL.
#
# -g makes tini signal the whole process group rather than just its immediate
# child, which is what actually reaches alembic or provision.py mid-run; bash
# alone would still sit on the signal until its foreground child finished.
# The guard variable keeps the re-exec to one level, and CMD stays
# ["/app/code/start.sh"] so Cloudron's debug mode still works (ADR 0001).
if [[ "${ENDURAIN_TINI_PID1:-}" != "1" ]]; then
    export ENDURAIN_TINI_PID1=1
    exec /usr/bin/tini -g -- "$0" "$@"
fi

CODE=/app/code
DATA=/app/data
RUN_DIR=/run/endurain
UP="$CODE/upstream/backend"
VENV_PYTHON="$CODE/venv/bin/python"

log() {
    echo "==> $*"
}

fail() {
    echo "==> ERROR: $*" >&2
    exit 1
}

# Say which build this is, first thing, so a log excerpt from a rig
# identifies its own packaging revision without anyone having to correlate
# image digests by hand.
if [[ -r "$CODE/build-info" ]]; then
    log "build: $(tr '\n' ' ' < "$CODE/build-info")"
fi

# --- writable directories ------------------------------------------------
#
# core/config.py's check_required_dirs(), called from create_app() on
# every uvicorn start, creates the application's own subtree under
# DATA_DIR (user_images, activity_files/bulk_import, and so on). Only the
# root of that subtree is pre-created here; the children are left to the
# application itself.
log "preparing writable directories"
mkdir -p "$DATA/storage" "$DATA/.secrets" "$RUN_DIR/logs" "$RUN_DIR/frontend" /run/secrets
# $RUN_DIR is chowned here too, not only $DATA: core/logger.py's
# setup_main_logger() opens a FileHandler on $LOGS_DIR/app.log as the
# cloudron user, which needs write access to $RUN_DIR/logs itself, not
# just to the files inside it. The frontend farm below re-asserts
# ownership on $RUN_DIR/frontend again after repopulating it, since that
# happens later in this script, still as root.
chown -R cloudron:cloudron "$DATA" "$RUN_DIR"
chmod 0700 "$DATA/.secrets"

# --- secret seeding: first run only, idempotent, fail loud ---------------
SECRET_KEY_PATH="$DATA/.secrets/secret-key"
FERNET_KEY_PATH="$DATA/.secrets/fernet-key"

# -s (exists and non-empty) rather than a bare -f: a zero-byte file left
# behind by a previous crashed write is treated the same as "absent"
# rather than mistaken for an already-seeded secret.
if [[ ! -s "$SECRET_KEY_PATH" ]]; then
    log "generating new secret: secret-key"
    ( umask 077 && openssl rand -hex 32 > "$SECRET_KEY_PATH" )
else
    log "existing secret found: secret-key"
fi

if [[ ! -s "$FERNET_KEY_PATH" ]]; then
    log "generating new secret: fernet-key"
    ( umask 077 && "$VENV_PYTHON" -c \
        "from cryptography.fernet import Fernet; import sys; sys.stdout.write(Fernet.generate_key().decode())" \
        > "$FERNET_KEY_PATH" )
else
    log "existing secret found: fernet-key"
fi

# Re-assert ownership and mode on every boot regardless of which branch
# ran above; a restore can reset both.
chown cloudron:cloudron "$SECRET_KEY_PATH" "$FERNET_KEY_PATH"
chmod 0600 "$SECRET_KEY_PATH" "$FERNET_KEY_PATH"

# The two files provision.py writes live in the same directory and carry the
# same exposure, but provision.py sets their modes once, inside a branch that
# a marker file stops it from ever entering again. That leaves them relying
# on a previous boot having got it right, which is the assumption this script
# refuses to make everywhere else. Re-asserted here when present, so a
# restore that resets ownership cannot leave a readable admin password behind.
for provisioned in "$DATA/.secrets/.admin-provisioned" "$DATA/.secrets/admin-initial-password" "$DATA/.secrets/.sso-settings-enabled"; do
    if [[ -e "$provisioned" ]]; then
        chown cloudron:cloudron "$provisioned"
        chmod 0600 "$provisioned"
    fi
done

# Validate the Fernet key loads before it is ever handed to the
# application. Never regenerate on failure: a key that fails to load here
# almost always means the volume was truncated or otherwise damaged, and
# silently minting a replacement would orphan every Strava/Garmin token,
# MFA secret and identity-provider link token already encrypted under the
# old one.
if ! "$VENV_PYTHON" -c \
    "from cryptography.fernet import Fernet; import sys; Fernet(open(sys.argv[1], 'rb').read().strip())" \
    "$FERNET_KEY_PATH" >/dev/null 2>&1; then
    fail "fernet-key at $FERNET_KEY_PATH failed to load; refusing to regenerate it. Restore it from backup."
fi

# The same treatment for secret-key, for the same reason. The seeding test
# above is only -s (non-empty), which cannot tell a complete key from a
# partial one: if `openssl rand -hex 32` is interrupted after the redirection
# has created the file but before openssl has written all 64 characters, the
# short value survives on disk and every later boot accepts it as already
# seeded. A truncated SECRET_KEY is not a crash, which is what makes it worth
# checking: it silently weakens the key that signs every session token.
# Validated rather than regenerated, exactly as ADR 0003 prescribes for
# fernet-key, because a regenerated SECRET_KEY invalidates live sessions and
# a damaged volume is the operator's decision to make, not this script's.
if [[ ! "$(cat "$SECRET_KEY_PATH")" =~ ^[0-9a-f]{64}$ ]]; then
    fail "secret-key at $SECRET_KEY_PATH is not 64 hex characters; refusing to regenerate it. Restore it from backup."
fi

# --- /run/secrets bridge ---------------------------------------------------
#
# core/config.py's read_secret()/_is_safe_path() accept /run/secrets,
# /var/run/secrets and /secrets as roots for the <VAR>_FILE convention, but
# not /app/data, so the persisted keys are copied into /run/secrets (tmpfs,
# rebuilt from the persisted originals on every boot) rather than pointed
# at directly. The originals in /app/data/.secrets remain the single
# source of truth.
cp "$SECRET_KEY_PATH" /run/secrets/endurain_secret_key
cp "$FERNET_KEY_PATH" /run/secrets/endurain_fernet_key
chown cloudron:cloudron /run/secrets/endurain_secret_key /run/secrets/endurain_fernet_key
chmod 0400 /run/secrets/endurain_secret_key /run/secrets/endurain_fernet_key

export SECRET_KEY_FILE=/run/secrets/endurain_secret_key
export FERNET_KEY_FILE=/run/secrets/endurain_fernet_key

# --- addon mapping: every boot ---------------------------------------------
: "${CLOUDRON_POSTGRESQL_HOST:?CLOUDRON_POSTGRESQL_HOST is not set; is the postgresql addon installed?}"
: "${CLOUDRON_REDIS_URL:?CLOUDRON_REDIS_URL is not set; is the redis addon installed?}"
: "${CLOUDRON_APP_ORIGIN:?CLOUDRON_APP_ORIGIN is not set}"

export DB_HOST="$CLOUDRON_POSTGRESQL_HOST"
export DB_PORT="$CLOUDRON_POSTGRESQL_PORT"
export DB_USER="$CLOUDRON_POSTGRESQL_USERNAME"
export DB_PASSWORD="$CLOUDRON_POSTGRESQL_PASSWORD"
export DB_DATABASE="$CLOUDRON_POSTGRESQL_DATABASE"

# The redis addon backs the application's shared state store (rate-limit
# counters, auth lockout, pending-MFA and websocket tickets), so a lockout
# survives a restart as it did in 0.19.x. Upstream 0.20 removed
# RATE_LIMIT_STORAGE_URI and AUTH_SECURITY_STORAGE_URI and REFUSES TO START if
# either is present in the environment, so they must never be exported here.
# STATE_URI takes the addon URL as it arrives (redis://:PASSWORD@HOST:PORT) and
# needs the redis client, which the image carries via uv's `distributed` extra.
# REDIS_URL is deliberately NOT set: it would also turn the redis streams on as
# the event bus; the bus stays in-process.
export STATE_URI="$CLOUDRON_REDIS_URL"

# Durable uploads, imports and mail (an outbox in PostgreSQL, retried by an
# in-process worker). Defaults to off upstream.
export JOBS_ENABLED=true

# Mail. Upstream 0.20 verifies TLS against SMTP_HOST (default certificate
# store, hostname check) and refuses to send credentials without TLS, so the
# plain relay port (2525) cannot be used with the addon's credentials; with
# SMTP_SECURE=false and credentials it silently starts with email DISABLED.
# The STARTTLS port can be used, but SMTP_HOST must be a name that the mail
# server's certificate covers, and the addon's own host name ("mail") is not
# one. mailhost.py finds a name that resolves in this container and completes
# a verified STARTTLS handshake; if none does, email stays off and says why.
# When no candidate resolves AND verifies, mailhost.py falls back to connecting
# to the addon host ("mail") and verifying against a name the certificate does
# carry; it then prints "<host> <tls name>" and mailtls.py (the venv's
# sitecustomize) substitutes that name for that one host. Verification stays on.
if [[ -n "${CLOUDRON_MAIL_SMTP_SERVER:-}" ]]; then
    unset ENDURAIN_MAIL_TLS_FOR_HOST ENDURAIN_MAIL_TLS_SERVER_NAME
    mail_name=""; mail_tls_name=""
    if mail_out="$("$VENV_PYTHON" /app/code/mailhost.py)" && [[ -n "$mail_out" ]]; then
        read -r mail_name mail_tls_name <<<"$mail_out"
    fi
    if [[ -n "$mail_name" ]]; then
        export SMTP_HOST="$mail_name"
        export SMTP_PORT="$CLOUDRON_MAIL_STARTTLS_PORT"
        export SMTP_USERNAME="$CLOUDRON_MAIL_SMTP_USERNAME"
        export SMTP_PASSWORD="$CLOUDRON_MAIL_SMTP_PASSWORD"
        export SMTP_FROM="$CLOUDRON_MAIL_FROM"
        export SMTP_SECURE=true
        if [[ -n "$mail_tls_name" ]]; then
            export ENDURAIN_MAIL_TLS_FOR_HOST="$mail_name"
            export ENDURAIN_MAIL_TLS_SERVER_NAME="$mail_tls_name"
            log "mail: connecting to $SMTP_HOST:$SMTP_PORT, STARTTLS, certificate verified against $mail_tls_name (name carried by the certificate)"
        else
            log "mail: connecting to $SMTP_HOST:$SMTP_PORT, STARTTLS, certificate verified against $SMTP_HOST"
        fi
    else
        log "mail: email is DISABLED: no name for the mail server passed a verified STARTTLS handshake (see the mailhost line above for why)"
    fi
else
    log "mail: email is DISABLED: sendmail addon not configured (CLOUDRON_MAIL_SMTP_SERVER unset)"
fi

export ENDURAIN_HOST="$CLOUDRON_APP_ORIGIN"
# BEHIND_PROXY is exported per AGENTS.md's mapping table, but a full grep
# of backend/app found no reference to it anywhere in v0.19.0's Python
# code; it is not a core/config.py Settings field. Upstream's own
# docker/start.sh reads it as a plain shell variable to decide whether to
# append --proxy-headers to the uvicorn invocation, which this script does
# unconditionally instead (see the final exec line below, always behind
# Cloudron's own reverse proxy). Kept here as harmless, documented and
# forward-compatible rather than silently dropped.
export BEHIND_PROXY=true
export ENVIRONMENT=production
export TZ="${TZ:-UTC}"

# core/config.py types TRUSTED_PROXIES as Annotated[list[str], NoDecode].
# NoDecode turns off pydantic-settings' default JSON-array parsing for the
# field, and its own _parse_trusted_proxies validator then does a plain
# value.split(","). The environment value therefore has to be a bare
# comma-separated string (a single IP is a one-element list), never a JSON
# array: a JSON-array string is read back as one malformed entry and fails
# _validate_trusted_proxies at Settings() construction, aborting startup.
export TRUSTED_PROXIES="${CLOUDRON_PROXY_IP:-}"

# --- SSRF allowlist for the platform's own identity provider ---------------
#
# The application refuses to make server-side requests to URLs that resolve
# to private addresses (core/network.py's reject_private_url), which is a
# sound default and protects the OIDC discovery, token, JWKS and userinfo
# calls from being pointed at internal services.
#
# On this platform that default blocks single sign-on outright. The dashboard
# is reachable from an app container over the internal bridge, so the
# dashboard hostname resolves INSIDE the container to a private address
# (measured: 172.18.0.1, RFC1918) even though the very same name resolves to
# a public address from anywhere else. The browser-facing half of the flow
# therefore works perfectly, the redirect to the provider succeeds, the user
# authenticates, and the callback then fails with "URL resolves to a
# non-public address" at the server-side token exchange.
#
# The fix is upstream's own escape hatch, scoped as narrowly as it will go:
# the exact hostname of the issuer the addon gave us, and nothing else. A
# CIDR entry would work too and is deliberately not used, because allowing
# the whole internal bridge network would let any redirect chain reach every
# other app on the rig, which is the attack reject_private_url exists to
# stop. Only the platform's own dashboard host is trusted, only when the
# oidc addon is actually configured.
#
# The field is Annotated[list[str], NoDecode] with a comma-splitting
# validator, so the value is a bare comma-separated string like
# TRUSTED_PROXIES above, never a JSON array. Entries are lower-cased and
# stripped to the host label, so passing the issuer's host is enough.
if [[ -n "${CLOUDRON_OIDC_ISSUER:-}" ]]; then
    # Strip scheme, then any port and path, leaving the bare host label.
    oidc_host="${CLOUDRON_OIDC_ISSUER#*://}"
    oidc_host="${oidc_host%%/*}"
    oidc_host="${oidc_host%%:*}"
    if [[ -n "$oidc_host" ]]; then
        export SSRF_ALLOWED_HOSTS="$oidc_host"
        log "allowing server-side OIDC calls to the platform identity provider host"
    fi
fi

export DATA_DIR="$DATA/storage"
export LOGS_DIR="$RUN_DIR/logs"
export FRONTEND_DIR="$RUN_DIR/frontend"
export BACKEND_DIR="$UP"

# UID and GID are retired as of v0.19.x: core/config.py's
# check_deprecated_env_vars() aborts startup if either is present in the
# environment at all, regardless of value ("Endurain will not start until
# they are removed"), so neither is exported here.

# --- frontend runtime tree: every boot -------------------------------------
#
# /app/code/frontend-dist is part of the read-only image and cannot be
# edited in place, but two of its files must be rewritten at boot: env.js
# carries the runtime origin, and index.html carries a CSP that has to name
# that origin. So the whole built tree is COPIED into $RUN_DIR/frontend and
# the two files are rewritten in the copy.
#
# A copy, not a symlink farm. Symlinking the untouched assets back into the
# read-only tree looks obviously better, costs no memory, and does not work:
# Starlette serves this directory with StaticFiles, whose lookup_path()
# calls os.path.realpath() on the resolved file and refuses to serve
# anything landing outside the served directory, unless it was constructed
# with follow_symlink=True, which upstream does not do and this package
# cannot change from outside. Every symlinked asset therefore returned 404
# while index.html and env.js, the two REAL files, served perfectly: the API
# answered every request, the page loaded, the title was right, and the
# application was a blank white screen with no styling or JavaScript at all.
# Measured on the rig, 2026-08-01, on an install whose earlier gate evidence
# had recorded "SPA served, 200" without ever fetching a single asset.
#
# The tree is about 10 MB and $RUN_DIR is tmpfs, so the copy is charged to
# the app's memory cgroup. That is the real cost of this approach and it is
# accounted for in the memory sizing.
log "rebuilding the frontend runtime tree at $RUN_DIR/frontend"
find "$RUN_DIR/frontend" -mindepth 1 -delete
cp -a "$CODE/frontend-dist/." "$RUN_DIR/frontend/"

# Overwrite the placeholder env.js the build ships (frontend/public/env.js)
# with the real runtime origin. This is a plain write into the copy; there
# is no symlink left to write through into the read-only image.
echo "window.env = { ENDURAIN_HOST: \"$ENDURAIN_HOST\" };" > "$RUN_DIR/frontend/env.js"

# Faithful port of upstream's docker/start.sh CSP connect-src rewrite onto
# the copied index.html: clean the configured origin, derive its WebSocket
# counterpart, and rewrite the built page's meta CSP in place.
API_ORIGIN="$ENDURAIN_HOST"
while [[ "${API_ORIGIN%/}" != "$API_ORIGIN" ]]; do
    API_ORIGIN="${API_ORIGIN%/}"
done

WS_ORIGIN=""
case "$API_ORIGIN" in
    https://*) WS_ORIGIN="wss://${API_ORIGIN#https://}" ;;
    http://*)  WS_ORIGIN="ws://${API_ORIGIN#http://}" ;;
esac
# Reject anything that is not a clean http(s) origin so a malformed
# ENDURAIN_HOST cannot inject extra CSP directives or break the meta tag.
case "$API_ORIGIN" in
    *[!A-Za-z0-9.:/_-]*) WS_ORIGIN="" ;;
esac

INDEX_HTML="$RUN_DIR/frontend/index.html"
if [[ -n "$WS_ORIGIN" ]]; then
    # https://api.github.com stays allow-listed: it is the single-page app's
    # build-time update-check origin (frontend/vite.config.ts), preserved
    # verbatim from the built default. connect-src is the LAST directive
    # in that build-time default, so the match below has to run to the
    # closing '"' of the meta content attribute, not to the next ';': the
    # built HTML encodes literal quotes as character references whose
    # trailing ';' would terminate the match early and corrupt the policy.
    EXTERNAL_CONNECT="https://api.github.com"
    tmp_file="$(mktemp)"
    sed "s#connect-src [^\"]*#connect-src 'self' $API_ORIGIN $WS_ORIGIN $EXTERNAL_CONNECT#g" \
        "$INDEX_HTML" > "$tmp_file"
    cat "$tmp_file" > "$INDEX_HTML"
    rm -f "$tmp_file"
    log "hardened CSP connect-src to 'self' $API_ORIGIN $WS_ORIGIN $EXTERNAL_CONNECT"
else
    log "ENDURAIN_HOST is not a clean http(s) origin; left CSP connect-src as the single-page app's build-time default"
fi

chown -R -h cloudron:cloudron "$RUN_DIR/frontend"

# --- the 0.21 upgrade precondition, checked BEFORE anything is migrated ---
# Endurain 0.21 upgrades only from a 0.20.x install whose data migrations have
# all finished (the handlers of 1 to 6 and 8 to 10 are gone from 0.21), and
# nothing in 0.21 can be downgraded: 0.21's revisions 11 to 16 and the step of
# 10 that retires the data migration rows raise NotImplementedError. precheck.py
# reads the database and changes nothing; it refuses (exit 2) only for a
# database that holds users and sits at the last 0.20 revision with a data
# migration unfinished, or at an older revision. It does not run a check on a
# database that is already upgraded (the rows it reads no longer exist there).
log "checking the upgrade precondition (Endurain 0.21 needs the 0.20 data migrations finished)"
if ! ( cd "$UP/app" && gosu cloudron:cloudron "$VENV_PYTHON" /app/code/precheck.py ); then
    fail "the update cannot proceed and the database has NOT been changed (see the precheck lines above); restore the pre-update backup or reinstall the previous package version; refusing to start"
fi

# --- migrations before serve -----------------------------------------------
# Upstream 0.20 runs its own data migrations (thumbnails to WebP, media and
# photo paths to storage keys) inside the application's start-up, before
# uvicorn opens the port; 0.21 additionally runs the file migrations that move
# stored objects to a new layout, re-encode images and rename files to UUIDs.
# After a major update the health check therefore fails for a while; that is
# expected, not a crash.
log "running database migrations (the application runs further data migrations at its own start-up, before the port opens)"
if ! ( cd "$UP/app" && gosu cloudron:cloudron "$VENV_PYTHON" -m alembic upgrade head ); then
    fail "alembic upgrade head failed; refusing to start"
fi

# --- provisioning: first administrator when no user exists, every-boot OIDC sync ---
log "running provisioning"
( cd "$UP/app" && PYTHONPATH="$UP/app" gosu cloudron:cloudron "$VENV_PYTHON" /app/code/provision.py )
# provision.py exits non-zero when the first administrator cannot be created
# or the application's start-up checks fail (its Cloudron-OIDC half is
# fail-soft and never exits non-zero). set -e above turns that non-zero exit
# straight into a boot failure here, rather than serving an install nobody
# can sign in to.

# --- serve -------------------------------------------------------------
case "${LOG_LEVEL:-info}" in
    critical|error|warning|info|debug|trace) ;;
    *)
        log "invalid LOG_LEVEL '${LOG_LEVEL:-}'; supported levels are critical, error, warning, info, debug, trace; defaulting to info"
        LOG_LEVEL=info
        ;;
esac

log "starting uvicorn on :8080 (log-level=${LOG_LEVEL:-info})"
cd "$UP/app"
# No tini here: the re-exec at the top of this script already made tini PID 1,
# and it stays PID 1 across this exec, so uvicorn is reaped and signalled
# correctly. Invoking tini a second time would nest a second init inside the
# first for no benefit.
exec gosu cloudron:cloudron "$VENV_PYTHON" -m uvicorn main:app \
    --host 0.0.0.0 --port 8080 --log-level "${LOG_LEVEL:-info}" --proxy-headers
