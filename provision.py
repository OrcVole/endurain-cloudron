#!/usr/bin/env python3
"""provision.py: post-migration, pre-serve provisioning for the Endurain package.

Invoked by start.sh as the cloudron user, after ``alembic upgrade head`` and
before uvicorn is started, with ``PYTHONPATH`` set to the backend's ``app``
directory so it can import the application's own modules directly.

Since Endurain 0.21 the application is built on a platform substrate (audit,
events, a shared state store) that its services expect to be running, and its
persistence functions only stage changes: the caller commits. Upstream's own
recovery commands (``backend/app/cli.py``) show the supported way to do work
outside the API process: validate the environment, start the platform, open an
audit context, do the work, commit, shut the platform down. This script follows
that skeleton and reuses ``cli._start_platform`` for the middle step, so a
change to the platform's start-up follows the package without a copy to keep in
step.

Two independent parts, run in this order:

Part 1, the first administrator (every boot, a no-op once any user exists).
Endurain 0.21 no longer seeds an ``admin`` / ``admin`` account. A fresh install
holds no user, and upstream's way in is a one-time setup token printed in the
log. On Cloudron that is the wrong path: the log is not where an operator looks
after the install, and the token expires in 24 hours. Instead, when no user
exists, this part creates the administrator itself through upstream's own
service (``stage_first_admin``: the same code the onboarding page runs, so the
account, its default data and its audit row are exactly what onboarding would
make), with a random password from upstream's own generator (so the
administrator password policy is met by construction). The password is written
to ``/app/data/.secrets/admin-initial-password`` BEFORE the account is
committed, so a failure can never leave a committed password that exists
nowhere readable. Any failure here is fatal: an install that failed loudly is a
better outcome than one that came up with no way in (ADR 0003).

An install updated from an earlier package version already has its users; this
part then only keeps the old safety net: if the publicly known seeded password
``admin`` still opens an ``admin`` account (a database restored to a point
before the package neutralised it), it is replaced.

Part 2, Cloudron OIDC identity-provider sync (every boot, fail-soft). When the
platform's ``oidc`` addon is configured, this part creates or refreshes an
identity provider under the fixed slug ``cloudron`` from the addon's
environment variables, so that Cloudron single sign-on feeds Endurain's own
OpenID Connect login rather than sitting in front of it (ADR 0002). It also
switches on the server settings the login page needs (see ``_enable_sso``). This part never
aborts the boot: a problem here should not stop local-account users from
logging in, so every failure is logged loudly and swallowed.

Neither part ever prints a secret value; every log line carries the
"==> [provision]" prefix used across this package's boot sequence.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# The app's own modules, importable because PYTHONPATH points at
# backend/app (see start.sh's provisioning step).
import sqlalchemy  # noqa: E402

import cli as endurain_cli  # noqa: E402  (upstream's recovery CLI: its platform start-up is reused)
import core.config as core_config  # noqa: E402
import core.logger as core_logger  # noqa: E402
import core.database as core_database  # noqa: E402
import jasil.audit as jasil_audit  # noqa: E402
import jasil.lifecycle as jasil_lifecycle  # noqa: E402
import migrations.startup as migrations_startup  # noqa: E402
import modules.auth.credentials.integration_service as credentials_integration  # noqa: E402
import modules.auth.identity_providers.crud as idp_crud  # noqa: E402
import modules.auth.identity_providers.schema as idp_schema  # noqa: E402
import modules.server_settings.integration_service as server_settings_integration  # noqa: E402
import modules.server_settings.models as server_settings_models  # noqa: E402
import modules.users.users.integration_service as users_integration  # noqa: E402
import modules.users.users.schema as users_schema  # noqa: E402

SECRETS_DIR = Path("/app/data/.secrets")
MARKER_PATH = SECRETS_DIR / ".admin-provisioned"
PASSWORD_FILE_PATH = SECRETS_DIR / "admin-initial-password"
# Written once the two server settings below have been switched on, so a later change
# an administrator makes in the settings page stands (the same rule as sso_enabled).
SSO_SETTINGS_MARKER_PATH = SECRETS_DIR / ".sso-settings-enabled"

ADMIN_USERNAME = "admin"
ADMIN_NAME = "Administrator"
# A documentation-only domain (RFC 2606): the first administrator's address is not a mailbox. It is
# deliberately not an address a Cloudron user could hold, and the new provider does not link by email
# (see _sync_cloudron_identity_provider), so no single sign-on identity can join this account by
# presenting the same address. The administrator can change it in their profile.
ADMIN_EMAIL = "admin@endurain.example"
# Upstream's pre-0.21 first migration seeded this password; it is public knowledge, not a secret,
# and is used only to detect that the old seeded credential is still live.
LEGACY_SEEDED_PASSWORD = "admin"
CLOUDRON_IDP_SLUG = "cloudron"
CLOUDRON_IDP_NAME = "Cloudron"
_WELL_KNOWN_SUFFIX = "/.well-known/openid-configuration"


def _log(message: str) -> None:
    """Print a single provisioning log line with the package-wide prefix.

    Writes straight to stdout (flushed immediately) rather than through the
    application's own logger.
    """
    print(f"==> [provision] {message}", flush=True)


def _write_marker(marker: Path) -> None:
    """Create a marker file (mode 0600) so a one-time step never re-runs."""
    marker.touch(exist_ok=True)
    os.chmod(marker, 0o600)


def _write_initial_password_file(password: str) -> None:
    """Write the generated admin password once, for the operator to read.

    A single explanatory header line is safe here because this file is read
    by a human through the Cloudron file manager, not parsed by any
    application code, unlike the secret-key/fernet-key files start.sh
    manages.
    """
    PASSWORD_FILE_PATH.write_text(
        "# Endurain admin initial password. Change it in Settings, then delete this file.\n"
        f"{password}\n"
    )
    os.chmod(PASSWORD_FILE_PATH, 0o600)


def _audit_context():
    """Open the audit context for work done outside a request, as upstream's own CLI does."""
    return jasil_audit.audit_context(actor_type=jasil_audit.ActorType.SYSTEM, source=jasil_audit.Source.CLI)


