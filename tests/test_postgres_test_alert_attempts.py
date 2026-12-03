"""Real isolated PostgreSQL; separate disks/processes; EVERY delivery mocked."""
import asyncio
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
import re

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app import main
from app.postgres_test_alert_attempts import (
    PostgresTestAlertAttemptStore, create_test_alert_attempt_store,
)
from app.test_alert_attempts import AttemptCapacityError, TestAlertAttemptStore
from scripts.import_test_alert_attempts import import_attempts


SCHEMA = Path(__file__).resolve().parents[1] / "scripts/test_alert_attempts_schema.sql"
RESULT = {"sent": True, "configured": True, "error": None}

@pytest.fixture(autouse=True)
def never_deliver(monkeypatch):
    """No readiness or integration test may use a real email transport."""
    mailer = Mock(side_effect=AssertionError("Unexpected email delivery"))
    monkeypatch.setattr(main.notifications, "send_test_alert", mailer)
    return mailer


@pytest.fixture(scope="module")
def postgres_url(tmp_path_factory):
    """Never use an application database or a configured connection secret."""
    if not all(shutil.which(command) for command in ("initdb", "pg_ctl")):
        pytest.skip("PostgreSQL server binaries required for isolated integration tests")
    root = tmp_path_factory.mktemp("alert-pg")
    data, socket = root / "data", root / "socket"
    socket.mkdir()
    subprocess.run(
        ["initdb", "-D", str(data), "-A", "trust", "-U", "alert_test"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["pg_ctl", "-D", str(data), "-l", str(root / "server.log"),
         "-o", f"-k {socket} -h '' -F", "-w", "start"],
        check=True, capture_output=True,
    )
    try:
        # Local socket only; generated test database, no credentials or network.
        yield f"host={socket} dbname=postgres user=alert_test"
    finally:
        subprocess.run(
            ["pg_ctl", "-D", str(data), "-m", "immediate", "-w", "stop"],
            check=True, capture_output=True,
        )


@pytest.fixture
def store(postgres_url):
    with psycopg.connect(postgres_url) as connection:
        connection.execute("DROP TABLE IF EXISTS public.maya_test_alert_attempts")
        connection.execute(SCHEMA.read_text())
    return PostgresTestAlertAttemptStore(postgres_url)


def test_readiness_preserves_all_claims_and_does_not_send(store, never_deliver):
    for key in ("pending", "uncertain", "completed", "archived"):
        store.claim(key)
    store.mark_uncertain("uncertain")
    store.finish("completed", RESULT)
    store.resolve("archived", "unknown")
    store.ttl = -1
    before = {key: store.read(key) for key in ("pending", "uncertain", "completed", "archived")}
    store.check_ready()
    store.check_ready()
    assert before == {key: store.read(key) for key in before}
    never_deliver.assert_not_called()


@pytest.mark.parametrize("failure", ["missing_table", "missing_column", "permissions", "read_only"])
def test_readiness_detects_unusable_schema_and_permissions(
    store, postgres_url, failure, monkeypatch,
):
    with psycopg.connect(postgres_url) as connection:
        if failure == "missing_table":
            connection.execute("DROP TABLE public.maya_test_alert_attempts")
        elif failure == "missing_column":
            connection.execute("ALTER TABLE public.maya_test_alert_attempts DROP COLUMN completed_at CASCADE")
        elif failure == "permissions":
            connection.execute("DROP ROLE IF EXISTS readiness_reader")
            connection.execute("CREATE ROLE readiness_reader")
            connection.execute("GRANT SELECT ON public.maya_test_alert_attempts TO readiness_reader")
    if failure in ("permissions", "read_only"):
        monkeypatch.setattr(
            store, "_connect", lambda: psycopg.connect(
                postgres_url, options=(
                    "-c role=readiness_reader" if failure == "permissions"
                    else "-c default_transaction_read_only=on"
                ),
            ),
        )
    with pytest.raises(RuntimeError, match="^Shared test-email retry storage is unavailable.$"):
        store.check_ready()


def test_readiness_connection_errors_are_redacted(monkeypatch, caplog):
    secret_detail = "postgresql://private-user:private-password@private-host/private-db"
    monkeypatch.setattr(psycopg, "connect", Mock(side_effect=OSError(secret_detail)))
    store = PostgresTestAlertAttemptStore(secret_detail)
    with pytest.raises(RuntimeError) as error:
        store.check_ready()
    assert secret_detail not in str(error.value)
    assert secret_detail not in caplog.text


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
@pytest.mark.parametrize("ready", [True, False])
def test_admin_storage_readiness_is_separate_safe_and_authenticated(
    monkeypatch, tmp_path, backend, ready, never_deliver,
):
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "storage-admin-test")
    path = tmp_path / "local.sqlite3"
    store = (
        TestAlertAttemptStore(path) if backend == "sqlite"
        else PostgresTestAlertAttemptStore("not-used-by-mocked-check")
    )
    check = Mock(side_effect=None if ready else RuntimeError("private connection details"))
    monkeypatch.setattr(store, "check_ready", check)
    monkeypatch.setattr(main, "_test_alert_store", store)
    monkeypatch.setattr(main, "_read_feedback_log", lambda **kwargs: [])
    monkeypatch.setattr(main, "_read_questions_stats", lambda: {
        "top_sources": [], "questions_7d": 0, "total_questions": 0,
    })
    monkeypatch.setattr(main, "_read_kb_health", lambda: {
        "email_alerts": {"configured": True, "throttled": True},
    })
    with closing(TestClient(main.app)) as client:
        assert client.get("/admin/alerts/test/storage").status_code == 401
        check.assert_not_called()
        assert client.get("/health").json() == {"status": "ok"}
        check.assert_not_called()
        headers = {"X-Admin-Token": "storage-admin-test"}
        response = client.get("/admin/alerts/test/storage", headers=headers)
        assert response.status_code == (200 if ready else 503)
        assert response.json()["backend"] == backend
        assert response.json()["ready"] is ready
        assert response.headers["cache-control"] == "no-store"
        client.cookies.set(main._ADMIN_COOKIE_NAME, main._new_admin_session())
        assert client.get("/admin/alerts/test/storage").status_code == response.status_code
        dashboard = client.get("/admin", headers=headers)
        assert dashboard.status_code == 200
        assert "Test-email retry protection" in dashboard.text
        assert ("Ready" if ready else "Do not start a new test-email attempt") in dashboard.text
        assert ("SQLite" if backend == "sqlite" else "PostgreSQL") in dashboard.text
        assert 'id="emailAlertStatus"' in dashboard.text
        assert "throttled until" in dashboard.text
        assert "private connection details" not in response.text + dashboard.text
        # Parse the final Python-rendered JavaScript, not the template source.
        script, = re.findall(r"<script\b[^>]*>(.*?)</script>", dashboard.text, re.DOTALL)
        parsed = subprocess.run(["node", "--check"], input=script, text=True, capture_output=True)
        assert parsed.returncode == 0, parsed.stderr
    assert not path.exists()  # PostgreSQL never falls back to a local store.
    never_deliver.assert_not_called()


