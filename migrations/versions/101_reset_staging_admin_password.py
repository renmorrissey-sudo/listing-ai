"""Reset the staging admin account password for Ren (101).

STAGING ONLY — this file lives on the topai-launch-readiness-release
branch and must NEVER be merged to main. The bootstrap password set by
migration 044 was lost (plaintext handed to Ren Nov 19, 2026 and never
recorded; saved logins rejected Dec 29, 2026), so Dev has no working
staging sign-in for live verification. Ren approved this reset Dec 29,
2026. This migration sets the password hash unconditionally to a fresh,
locally verified hash (check_password_hash confirmed True before the
file was written). The plaintext is a Dev-generated bootstrap credential
held only transiently for the verification sign-in, then shredded; it is
never recorded. Idempotent: re-running it sets the same hash again. No
other rows are modified.

Rollback: none needed — delete the user row to remove the account.
"""

VERSION = "101_reset_staging_admin_password"

EMAIL = "ren.morrissey@gmail.com"
PASSWORD_HASH = "scrypt:32768:8:1$47udl48aHboeZsmZ$675ae6fd23048ed622ee3aed6b3f1b1b8bd81147f93e9ce5df7e42c6d1f829027c62ae9716aa7d78a1f3c3718808b87df87f5cc314c8a7046399801f24573057"


def upgrade_postgres(conn):
    conn.execute(
        "UPDATE users SET password_hash = '" + PASSWORD_HASH + "', "
        "password_set = TRUE, session_version = session_version + 1 "
        "WHERE email = '" + EMAIL + "'"
    )


def upgrade_sqlite(conn):
    # Staging-only account; test databases do not need it. No-op so the
    # local test suite gains no real user row.
    return None


def _verify_postgres(conn):
    row = conn.execute(
        "SELECT 1 FROM users WHERE email = '" + EMAIL + "'"
    ).fetchone()
    if row is None:
        raise RuntimeError("101_reset_staging_admin_password failed: user missing")


def verify(conn, dialect):
    if dialect == "postgresql":
        _verify_postgres(conn)


def verify_postgres(conn):
    _verify_postgres(conn)