def _create_first_admin() -> None:
    """Part 1a: create the first administrator when no user exists.

    Raises:
        Exception: Anything at all; the caller turns it into a fatal exit.
    """
    # The audit trail (and the rest of the platform substrate) is created by the application's own start-up
    # step, AFTER alembic and before the port opens: on a new database its tables do not exist yet, and
    # staging the administrator's audit row needs them. Run the same idempotent step here, under the same
    # migration lock, so the order is the one the application itself uses (it finds the schema current and
    # does nothing more when it starts). The data migrations stay with the application.
    with migrations_startup.migration_lock():
        migrations_startup.bootstrap_substrate_schema(core_database.engine)
    with core_database.SessionLocal() as db:
        server_settings = server_settings_integration.get_server_settings(db)
        password = credentials_integration.generate_password_for_access_type(
            server_settings, users_schema.UserAccessType.ADMIN.value
        )
        # The password is recorded BEFORE the account is committed. If the file write fails, nothing
        # is committed and the boot aborts. If the commit fails, the file names a password that was
        # never set, and the next boot (still no user) generates and writes another over it.
        _write_initial_password_file(password)
        with _audit_context():
            users_integration.stage_first_admin(
                users_schema.FirstAdminCreate(
                    name=ADMIN_NAME, username=ADMIN_USERNAME, email=ADMIN_EMAIL, password=password
                ),
                db,
            )
        db.commit()
    _write_marker(MARKER_PATH)
    _log(f"created the first administrator '{ADMIN_USERNAME}' with a generated password; see {PASSWORD_FILE_PATH}")


def _replace_live_legacy_seed() -> None:
    """Part 1b: replace the pre-0.21 seeded ``admin`` / ``admin`` credential if it is somehow live.

    The question asked on every boot is the only one that settles the matter: does the publicly known
    seeded password still open an ``admin`` account? If it does, it is replaced, whatever the marker
    says. Asking the database directly costs one query and cannot go stale (a marker lives on the data
    volume, the credential in the database, and a restore can part them).
    """
    with core_database.SessionLocal() as db:
        admin_user = users_integration.get_user_by_username(ADMIN_USERNAME, db)
        if admin_user is None:
            return
        credential = credentials_integration.get_credential(admin_user.id, db)
        if credential is None:
            return
        hasher = credentials_integration.get_password_hasher()
        if not hasher.verify_password(LEGACY_SEEDED_PASSWORD, credential.password_hash):
            return
        server_settings = server_settings_integration.get_server_settings(db)
        new_password = credentials_integration.generate_password_for_access_type(
            server_settings, users_schema.UserAccessType.ADMIN.value
        )
        _write_initial_password_file(new_password)
        credentials_integration.set_local_password_hash(
            admin_user.id, hasher.hash_password(new_password), db, change_required=False
        )
        db.commit()
    _write_marker(MARKER_PATH)
    _log(
        f"the old seeded '{ADMIN_USERNAME}' password was live; replaced it with a generated password; "
        f"see {PASSWORD_FILE_PATH}"
    )


def _ensure_first_admin() -> None:
    """Part 1: fatal on any failure; a no-op once a user exists (apart from the legacy-seed check)."""
    try:
        with core_database.SessionLocal() as db:
            any_user = users_integration.any_user_exists(db)
        if not any_user:
            _create_first_admin()
            return
        _replace_live_legacy_seed()
        if not MARKER_PATH.exists():
            _write_marker(MARKER_PATH)
    except Exception as exc:  # noqa: BLE001 - deliberately broad: any failure here is fatal
        _log(f"FATAL: first administrator provisioning failed: {type(exc).__name__}")
        sys.exit(1)