def test_local_readiness_does_not_claim_or_prune(tmp_path):
    store = TestAlertAttemptStore(tmp_path / "attempts.sqlite3")
    store.check_ready()
    assert store.review()["retained"] == 0
    store.claim("completed")
    store.finish("completed", RESULT)
    store.ttl = -1
    store.check_ready()
    assert store.read("completed") == ("completed", RESULT)


def test_read_only_history_paginates_original_archives(store, monkeypatch):
    delivery = Mock()
    monkeypatch.setattr(main.notifications, "send_test_alert", delivery)
    expected = []
    for key, outcome in [("c-history", "unknown"), ("a-history", "delivered"), ("b-history", "not_found")]:
        store.claim(key)
        result = store.resolve(key, outcome)
        assert store.resolve(key, "unknown") == result
        expected.append({"key": key, **result})
    expected.sort(key=lambda row: row["key"])
    store.claim("pending-history")
    store.claim("completed-history")
    store.finish("completed-history", RESULT)
    before = store.review()
    restarted = PostgresTestAlertAttemptStore(store._database_url, ttl=-1)
    for offset, rows in [(0, expected[:2]), (2, expected[2:]), (4, [])]:
        assert restarted.history(2, offset) == {
            "attempts": rows, "total": 3, "limit": 2, "offset": offset,
        }
    assert store.review() == before
    assert store.read("completed-history") == ("completed", RESULT)
    for row in expected:
        assert not store.claim(row["key"])
        assert store.read(row["key"]) == ("archived", {k: v for k, v in row.items() if k != "key"})
    delivery.assert_not_called()


