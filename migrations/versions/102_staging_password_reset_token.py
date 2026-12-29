"""Insert a one-time password-reset token for Ren's staging account (102).

STAGING ONLY — this file lives on the topai-launch-readiness-release
branch and must NEVER be merged to main.

Why: Ren approved Dec 29, 2026 setting a staging password he chooses
and saves in the Secure Vault, so future browser sign-ins work without
a reset migration per live check. Staging has no email delivery
configured (no SENDGRID_API_KEY/SMTP), so the forgot-password flow
cannot send a reset link. This migration inserts a reset-token row
directly, using the app's own token scheme (HMAC-SHA256 of the raw
token keyed by FLASK_SECRET_KEY, 45-minute TTL, single use — see
password_reset.py). Ren then opens /reset-password with the token and
types his chosen password himself; the plaintext never passes through
chat, a report, a file, or this code.

The raw token is supplied transiently via the
STAGING_PASSWORD_RESET_TOKEN environment variable (set on the staging
services immediately before this migration deploys, deleted right
after). Only its HMAC hash is stored. If the variable is absent the
migration is a no-op. Idempotent: ON CONFLICT (token_hash) DO NOTHING,
so web/worker deploy races are harmless.

Rollback: none needed — the token expires in 45 minutes and is
single-use; delete the row to revoke sooner.
"""

import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

VERSION = "102_staging_password_reset_token"

EMAIL = "ren.morrissey@gmail.com"
USER_ID = 2
TOKEN_ENV_VAR = "STAGING_PASSWORD_RESET_TOKEN"
TTL_MINUTES = 45


def _token_hash(raw_token):
    secret = (os.environ.get("FLASK_SECRET_KEY") or "dev").encode("utf-8")
    return hmac.new(secret, raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


def upgrade_postgres(conn):
    raw_token = (os.environ.get(TOKEN_ENV_VAR) or "").strip()
    if not raw_token:
        return None
    token_hash = _token_hash(raw_token)
    now = datetime.now(timezone.utc)
    created_at = now.isoformat()
    expires_at = (now + timedelta(minutes=TTL_MINUTES)).isoformat()
    conn.execute(
        "UPDATE password_reset_tokens "
        "SET used_at = COALESCE(used_at, '" + created_at + "') "
        "WHERE email = '" + EMAIL + "' AND used_at IS NULL"
    )
    conn.execute(
        "INSERT INTO password_reset_tokens "
        "(email, user_id, token_hash, expires_at, used_at, created_at) "
        "VALUES ('" + EMAIL + "', " + str(USER_ID) + ", '" + token_hash + "', '"
        + expires_at + "', NULL, '" + created_at + "') "
        "ON CONFLICT (token_hash) DO NOTHING"
    )
    row = conn.execute(
        "SELECT 1 FROM password_reset_tokens WHERE token_hash = '" + token_hash + "'"
    ).fetchone()
    if row is None:
        raise RuntimeError("102_staging_password_reset_token failed: token row missing")


def upgrade_sqlite(conn):
    # Staging-only token; test databases do not need it.
    return None


def verify(conn, dialect):
    return None


def verify_postgres(conn):
    return None