def _strip_well_known_suffix(url: str) -> str:
    """Best-effort recovery of a bare issuer URL from a discovery URL.

    Only used when CLOUDRON_OIDC_ISSUER itself is absent but
    CLOUDRON_OIDC_DISCOVERY_URL is present; in normal operation the oidc
    addon supplies both together, so this is a defensive fallback rather
    than the expected path.
    """
    if url.endswith(_WELL_KNOWN_SUFFIX):
        return url[: -len(_WELL_KNOWN_SUFFIX)]
    return url


def _enable_sso(db, provider_created: bool) -> None:
    """Switch on what the login page needs for Cloudron single sign-on, without overriding later choices.

    Two singleton-row columns of the server settings, both defaulting to false:

    * ``sso_enabled``: whether the page draws an SSO button at all. Switched on only on the boot that CREATES
      the provider, so it happens when SSO first becomes available and never again; an administrator who
      later turns SSO off stays off, which re-asserting it every boot would silently undo.
    * ``signup_sso_enabled`` (new in Endurain 0.21): whether a first single sign-on sign-in may CREATE an
      account. The 0.21 migration leaves it false on every existing install, so without this a Cloudron user
      who has no account yet could no longer sign in after the update. Accounts already linked are unaffected
      either way. Switched on ONCE, guarded by a marker file: on a new install on the boot that creates the
      provider, on an update from an earlier package version on the first boot of the new version (the marker
      does not exist yet). An administrator who turns it off afterwards keeps it off.

    Written as direct column updates rather than through the settings service, which re-encrypts
    ``tileserver_api_key`` on every call (the read schema carries the stored ciphertext, so a round trip
    would double-encrypt a key an operator had already set). Booleans only, no side effects.
    ``local_login_enabled`` is deliberately left alone, so the generated admin account keeps working.
    """
    need_signup = not SSO_SETTINGS_MARKER_PATH.exists()
    if not (provider_created or need_signup):
        return
    row = db.execute(sqlalchemy.select(server_settings_models.ServerSettings)).scalars().first()
    if row is None:
        _log("no server settings row yet; SSO settings left as they are")
        return
    changed = []
    if provider_created and not row.sso_enabled:
        row.sso_enabled = True
        changed.append("sso_enabled")
    if need_signup and not row.signup_sso_enabled:
        row.signup_sso_enabled = True
        changed.append("signup_sso_enabled")
    db.commit()
    if need_signup:
        _write_marker(SSO_SETTINGS_MARKER_PATH)
    if changed:
        _log(f"enabled {', '.join(changed)} in server settings; the login page will offer the Cloudron button")