def test_history_filters_preserve_original_reviews_and_claims(store, never_deliver):
    originals = []
    for key, outcome in [
        ("a-review", "delivered"), ("b-review", "unknown"), ("c-review", "delivered"),
        ("d-review", "not_found"), ("e-review", "delivered"), ("literal_%'--", "unknown"),
    ]:
        store.claim(key)
        result = store.resolve(key, outcome)
        assert store.resolve(key, "not_found") == result
        originals.append({"key": key, **result})
    store.claim("pending-review")
    store.claim("completed-review")
    store.finish("completed-review", RESULT)
    before = {key: store.read(key) for key in [
        *(row["key"] for row in originals), "pending-review", "completed-review",
    ]}
    restarted = PostgresTestAlertAttemptStore(store._database_url, ttl=-1)
    cases = [
        ({}, originals),
        ({"attempt_key": "c-review"}, [originals[2]]),
        ({"attempt_key": "review"}, []),
        ({"attempt_key": "C-review"}, []),
        ({"attempt_key": "missing-review"}, []),
        ({"attempt_key": "pending-review"}, []),
        ({"attempt_key": "completed-review"}, []),
        ({"attempt_key": "literal_%'--"}, [originals[5]]),
        ({"attempt_key": "' OR 1=1 --"}, []),
        ({"resolution": "delivered"}, originals[::2][:3]),
        ({"resolution": "not_found"}, [originals[3]]),
        ({"resolution": "unknown"}, [originals[1], originals[5]]),
        ({"attempt_key": "a-review", "resolution": "delivered"}, [originals[0]]),
        ({"attempt_key": "a-review", "resolution": "unknown"}, []),
    ]
    for filters, matches in cases:
        for offset in (0, 2, 4, 8):
            assert restarted.history(2, offset, **filters) == {
                "attempts": matches[offset:offset + 2], "total": len(matches),
                "offset": offset, "limit": 2,
            }
    assert {key: store.read(key) for key in before} == before
    for row in originals:
        assert not restarted.claim(row["key"])
        assert store.read(row["key"]) == ("archived", {
            k: v for k, v in row.items() if k != "key"
        })
    never_deliver.assert_not_called()


