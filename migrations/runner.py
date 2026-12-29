"""Apply forward-only pending migrations. Never resets or downgrades.

The runner exclusively owns PostgreSQL transaction boundaries:
  begin (implicit) → migration DDL/DML → verify → stamp → commit
On failure: rollback and do not record the migration.
Individual migration modules must not toggle autocommit or commit/rollback.
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from importlib import import_module

import config
from db_backend import connect

logger = logging.getLogger(__name__)


class MigrationBootstrapError(RuntimeError):
    """Baseline schema missing or migration bookkeeping is inconsistent."""


# Ordered, reviewed migration modules (additive only).
MIGRATION_MODULES = [
    "migrations.versions.001_baseline",
    "migrations.versions.002_safe_additive_columns",
    "migrations.versions.003_user_business_profile",
    "migrations.versions.004_voice_call_lead_link",
    "migrations.versions.005_voice_call_recording_fields",
    "migrations.versions.006_cleanup_transient_voice_activities",
    "migrations.versions.007_backfill_lead_follow_through",
    "migrations.versions.008_follow_up_cancel_and_user_timezone",
    "migrations.versions.009_inbound_sms_metadata",
    "migrations.versions.010_sms_consent_inquiries",
    "migrations.versions.011_external_leads_consent",
    "migrations.versions.012_simpletexting_multi_tenant_sms",
    "migrations.versions.013_telnyx_messaging",
    "migrations.versions.014_sms_consent_inquiry_fields",
    "migrations.versions.015_password_reset_tokens",
    "migrations.versions.016_sms_worker_heartbeats",
    "migrations.versions.017_stripe_webhook_events",
    "migrations.versions.018_sms_ai_reply",
    "migrations.versions.019_listing_generations_and_social",
    "migrations.versions.020_listing_email_campaigns",
    "migrations.versions.021_billing_subscription_fields",
    "migrations.versions.022_sms_scheduled_send_at",
    "migrations.versions.023_ask_topai",
    "migrations.versions.024_ask_topai_agent",
    "migrations.versions.025_ask_topai_send",
    "migrations.versions.026_ask_topai_live",
    "migrations.versions.027_scheduling_settings",
    "migrations.versions.028_user_profile_phone",
    "migrations.versions.029_harness_foundation",
    "migrations.versions.030_harness_scoped_idempotency",
    "migrations.versions.031_harness_job_correlation",
    "migrations.versions.032_tenant_sms_senders_scoped_unique",
    "migrations.versions.035_harness_cost_precise_micros",
    "migrations.versions.036_sms_suppression_removals",
    "migrations.versions.037_create_staging_admin_user",
    "migrations.versions.038_reset_staging_admin_password",
    "migrations.versions.039_move_demo_lead_to_ren_tenant",
    "migrations.versions.040_repair_demo_lead_routing",
    "migrations.versions.041_remove_duplicate_demo_lead_11",
    "migrations.versions.042_harness_conversations",
    "migrations.versions.043_social_dry_run_payload",
    "migrations.versions.044_reset_staging_admin_password",
    "migrations.versions.045_follow_up_sms_sends",
    "migrations.versions.046_lead_qualification",
    "migrations.versions.047_outreach_ledger",
    "migrations.versions.048_appointment_requests",
    "migrations.versions.049_message_templates",
    "migrations.versions.050_phone_normalized_backfill",
    "migrations.versions.100_ensure_mock_calendar_connection_for_ren_tenant",
    "migrations.versions.101_reset_staging_admin_password",
    "migrations.versions.102_staging_password_reset_token",
    "migrations.versions.099_assign_telnyx_platform_sender_to_ren_tenant",
]

# RELEASE NOTE (topai-launch-readiness-release, 2026-11-09): the release
# was originally migration-free, so 033 (harness_costs model +
# correlation_id columns) and 034 (harness_jobs claim-path index) were
# removed from this list and their files deleted. The files remain in git
# history (branch topai-launch-readiness-final, commit e93cf7e) for a
# future migration-bearing release. On 2026-11-09 Ren AUTHORIZED
# migration 035 (harness_costs.cost_micros + harness_spend_reservations)
# for defect-2 remediation (staging migration testing only; production
# migration is NOT authorized yet), so the release now contains exactly
# one migration: 035. 033 and 034 remain excluded. harness.costs
# degrades gracefully to the 029 column set when the 033 columns are
# absent, so cost recording and cap enforcement still work; model /
# correlation_id are dropped and idempotent true-up dedup is lost
# (see tests/test_release_no_migrations.py).

# Required after 001_baseline. App has no separate accounts/tenants/subscriptions
# or SMS conversations tables — those concepts live on users / leads / sms_messages.
REQUIRED_BASELINE_TABLES = (
    "schema_migrations",
    "users",
    "voice_personas",
    "voice_calls",
    "tool_usage",
    "sms_messages",
    "leads",
    "lead_follow_ups",
    "lead_insights",
    "lead_activities",
    "tasks",
    "appointments",
    "needs_attention",
    "notifications",
)

APP_DATA_TABLES = tuple(t for t in REQUIRED_BASELINE_TABLES if t != "schema_migrations")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _ensure_migrations_table(conn):
    if conn.engine == "postgres":
        from migrations.pg_ddl import pg_execute

        pg_execute(
            conn,
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """,
        )
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )


def _applied_versions(conn):
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version ASC").fetchall()
    return {r["version"] if isinstance(r, dict) else r[0] for r in rows}


def _table_exists(conn, table_name: str) -> bool:
    if conn.engine == "postgres":
        from migrations.pg_ddl import pg_table_exists

        return pg_table_exists(conn, table_name)
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return bool(row)


def missing_baseline_tables(conn):
    return [name for name in REQUIRED_BASELINE_TABLES if not _table_exists(conn, name)]


def verify_baseline_tables(conn):
    """Fail loudly if 001 did not create required tables."""
    missing = missing_baseline_tables(conn)
    if not missing:
        return
    raise MigrationBootstrapError(
        "Migration bootstrap failed: required baseline tables are missing after "
        f"001_baseline: {', '.join(missing)}. "
        "Refusing to run additive migrations (002+)."
    )


def _database_is_empty_of_app_data(conn) -> bool:
    """True when no application base tables exist (or they exist but have zero rows)."""
    existing_app_tables = [t for t in APP_DATA_TABLES if _table_exists(conn, t)]
    if not existing_app_tables:
        return True
    for table in existing_app_tables:
        row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
        count = int(row["c"] if isinstance(row, dict) else row[0])
        if count > 0:
            return False
    return True


def _stamp(conn, version: str):
    if conn.engine == "postgres":
        from migrations.pg_ddl import pg_execute

        pg_execute(
            conn,
            "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s)",
            (version, _now()),
        )
    else:
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, _now()),
        )


def _clear_migration_bookkeeping(conn):
    """Delete only schema_migrations rows — never DROP user tables or data."""
    if conn.engine == "postgres":
        from migrations.pg_ddl import pg_execute

        pg_execute(conn, "DELETE FROM schema_migrations")
    else:
        conn.execute("DELETE FROM schema_migrations")


def _repair_false_baseline_stamp(conn, applied):
    """If 001 is stamped but base tables are missing on an empty DB, clear ledger."""
    if "001_baseline" not in applied:
        return applied

    missing = [t for t in missing_baseline_tables(conn) if t != "schema_migrations"]
    if not missing:
        return applied

    if not _database_is_empty_of_app_data(conn):
        raise MigrationBootstrapError(
            "001_baseline is marked applied but required tables are missing "
            f"({', '.join(missing)}), and the database is not empty. "
            "Refusing automatic repair to avoid damaging existing data."
        )

    logger.error(
        "False migration stamp on empty database: 001_baseline recorded but tables "
        "missing (%s). Clearing schema_migrations only, then re-running baseline.",
        ", ".join(missing),
    )
    print(
        "REPAIR: empty database has false 001_baseline stamp; clearing "
        "schema_migrations rows and re-applying baseline.",
        file=sys.stderr,
    )
    _clear_migration_bookkeeping(conn)
    conn.commit()
    return set()