def _sync_cloudron_identity_provider() -> None:
    """Part 2: create, refresh or disable the 'cloudron' identity provider.

    Every boot, fail-soft. Never raises and never calls ``sys.exit``: any
    problem is logged loudly and swallowed so a misconfigured or briefly
    unreachable OIDC addon can never prevent local-account users from
    logging in.

    The env vars read here are the Cloudron oidc addon's documented set
    (CLOUDRON_OIDC_ISSUER, _DISCOVERY_URL, _AUTH_ENDPOINT, _TOKEN_ENDPOINT,
    _KEYS_ENDPOINT, _PROFILE_ENDPOINT, _CLIENT_ID, _CLIENT_SECRET). They
    are mapped onto the IdentityProvider model's issuer_url/
    authorization_endpoint/token_endpoint/userinfo_endpoint/client_id
    fields; the crud layer encrypts client_id and client_secret with the
    same Fernet key used everywhere else before they are ever written to
    the database, exactly as it does for an operator-configured identity
    provider entered through the admin UI. The jwks_uri the addon also
    offers is no longer a stored field: the application discovers it from
    the issuer on every sign-in.

    The issuer URL is stored exactly as the addon gives it: since 0.21 the
    discovery document's ``issuer`` must equal it character for character.
    """
    try:
        issuer = os.environ.get("CLOUDRON_OIDC_ISSUER", "").strip()
        discovery_url = os.environ.get("CLOUDRON_OIDC_DISCOVERY_URL", "").strip()
        client_id = os.environ.get("CLOUDRON_OIDC_CLIENT_ID", "").strip()
        client_secret = os.environ.get("CLOUDRON_OIDC_CLIENT_SECRET", "").strip()

        configured = bool((issuer or discovery_url) and client_id and client_secret)

        with core_database.SessionLocal() as db:
            existing = idp_crud.get_identity_provider_by_slug(CLOUDRON_IDP_SLUG, db)

            if not configured:
                if existing is not None and existing.enabled:
                    idp_crud.update_identity_provider(
                        existing.id,
                        idp_schema.IdentityProviderUpdate(
                            name=existing.name,
                            slug=existing.slug,
                            enabled=False,
                        ),
                        db,
                        if_match=str(existing.version),
                    )
                    db.commit()
                    _log(
                        f"Cloudron OIDC environment variables absent; disabled the "
                        f"existing '{CLOUDRON_IDP_SLUG}' identity provider (not deleted)"
                    )
                else:
                    _log("Cloudron OIDC environment variables absent; nothing to do")
                return

            issuer_url = issuer or _strip_well_known_suffix(discovery_url)
            # Addon-sourced connection fields: these are re-derived from
            # the environment and re-asserted on every boot regardless of
            # whether the record already exists, because ADR 0002's reason
            # for re-provisioning every boot (rather than only on first
            # run) is specifically that the addon's client credentials
            # rotate, and a stale record would silently stop
            # authenticating.
            connection_fields = {
                "enabled": True,
                "issuer_url": issuer_url or None,
                "authorization_endpoint": os.environ.get("CLOUDRON_OIDC_AUTH_ENDPOINT") or None,
                "token_endpoint": os.environ.get("CLOUDRON_OIDC_TOKEN_ENDPOINT") or None,
                "userinfo_endpoint": os.environ.get("CLOUDRON_OIDC_PROFILE_ENDPOINT") or None,
                "client_id": client_id,
            }

            provider_created = existing is None
            if existing is None:
                # The behaviour flags of a NEW provider, chosen on purpose (Endurain 0.21 added both):
                #
                # * link_by_email=False (upstream's default). A first sign-in whose address matches an
                #   existing local account would otherwise join that account. A new install has exactly
                #   one local account, the administrator's, and its address is not a mailbox; linking is
                #   something an account's owner does from their settings. A Cloudron user without an
                #   account gets one (signup_sso_enabled below).
                # * sync_email=True. Cloudron is the authority for who a user is and what their address
                #   is, and 0.20 already copied it on each sign-in. It only ever copies an address the
                #   provider marks verified.
                #
                # An EXISTING provider is never touched here: the 0.21 migration set its flags to keep
                # 0.20's behaviour (link_by_email true, sync_email following sync_user_info), and an
                # administrator may have changed them since.
                idp_crud.create_identity_provider(
                    idp_schema.IdentityProviderCreate(
                        name=CLOUDRON_IDP_NAME,
                        slug=CLOUDRON_IDP_SLUG,
                        provider_type="oidc",
                        scopes="openid profile email",
                        auto_create_users=True,
                        link_by_email=False,
                        sync_user_info=True,
                        sync_email=True,
                        client_secret=client_secret,
                        **connection_fields,
                    ),
                    db,
                )
                db.commit()
                _log(f"created the '{CLOUDRON_IDP_SLUG}' identity provider")
            else:
                # Only the addon-sourced connection fields above are
                # refreshed on an existing record. name/provider_type/
                # scopes/auto_create_users/link_by_email/sync_* are
                # deliberately left alone: an operator may have customised
                # them through Endurain's own admin UI after the record was
                # first created, and "idempotent: running twice changes
                # nothing but refreshed credentials" means this step must
                # not silently revert that. name/slug still have to be
                # passed because IdentityProviderUpdate requires them, but
                # they are set back to their own current values, not changed.
                idp_crud.update_identity_provider(
                    existing.id,
                    idp_schema.IdentityProviderUpdate(
                        name=existing.name,
                        slug=existing.slug,
                        client_secret=client_secret,
                        **connection_fields,
                    ),
                    db,
                    if_match=str(existing.version),
                )
                db.commit()
                _log(
                    f"refreshed the '{CLOUDRON_IDP_SLUG}' identity provider's connection "
                    "details and credentials from the current environment"
                )

            _enable_sso(db, provider_created)
    except Exception as exc:  # noqa: BLE001 - deliberately broad: this half is fail-soft
        _log(f"Cloudron OIDC provisioning failed (non-fatal, local accounts are unaffected): {type(exc).__name__}")


def main() -> None:
    # The same start-up upstream's recovery commands use: environment checks, then the platform. A
    # failure here stops the boot, as it would stop the application itself.
    core_config.check_required_env_vars()
    core_config.check_required_dirs()
    core_logger.setup_main_logger()
    endurain_cli._start_platform()
    try:
        # Fail loud, on purpose: an unguarded call, so a failure's sys.exit(1) propagates straight out
        # of main() to the process exit code, which start.sh's `set -e` turns into a boot failure.
        _ensure_first_admin()

        # Fail soft, on purpose: this call can never raise or exit non-zero (see its own try/except).
        _sync_cloudron_identity_provider()
    finally:
        jasil_lifecycle.shutdown()


if __name__ == "__main__":
    main()