def _worker(url, disk, mode, pipe, start=None, key="independent-attempt", limit=1024):
    """Fresh interpreter and private filesystem, but the same durable database."""
    os.chdir(disk)
    os.environ["ADMIN_CRAWL_TOKEN"] = "mock-test-token"
    os.environ["TEST_ALERT_ATTEMPTS_BACKEND"] = "postgres"
    os.environ["TEST_ALERT_ATTEMPTS_DATABASE_URL"] = url
    os.environ["TEST_ALERT_ATTEMPTS_PATH"] = str(Path(disk) / "unused.sqlite3")
    main._test_alert_store = create_test_alert_attempt_store()
    main._test_alert_store.limit = limit
    main._TEST_ALERT_RETRY_WAIT = 3 if mode == "send" else 0

    def delivery():
        pipe.send("delivery")
        time.sleep(0.15)
        return {**RESULT, "sent": mode != "not_sent"}

    mock = Mock(side_effect=delivery)
    main.notifications.send_test_alert = mock
    if mode == "crash":
        main._test_alert_store.finish = lambda *args: os._exit(17)
    if mode in ("record_failure", "record_and_uncertainty"):
        main._test_alert_store.finish = Mock(side_effect=OSError("mock result write failed"))
    if mode == "record_and_uncertainty":
        main._test_alert_store.mark_uncertain = Mock(side_effect=OSError("mock write failed"))
    if start is not None:
        assert start.wait(10)

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            response = await client.post("/admin/alerts/test", headers={
                "Authorization": "Bearer mock-test-token", "Idempotency-Key": key,
            })
            if mode == "replay":
                mock.assert_not_called()
            pipe.send((response.status_code, response.json()))

    asyncio.run(scenario())
    assert not Path(os.environ["TEST_ALERT_ATTEMPTS_PATH"]).exists()


def run_workers(url, tmp_path, modes, keys=None, limit=1024):
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    workers, readers = [], []
    for index, mode in enumerate(modes):
        disk = tmp_path / f"disk-{index}-{time.monotonic_ns()}"
        disk.mkdir()
        reader, writer = context.Pipe(duplex=False)
        worker = context.Process(
            target=_worker,
            args=(url, str(disk), mode, writer, start,
                  keys[index] if keys else "independent-attempt", limit),
        )
        workers.append(worker)
        readers.append(reader)
        worker.start()
        writer.close()
    start.set()
    try:
        for worker, mode in zip(workers, modes):
            worker.join(20)
            assert worker.exitcode == (17 if mode == "crash" else 0)
        messages = []
        for reader in readers:
            while reader.poll():
                try:
                    messages.append(reader.recv())
                except EOFError:
                    break
        return messages
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        for reader in readers:
            reader.close()


def test_independent_disks_atomically_deliver_once(store, postgres_url, tmp_path):
    messages = run_workers(postgres_url, tmp_path, ["send", "send"])
    assert messages.count("delivery") == 1
    assert messages.count((200, RESULT)) == 2
    assert store.read("independent-attempt") == ("completed", RESULT)


@pytest.mark.parametrize("mode", ["send", "not_sent"])
def test_completed_result_survives_replacement_instance(store, postgres_url, tmp_path, mode):
    result = {**RESULT, "sent": mode != "not_sent"}
    assert run_workers(postgres_url, tmp_path, [mode]) == ["delivery", (200, result)]
    assert run_workers(postgres_url, tmp_path, ["replay"]) == [(200, result)]


@pytest.mark.parametrize("mode,state", [
    ("crash", "pending"), ("record_failure", "uncertain"),
    ("record_and_uncertainty", "pending"),
])
def test_ambiguous_delivery_never_reclaimed(store, postgres_url, tmp_path, mode, state):
    messages = run_workers(postgres_url, tmp_path, [mode])
    assert messages.count("delivery") == 1
    assert store.read("independent-attempt") == (state, None)
    # Even beyond TTL and in a new instance, the original key cannot resend.
    store.ttl = -1
    assert not store.claim("independent-attempt")
    messages = run_workers(postgres_url, tmp_path, ["replay"])
    assert len(messages) == 1
    assert messages[0][0] == 409
    assert "will not be resent" in messages[0][1]["detail"]


def test_capacity_is_atomic_across_different_keys(store, postgres_url, tmp_path):
    messages = run_workers(
        postgres_url, tmp_path, ["send", "send"],
        keys=["capacity-key-one", "capacity-key-two"], limit=1,
    )
    assert messages.count("delivery") == 1
    assert sorted(message[0] for message in messages if isinstance(message, tuple)) == [200, 503]
    assert store.review()["retained"] == 1