def _acquire_lock(conn):
    """Session-level advisory lock (survives commits; does not require autocommit)."""
    if conn.engine == "postgres":
        from migrations.pg_ddl import pg_execute

        pg_execute(conn, "SELECT pg_advisory_lock(%s)", (872364001,))
        conn.commit()


def _release_lock(conn):
    if conn.engine == "postgres":
        from migrations.pg_ddl import pg_execute

        try:
            pg_execute(conn, "SELECT pg_advisory_unlock(%s)", (872364001,))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass


def _expected_versions():
    versions = []
    for module_name in MIGRATION_MODULES:
        mod = import_module(module_name)
        versions.append(mod.VERSION)
    return versions


def log_migration_state(applied):
    """Safe always-on summary: env, engine, postgres flag, migration versions. No secrets."""
    expected = _expected_versions()
    applied_ordered = [v for v in expected if v in applied]
    pending = [v for v in expected if v not in applied]
    postgres_active = config.DB_ENGINE == "postgres" and bool(config.DATABASE_URL)
    latest = applied_ordered[-1] if applied_ordered else "none"
    message = (
        "Migration state: "
        f"app_env={config.APP_ENV} engine={config.DB_ENGINE} "
        f"postgres_active={'true' if postgres_active else 'false'} "
        f"latest={latest} "
        f"applied={','.join(applied_ordered) or 'none'} "
        f"pending={','.join(pending) or 'none'}"
    )
    logger.info(message)
    print(message, file=sys.stderr)


def _verify_baseline_on_fresh_connection():
    """Post-commit check: tables must be visible on a new connection."""
    verify_conn = connect()
    try:
        verify_baseline_tables(verify_conn)
    finally:
        verify_conn.close()


def _apply_migration(conn, mod):
    """One migration, one transaction: DDL → verify → stamp → commit (or rollback)."""
    version = mod.VERSION
    try:
        if conn.engine == "postgres":
            mod.upgrade_postgres(conn)
        else:
            mod.upgrade_sqlite(conn)

        if version == "001_baseline":
            verify_baseline_tables(conn)

        _stamp(conn, version)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise

    # After successful commit only — other sessions must see baseline tables.
    if version == "001_baseline":
        _verify_baseline_on_fresh_connection()


def apply_pending_migrations():
    """Run only unapplied forward migrations. Safe for production startup."""
    if config.ALLOW_DESTRUCTIVE_DB_RESET and config.APP_ENV in {"production", "staging"}:
        print(
            "FATAL: Refusing to run migrations with ALLOW_DESTRUCTIVE_DB_RESET "
            "in production/staging.",
            file=sys.stderr,
        )
        sys.exit(1)

    conn = connect()
    try:
        # Runner owns transaction mode. Never leave this True during migrations.
        if conn.engine == "postgres" and hasattr(conn._raw, "autocommit"):
            if conn._raw.autocommit:
                conn._raw.autocommit = False

        _acquire_lock(conn)
        _ensure_migrations_table(conn)
        conn.commit()

        applied = _applied_versions(conn)
        # Reading applied versions opens a transaction; commit before repair/apply.
        conn.commit()

        applied = _repair_false_baseline_stamp(conn, applied)

        if "001_baseline" in applied:
            missing = [t for t in missing_baseline_tables(conn) if t != "schema_migrations"]
            if missing:
                raise MigrationBootstrapError(
                    "001_baseline is marked applied but required tables are still "
                    f"missing: {', '.join(missing)}"
                )
            conn.commit()

        for module_name in MIGRATION_MODULES:
            mod = import_module(module_name)
            version = mod.VERSION
            if version in applied:
                continue
            logger.info("Applying migration %s", version)
            print(f"Applying migration {version}", file=sys.stderr)
            _apply_migration(conn, mod)
            applied.add(version)
            logger.info("Applied migration %s", version)
            print(f"Applied migration {version}", file=sys.stderr)

        verify_baseline_tables(conn)
        conn.commit()
        log_migration_state(applied)
    except MigrationBootstrapError:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            _release_lock(conn)
        except Exception:
            pass
        conn.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config.validate_database_config()
    try:
        apply_pending_migrations()
    except MigrationBootstrapError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(1)
    print("Migrations complete.", file=sys.stderr)


if __name__ == "__main__":
    main()
