#!/usr/bin/env python3
"""precheck.py: refuse the Endurain 0.21 upgrade before anything is migrated if its precondition does not hold.

Invoked by start.sh as the cloudron user, from the backend's ``app`` directory, BEFORE ``alembic upgrade head``.
It reads the database and changes nothing.

Why it exists. Endurain 0.21 upgrades only from a 0.20.x install whose data migrations have all finished: the
handlers of data migrations 1 to 6 and 8 to 10 are gone from 0.21, so a row they would have rewritten stays as it
is. Upstream enforces that in its first 0.21 revision (``c5cfe02a11c2``), but the check then runs inside the
migration chain, and the application's own log is the only place the refusal shows. This script asks the same
question first and says it in this package's own boot log, so an update that cannot proceed stops with one clear
line and the database is left exactly as the previous version left it.

When it applies. Only to a database that holds users and sits at the last 0.20 revision, ``d54bdd779392``. It does
NOT run on every boot, and must not: revision 10 of the 0.21 chain deletes the data migration rows, so a check made
after a successful upgrade would refuse every later start.

  * No ``alembic_version`` table, no ``users`` table, or no user: a fresh install. Pass.
  * Revision at or past ``c5cfe02a11c2``: already upgraded (or being upgraded). Pass.
  * Revision ``d54bdd779392``: the 0.20 head. Every data migration of 1 to 6 and 8 to 10 must be executed. Otherwise
    refuse, naming the ones that are not.
  * Any other revision that holds users: an install older than 0.20.x (or an unknown revision). Refuse, and say to
    update to the previous package version first so that Endurain 0.20 can finish its data migrations. This is the
    same answer upstream's gate gives, reached without running the older schema steps first.

Exit status: 0 to go on, 2 to refuse (the message is on stderr, prefixed with ``==> [precheck]``), anything else is
an unexpected failure (for example the database is unreachable) and also stops the boot, because start.sh runs
under ``set -e``. No secret value is printed.
"""

from __future__ import annotations

import os
import sys

import psycopg
from alembic.config import Config
from alembic.script import ScriptDirectory

# The 0.21 chain's first revision (upstream's own gate) and its parent, the last 0.20.x revision.
GATE_REVISION = "c5cfe02a11c2"
V020_HEAD = "d54bdd779392"
# The data migrations a 0.20.x install must have executed; migration 7 is registered executed on every install.
DATA_MIGRATIONS = (1, 2, 3, 4, 5, 6, 8, 9, 10)

PREFIX = "==> [precheck]"


def _say(message: str) -> None:
    print(f"{PREFIX} {message}", flush=True)


def _refuse(message: str) -> None:
    print(f"{PREFIX} REFUSING TO START THE UPDATE: {message}", file=sys.stderr, flush=True)
    print(
        f"{PREFIX} The database has not been changed. Restore the app from the backup taken before the update, or "
        "install the previous package version again, to go back.",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(2)


def main() -> None:
    connection = psycopg.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        dbname=os.environ["DB_DATABASE"],
    )
    with connection, connection.cursor() as cur:
        cur.execute("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        if not cur.fetchone()[0]:
            _say("no alembic_version table: a new database, nothing to check")
            return
        cur.execute("SELECT version_num FROM alembic_version")
        revisions = sorted(row[0] for row in cur.fetchall())
        if not revisions:
            _say("alembic_version is empty: a new database, nothing to check")
            return
        cur.execute("SELECT to_regclass('public.users') IS NOT NULL")
        has_users_table = cur.fetchone()[0]
        has_users = False
        if has_users_table:
            cur.execute("SELECT EXISTS (SELECT 1 FROM users)")
            has_users = cur.fetchone()[0]
        if not has_users:
            _say("no user in the database: a new install, nothing to check")
            return

        script = ScriptDirectory.from_config(Config("alembic.ini"))
        known = {rev.revision for rev in script.walk_revisions()}
        for current in revisions:
            if current not in known:
                _say(f"database revision {current} is not in this version's chain; leaving the refusal to alembic")
                return
            lineage = {rev.revision for rev in script.iterate_revisions(current, "base")}
            if GATE_REVISION in lineage:
                _say(f"database revision {current} is already past the 0.21 upgrade gate: nothing to check")
                continue
            if current != V020_HEAD:
                _refuse(
                    f"the database is at revision {current}, which is older than Endurain 0.20.x. Endurain 0.21 "
                    "upgrades only from 0.20.x with its data migrations finished. Install the previous package "
                    "version (Endurain 0.20.2), let it start and run until its data migrations are done, then "
                    "update again."
                )
            cur.execute("SELECT to_regclass('public.migrations') IS NOT NULL")
            if not cur.fetchone()[0]:
                _refuse(
                    "the database is at the last 0.20 revision but has no migrations table, so the 0.20 data "
                    "migrations cannot be shown to have finished"
                )
            cur.execute("SELECT id FROM migrations WHERE executed AND id = ANY(%s)", (list(DATA_MIGRATIONS),))
            executed = {row[0] for row in cur.fetchall()}
            missing = [mid for mid in DATA_MIGRATIONS if mid not in executed]
            if missing:
                _refuse(
                    "Endurain data migrations "
                    + ", ".join(str(mid) for mid in missing)
                    + " have not finished. Endurain 0.21 upgrades only from a 0.20.x install whose data "
                    "migrations have all finished: install the previous package version (Endurain 0.20.2), let it "
                    "run until they are done, then update again."
                )
            _say("the 0.20 data migrations (1 to 6 and 8 to 10) have all finished: the upgrade may proceed")


if __name__ == "__main__":
    main()