def test_archived_keys_stay_protected_and_late_finish_cannot_overwrite(store, postgres_url, tmp_path):
    store.limit = 1
    assert store.claim("independent-attempt")
    with pytest.raises(AttemptCapacityError):
        store.claim("different-key")
    review = store.review()
    assert review["attempts"] == [{"key": "independent-attempt", "state": "pending"}]
    result = store.resolve("independent-attempt", "unknown")
    assert store.resolve("independent-attempt", "delivered") == result
    with pytest.raises(RuntimeError):
        store.finish("independent-attempt", RESULT)
    store.mark_uncertain("independent-attempt")
    store.ttl = -1
    assert store.claim("different-key")
    assert not store.claim("independent-attempt")
    assert store.read("independent-attempt") == ("archived", result)
    assert store.review()["archived"] == 1
    assert run_workers(postgres_url, tmp_path, ["replay"])[0][0] == 409


def test_only_completed_results_expire_using_database_clock(store):
    store.claim("completed-key")
    store.finish("completed-key", RESULT)
    store.claim("uncertain-key")
    store.mark_uncertain("uncertain-key")
    store.claim("pending-key")
    store.claim("archived-key")
    store.resolve("archived-key", "not_found")
    store.ttl = -1
    assert store.claim("completed-key")
    for key in ("pending-key", "uncertain-key", "archived-key"):
        assert not store.claim(key)


def test_large_archive_review_and_claim_use_filtered_indexes(
    store, postgres_url, monkeypatch, never_deliver,
):
    """A large permanent archive never becomes a Python list or a claim scan."""
    archives = 100_000
    with psycopg.connect(postgres_url) as connection:
        connection.execute(
            """INSERT INTO public.maya_test_alert_attempts (key, state, result, completed_at)
               SELECT 'archive-' || lpad(i::text, 6, '0'), 'archived',
                      jsonb_build_object('resolution', 'unknown', 'inbox_checked', true,
                                         'resolved_at', 1, 'padding', repeat('x', 512)), 0
               FROM generate_series(1, %s) AS i""",
            (archives,),
        )
        connection.execute(
            """INSERT INTO public.maya_test_alert_attempts (key, state, result, completed_at)
               SELECT 'expired-' || i::text, 'completed', %s, 0
               FROM generate_series(1, 250) AS i""",
            (psycopg.types.json.Jsonb(RESULT),),
        )
        connection.execute(
            """INSERT INTO public.maya_test_alert_attempts (key, state, result, completed_at)
               VALUES ('recent-result', 'completed', %s,
                       EXTRACT(EPOCH FROM clock_timestamp())),
                      ('pending-review', 'pending', NULL, NULL),
                      ('uncertain-review', 'uncertain', NULL, NULL)""",
            (psycopg.types.json.Jsonb(RESULT),),
        )
    # Permit index-only scans and give the planner realistic archive statistics.
    with psycopg.connect(postgres_url, autocommit=True) as connection:
        connection.execute("VACUUM ANALYZE public.maya_test_alert_attempts")

    queries = []
    connect = store._connect

    class NoBulkFetch:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchone(self):
            return self.cursor.fetchone()

        def fetchall(self):
            pytest.fail("Operational review/claim must not fetch every archive into Python")

    class TracedConnection:
        def __init__(self):
            self.connection = connect()

        def __enter__(self):
            self.connection.__enter__()
            return self

        def __exit__(self, *args):
            return self.connection.__exit__(*args)

        def execute(self, query, params=None):
            queries.append((query, params))
            return NoBulkFetch(self.connection.execute(query, params))

    monkeypatch.setattr(store, "_connect", TracedConnection)
    assert store.review() == {
        "attempts": [
            {"key": "pending-review", "state": "pending"},
            {"key": "uncertain-review", "state": "uncertain"},
        ],
        "retained": 253, "archived": archives, "limit": store.limit,
    }
    review_query = queries[-1]
    store.limit = 4
    assert store.claim("new-attempt")
    claim_queries = queries[:]
    assert store.read("recent-result") == ("completed", RESULT)
    assert store.read("archive-000001")[0] == "archived"
    assert not store.claim("archive-000001")
    with pytest.raises(AttemptCapacityError):
        store.claim("over-capacity")
    assert store.review()["archived"] == archives
    with psycopg.connect(postgres_url) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM public.maya_test_alert_attempts WHERE key LIKE 'expired-%%'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM public.maya_test_alert_attempts WHERE state = 'archived'"
        ).fetchone()[0] == archives

        def index_names(query):
            sql, params = query
            plan = connection.execute("EXPLAIN (FORMAT JSON) " + sql, params).fetchone()[0]

            def collect(node):
                if isinstance(node, dict):
                    yield node
                    for value in node.values():
                        yield from collect(value)
                elif isinstance(node, list):
                    for value in node:
                        yield from collect(value)

            return {node.get("Index Name") for node in collect(plan)}

        delete_query = next(q for q in claim_queries if q[0].lstrip().startswith("DELETE"))
        count_query = next(q for q in claim_queries if "AS retained" in q[0])
        assert "maya_test_alert_completed_idx" in index_names(delete_query)
        assert "maya_test_alert_retained_idx" in index_names(count_query)
        review_indexes = index_names(review_query)
        assert "maya_test_alert_unresolved_idx" in review_indexes
        assert "maya_test_alert_retained_idx" in review_indexes
    never_deliver.assert_not_called()


