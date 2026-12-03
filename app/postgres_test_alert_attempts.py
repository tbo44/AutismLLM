"""Shared retry protection on explicitly configured PostgreSQL.

Schema is installed by the operator, never by application startup. Transactions
end before external delivery; ambiguous ownership is never reclaimed.
"""
import os
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from app.test_alert_attempts import AttemptCapacityError, TestAlertAttemptStore


class PostgresTestAlertAttemptStore:
    def __init__(self, database_url: str, ttl: float = 86400, limit: int = 1024):
        if not database_url.strip():
            raise ValueError("TEST_ALERT_ATTEMPTS_DATABASE_URL is required for PostgreSQL.")
        self._database_url = database_url
        self.ttl = ttl
        self.limit = limit

    def _connect(self):
        try:
            return psycopg.connect(
                self._database_url, connect_timeout=5,
                options="-c statement_timeout=5000 -c lock_timeout=5000 -c synchronous_commit=on",
            )
        except Exception:
            # Do not expose connection strings/credentials in HTTP or log traces.
            raise RuntimeError("Shared test-email storage connection failed.") from None

    @staticmethod
    def _lock(connection):
        # Serialize the capacity check + insert across ALL keys and instances.
        # The lock is released at commit, before any mail service is called.
        connection.execute(
            "LOCK TABLE public.maya_test_alert_attempts IN SHARE ROW EXCLUSIVE MODE"
        )

    def check_ready(self):
        """Probe the required schema and runtime permissions without changing claims."""
        try:
            with self._connect() as connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute(
                    """SELECT key, state, result, completed_at
                       FROM public.maya_test_alert_attempts LIMIT 0"""
                )
                writable = connection.execute(
                    """SELECT NOT pg_is_in_recovery()
                              AND current_setting('default_transaction_read_only') = 'off'"""
                ).fetchone()[0]
                # Check each permission: a comma list means ANY, not ALL.
                permissions = connection.execute(
                    """SELECT bool_and(has_table_privilege(
                           'public.maya_test_alert_attempts', privilege))
                       FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE'])
                           AS required(privilege)"""
                ).fetchone()[0]
                if not (writable and permissions):
                    raise RuntimeError
        except Exception:
            raise RuntimeError("Shared test-email retry storage is unavailable.") from None

    def claim(self, key: str) -> bool:
        with self._connect() as connection:
            self._lock(connection)
            connection.execute(
                """DELETE FROM public.maya_test_alert_attempts
                   WHERE state = 'completed'
                   AND completed_at <= (
                       SELECT EXTRACT(EPOCH FROM clock_timestamp()) - %s
                   )""",
                (self.ttl,),
            )
            if connection.execute(
                "SELECT 1 FROM public.maya_test_alert_attempts WHERE key = %s", (key,),
            ).fetchone():
                return False
            count = connection.execute(
                """SELECT COUNT(*) FROM (
                       SELECT 1 FROM public.maya_test_alert_attempts
                       WHERE state != 'archived' LIMIT %s
                   ) AS retained""",
                (max(0, self.limit),),
            ).fetchone()[0]
            if count >= self.limit:
                raise AttemptCapacityError
            connection.execute(
                "INSERT INTO public.maya_test_alert_attempts (key, state) VALUES (%s, 'pending')",
                (key,),
            )
            return True

    def read(self, key: str):
        with self._connect() as connection:
            row = connection.execute(
                "SELECT state, result FROM public.maya_test_alert_attempts WHERE key = %s",
                (key,),
            ).fetchone()
            if row is None:
                raise RuntimeError("Test email attempt disappeared.")
            return row

    def finish(self, key: str, result: dict):
        with self._connect() as connection:
            updated = connection.execute(
                """UPDATE public.maya_test_alert_attempts
                   SET state = 'completed', result = %s,
                       completed_at = EXTRACT(EPOCH FROM clock_timestamp())
                   WHERE key = %s AND state = 'pending'""",
                (Jsonb(result), key),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Test email ownership was lost before recording its result.")

    def mark_uncertain(self, key: str):
        with self._connect() as connection:
            connection.execute(
                """UPDATE public.maya_test_alert_attempts
                   SET state = 'uncertain' WHERE key = %s AND state = 'pending'""",
                (key,),
            )

    def review(self):
        with self._connect() as connection:
            connection.execute("SET TRANSACTION READ ONLY")
            # All three subqueries share one statement snapshot. Only unresolved
            # records cross the wire; permanent archives stay in PostgreSQL.
            attempts, retained, archived = connection.execute(
                """SELECT
                       (SELECT COALESCE(jsonb_agg(
                           jsonb_build_object('key', key, 'state', state) ORDER BY key
                       ), '[]'::jsonb)
                        FROM public.maya_test_alert_attempts
                        WHERE state IN ('pending', 'uncertain')),
                       (SELECT COUNT(*) FROM public.maya_test_alert_attempts
                        WHERE state != 'archived'),
                       (SELECT COUNT(*) FROM public.maya_test_alert_attempts
                        WHERE state = 'archived')"""
            ).fetchone()
        return {
            "attempts": attempts,
            "retained": retained,
            "archived": archived,
            "limit": self.limit,
        }

    def history(
        self, limit: int = 25, offset: int = 0,
        attempt_key: str | None = None, resolution: str | None = None,
    ):
        """Read permanent archives from a consistent, read-only snapshot."""
        where = "state = 'archived'"
        params = []
        if attempt_key is not None:
            where += " AND key = %s"
            params.append(attempt_key)
        if resolution is not None:
            where += " AND result->>'resolution' = %s"
            params.append(resolution)
        with self._connect() as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            total = connection.execute(
                f"SELECT COUNT(*) FROM public.maya_test_alert_attempts WHERE {where}", params,
            ).fetchone()[0]
            rows = connection.execute(
                f"""SELECT key, result FROM public.maya_test_alert_attempts
                   WHERE {where} ORDER BY key LIMIT %s OFFSET %s""",
                (*params, limit, offset),
            ).fetchall()
        return {
            "attempts": [{"key": key, **result} for key, result in rows],
            "total": total, "limit": limit, "offset": offset,
        }

    def resolve(self, key: str, resolution: str):
        with self._connect() as connection:
            row = connection.execute(
                """SELECT state, result FROM public.maya_test_alert_attempts
                   WHERE key = %s FOR UPDATE""", (key,),
            ).fetchone()
            if row is None:
                raise KeyError(key)
            if row[0] == "archived":
                return row[1]
            if row[0] not in ("pending", "uncertain"):
                raise ValueError("Only unresolved attempts can be archived.")
            timestamp = connection.execute(
                "SELECT EXTRACT(EPOCH FROM clock_timestamp())::double precision"
            ).fetchone()[0]
            result = {"resolution": resolution, "resolved_at": timestamp, "inbox_checked": True}
            connection.execute(
                """UPDATE public.maya_test_alert_attempts
                   SET state = 'archived', result = %s WHERE key = %s""",
                (Jsonb(result), key),
            )
            return result


def create_test_alert_attempt_store():
    """Explicit opt-in only; unrelated DATABASE_URL must not switch storage."""
    backend = os.environ.get("TEST_ALERT_ATTEMPTS_BACKEND", "sqlite").strip().lower()
    if backend == "sqlite":
        return TestAlertAttemptStore(
            Path(os.environ.get("TEST_ALERT_ATTEMPTS_PATH", "logs/test_alert_attempts.sqlite3"))
        )
    if backend == "postgres":
        return PostgresTestAlertAttemptStore(
            os.environ.get("TEST_ALERT_ATTEMPTS_DATABASE_URL", "")
        )
    raise ValueError("TEST_ALERT_ATTEMPTS_BACKEND must be sqlite or postgres.")
