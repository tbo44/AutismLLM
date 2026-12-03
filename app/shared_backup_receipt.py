"""Opt-in, dedicated PostgreSQL receipt transport. No GitHub or filesystem writes.

Provisioning is an operator action, never a side effect of reading or publishing.
Reader and writer credentials are deliberately not interchangeable.
"""
import os
import re

import psycopg

from app.github_backup_status import read_record, validate_record

TABLE = "maya_backup_receipt.receipt"
SAFE_ERROR = "Shared workspace backup receipt unavailable."


def _backend():
    backend = os.environ.get("GITHUB_BACKUP_RECEIPT_BACKEND", "local")
    if backend not in ("local", "postgres"):
        raise ValueError(SAFE_ERROR)
    return backend


def _configuration(access):
    origin = os.environ.get("GITHUB_BACKUP_ORIGIN", "")
    repository = os.environ.get("GITHUB_BACKUP_REPOSITORY", "")
    branch = os.environ.get("GITHUB_BACKUP_BRANCH", "")
    dsn = os.environ.get(f"GITHUB_BACKUP_RECEIPT_{access}_DATABASE_URL", "")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", origin)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or branch != "main" or not dsn.strip()):
        raise ValueError(SAFE_ERROR)
    return (origin, repository, branch), dsn


def _connect(dsn, *, readonly):
    return psycopg.connect(
        dsn, connect_timeout=3,
        options=("-c statement_timeout=3000 -c lock_timeout=1000 "
                 "-c synchronous_commit=on "
                 f"-c default_transaction_read_only={'on' if readonly else 'off'}"),
    )


def read_dashboard_record(path):
    """SELECT only, bounded timeout, no fallback from shared to a local receipt."""
    if _backend() == "local":
        return read_record(path), "Source: local workspace receipt."
    try:
        binding, dsn = _configuration("READ")
        with _connect(dsn, readonly=True) as connection:
            # Reject accidentally supplied owner/writer credentials, even though
            # this transaction itself is read-only.
            unsafe = connection.execute(
                """SELECT r.rolsuper OR r.rolcreaterole OR r.rolbypassrls
                          OR pg_has_role(c.relowner, 'USAGE')
                          OR has_table_privilege(%s, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
                          OR has_any_column_privilege(%s, 'INSERT,UPDATE,REFERENCES')
                   FROM pg_roles r, pg_class c
                   WHERE r.rolname = current_user AND c.oid = %s::regclass""",
                (TABLE, TABLE, TABLE),
            ).fetchone()
            if not unsafe or unsafe[0]:
                raise ValueError(SAFE_ERROR)
            row = connection.execute(
                f"""SELECT outcome, success_at, workspace_commit, remote_tip,
                           failure_at, failure_category
                    FROM {TABLE}
                    WHERE singleton AND origin = %s AND repository = %s AND branch = %s""",
                binding,
            ).fetchone()
        if row is None or row[0] is None:
            raise FileNotFoundError
        outcome, success_at, workspace_commit, remote_tip, failure_at, category = row
        raw = {
            "version": 1, "outcome": outcome,
            "last_success": None if success_at is None else {
                "at": success_at.isoformat(), "workspace_commit": workspace_commit,
                "remote_tip": remote_tip,
            },
            "last_failure": None if failure_at is None else {
                "at": failure_at.isoformat(), "category": category,
            },
        }
        return validate_record(raw), "Source: shared workspace receipt (read-only)."
    except FileNotFoundError:
        raise
    except Exception:
        # Connection exceptions can include passwords, hosts and DSNs.
        raise ValueError(SAFE_ERROR) from None


def publish_record(path, *, repository, branch="main"):
    """Publish only the watcher's latest verified outcome, not deployment HEAD.

    Database retains prior success/failure across workspace disk replacement.
    Older delayed events cannot overwrite a newer outcome. Never create schema.
    """
    if _backend() == "local":
        return
    try:
        binding, dsn = _configuration("WRITE")
        if binding[1:] != (repository, branch):
            raise ValueError(SAFE_ERROR)
        record = read_record(path)
        event = record["last_" + record["outcome"]]
        if record["outcome"] == "success":
            assignment = """outcome = 'success', success_at = %s,
                            workspace_commit = %s, remote_tip = %s"""
            values = (event["at"], event["workspace_commit"], event["remote_tip"])
        else:
            assignment = "outcome = 'failure', failure_at = %s, failure_category = %s"
            values = (event["at"], event["category"])
        with _connect(dsn, readonly=False) as connection:
            result = connection.execute(
                f"""UPDATE {TABLE} SET {assignment}
                    WHERE singleton AND origin = %s AND repository = %s AND branch = %s
                      AND %s::timestamptz <= clock_timestamp()
                      AND (GREATEST(success_at, failure_at) IS NULL
                           OR GREATEST(success_at, failure_at) < %s::timestamptz)""",
                (*values, *binding, event["at"], event["at"]),
            )
            if result.rowcount == 0:
                # A duplicate/older event is harmless; a wrong binding is not.
                found = connection.execute(
                    f"""SELECT 1 FROM {TABLE}
                        WHERE singleton AND origin = %s AND repository = %s AND branch = %s""",
                    binding,
                ).fetchone()
                if found is None:
                    raise ValueError(SAFE_ERROR)
    except Exception:
        raise ValueError(SAFE_ERROR) from None