def test_concurrent_capacity_with_large_permanent_archive(store, postgres_url, tmp_path):
    with psycopg.connect(postgres_url) as connection:
        connection.execute(
            """INSERT INTO public.maya_test_alert_attempts (key, state, result)
               SELECT 'protected-' || i::text, 'archived', '{"resolution":"unknown"}'::jsonb
               FROM generate_series(1, 100000) AS i"""
        )
        connection.execute("ANALYZE public.maya_test_alert_attempts")
    messages = run_workers(
        postgres_url, tmp_path, ["send", "send"],
        keys=["capacity-large-one", "capacity-large-two"], limit=1,
    )
    assert messages.count("delivery") == 1
    assert sorted(message[0] for message in messages if isinstance(message, tuple)) == [200, 503]
    assert store.review()["archived"] == 100_000
    assert store.review()["retained"] == 1


def test_existing_database_index_upgrade_preserves_claims(store, postgres_url):
    assert store.claim("protected-upgrade")
    original = store.resolve("protected-upgrade", "unknown")
    script = SCHEMA.with_name("test_alert_attempts_indexes.sql").read_text()
    statements = [statement.strip() for statement in script.split(";") if statement.strip()]
    with psycopg.connect(postgres_url, autocommit=True) as connection:
        for name in ("retained", "unresolved", "completed", "archived"):
            connection.execute(f"DROP INDEX public.maya_test_alert_{name}_idx")
        # Concurrent upgrade must run outside an implicit multi-statement transaction.
        for _ in range(2):
            for statement in statements:
                connection.execute(statement)
    assert store.read("protected-upgrade") == ("archived", original)
    assert not store.claim("protected-upgrade")


def test_missing_schema_and_unreachable_shared_storage_fail_closed(
    store, postgres_url, tmp_path, monkeypatch,
):
    # API must never call the mocked mailer, nor create a SQLite fallback.
    monkeypatch.setenv("ADMIN_CRAWL_TOKEN", "mock-test-token")
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "storage-admin-test")
    fallback = tmp_path / "must-not-exist.sqlite3"
    monkeypatch.setenv("TEST_ALERT_ATTEMPTS_PATH", str(fallback))
    delivery = Mock(return_value=RESULT)
    monkeypatch.setattr(main.notifications, "send_test_alert", delivery)

    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            readiness = await client.get(
                "/admin/alerts/test/storage",
                headers={"X-Admin-Token": "storage-admin-test"},
            )
            assert readiness.status_code == 503
            assert readiness.json()["ready"] is False
            assert readiness.json()["backend"] == "postgres"
            assert "Do not start a new test-email attempt" in readiness.json()["message"]
            assert postgres_url not in readiness.text
            response = await client.post("/admin/alerts/test", headers={
                "Authorization": "Bearer mock-test-token", "Idempotency-Key": "independent-attempt",
            })
            assert response.status_code == 503

    with psycopg.connect(postgres_url) as connection:
        connection.execute("DROP TABLE public.maya_test_alert_attempts")
    monkeypatch.setattr(main, "_test_alert_store", store)
    asyncio.run(request())
    monkeypatch.setattr(main, "_test_alert_store", PostgresTestAlertAttemptStore(
        f"host={tmp_path / 'nonexistent-socket'} dbname=postgres user=alert_test"
    ))
    asyncio.run(request())
    delivery.assert_not_called()
    assert not fallback.exists()


def test_configuration_is_explicit_and_never_uses_unrelated_database(monkeypatch, tmp_path):
    monkeypatch.delenv("TEST_ALERT_ATTEMPTS_BACKEND", raising=False)
    monkeypatch.setenv("DATABASE_URL", "not-an-application-database")
    monkeypatch.setenv("TEST_ALERT_ATTEMPTS_DATABASE_URL", "also-not-selected")
    monkeypatch.setenv("TEST_ALERT_ATTEMPTS_PATH", str(tmp_path / "local.sqlite3"))
    assert isinstance(create_test_alert_attempt_store(), TestAlertAttemptStore)
    monkeypatch.setenv("TEST_ALERT_ATTEMPTS_BACKEND", "postgres")
    monkeypatch.delenv("TEST_ALERT_ATTEMPTS_DATABASE_URL")
    with pytest.raises(ValueError):
        create_test_alert_attempt_store()
    monkeypatch.setenv("TEST_ALERT_ATTEMPTS_BACKEND", "typo")
    with pytest.raises(ValueError):
        create_test_alert_attempt_store()


def test_import_preserves_all_claims_and_source_without_sending(store, tmp_path, monkeypatch):
    source = TestAlertAttemptStore(tmp_path / "old.sqlite3")
    for key in ("pending-key", "uncertain-key", "completed-key", "archived-key"):
        source.claim(key)
    source.mark_uncertain("uncertain-key")
    source.finish("completed-key", RESULT)
    archive = source.resolve("archived-key", "unknown")
    delivery = Mock(side_effect=AssertionError("Migration must never send"))
    monkeypatch.setattr(main.notifications, "send_test_alert", delivery)
    assert import_attempts(source.path, store) == 4
    assert import_attempts(source.path, store) == 4  # Safe repeat while offline.
    for key in ("pending-key", "uncertain-key", "completed-key", "archived-key"):
        assert source.read(key) == store.read(key)
        assert not store.claim(key)
    store.ttl = -1
    assert not store.claim("pending-key")
    assert not store.claim("uncertain-key")
    assert not store.claim("archived-key")
    assert store.read("archived-key") == ("archived", archive)
    delivery.assert_not_called()


def test_import_conflict_rolls_back_entire_batch_and_missing_file_is_not_created(store, tmp_path):
    source = TestAlertAttemptStore(tmp_path / "old.sqlite3")
    source.claim("first-key")
    source.claim("conflicting-key")
    store.claim("conflicting-key")
    store.mark_uncertain("conflicting-key")
    with pytest.raises(ValueError, match="Conflicting"):
        import_attempts(source.path, store)
    with pytest.raises(RuntimeError, match="disappeared"):
        store.read("first-key")
    assert store.read("conflicting-key") == ("uncertain", None)
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(sqlite3.OperationalError):
        import_attempts(missing, store)
    assert not missing.exists()
