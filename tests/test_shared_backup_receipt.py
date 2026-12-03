"""Real isolated PostgreSQL, synthetic identities, no live services or secrets."""
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from app import github_backup_status as status
from app import shared_backup_receipt as shared
from scripts import sync_to_github as sync

NOW = datetime.now(timezone.utc) - timedelta(seconds=10)
WORKSPACE = "a" * 40
REMOTE = "b" * 40
SCHEMA = Path(__file__).resolve().parents[1] / "scripts/backup_receipt_schema.sql"


@pytest.fixture(scope="module")
def database(tmp_path_factory):
    if not all(shutil.which(cmd) for cmd in ("initdb", "pg_ctl", "psql")):
        pytest.skip("Isolated PostgreSQL binaries required")
    root = tmp_path_factory.mktemp("backup-pg")
    data, socket = root / "data", root / "socket"
    socket.mkdir()
    subprocess.run(["initdb", "-D", str(data), "-A", "trust", "-U", "receipt_owner"],
                   check=True, capture_output=True)
    subprocess.run(
        ["pg_ctl", "-D", str(data), "-l", str(root / "server.log"),
         "-o", f"-k {socket} -h '' -F", "-w", "start"], check=True, capture_output=True,
    )
    owner = f"host={socket} dbname=postgres user=receipt_owner"
    try:
        subprocess.run(
            ["psql", owner, "-X", "-v", "backup_origin=workspace_test",
             "-v", "backup_repository=tbo44/AutismLLM",
             "-v", "backup_writer_role=maya_backup_writer",
             "-v", "backup_reader_role=maya_backup_reader", "-f", str(SCHEMA)],
            check=True, capture_output=True,
        )
        with psycopg.connect(owner) as connection:
            connection.execute("CREATE ROLE receipt_reader LOGIN IN ROLE maya_backup_reader")
            connection.execute("CREATE ROLE receipt_writer LOGIN IN ROLE maya_backup_writer")
        yield {
            "owner": owner,
            "reader": f"host={socket} dbname=postgres user=receipt_reader",
            "writer": f"host={socket} dbname=postgres user=receipt_writer",
        }
    finally:
        subprocess.run(["pg_ctl", "-D", str(data), "-m", "immediate", "-w", "stop"],
                       check=True, capture_output=True)


@pytest.fixture
def configured(database, monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_BACKUP_RECEIPT_BACKEND", "postgres")
    monkeypatch.setenv("GITHUB_BACKUP_ORIGIN", "workspace_test")
    monkeypatch.setenv("GITHUB_BACKUP_REPOSITORY", "tbo44/AutismLLM")
    monkeypatch.setenv("GITHUB_BACKUP_BRANCH", "main")
    monkeypatch.setenv("GITHUB_BACKUP_RECEIPT_READ_DATABASE_URL", database["reader"])
    monkeypatch.setenv("GITHUB_BACKUP_RECEIPT_WRITE_DATABASE_URL", database["writer"])
    with psycopg.connect(database["owner"]) as connection:
        connection.execute(
            f"""UPDATE {shared.TABLE} SET outcome = NULL, success_at = NULL,
                workspace_commit = NULL, remote_tip = NULL,
                failure_at = NULL, failure_category = NULL"""
        )
    return tmp_path / "workspace-disk" / "receipt.json"


def publish(path, at=NOW, failure=None):
    if failure:
        status.write_result(path, failure=failure, now=at)
    else:
        status.write_result(path, workspace_commit=WORKSPACE, remote_tip=REMOTE, now=at)
    shared.publish_record(path, repository=sync.GITHUB_REPO)


def test_separate_disks_restart_and_monotonic_history(configured, tmp_path):
    publish(configured)
    before = configured.read_bytes()
    dashboard = tmp_path / "unrelated-deployment" / "missing.json"
    html = status.render_status(dashboard, NOW)
    assert "Verified" in html and WORKSPACE in html and REMOTE in html
    assert "shared workspace receipt (read-only)" in html
    assert configured.read_bytes() == before
    assert not dashboard.parent.exists()  # Read must not create a local cache.
    configured.unlink()  # Replacement workspace has no old local success.
    publish(configured, NOW + timedelta(seconds=1), "authorization")
    receipt, _ = shared.read_dashboard_record(dashboard)
    assert receipt["outcome"] == "failure"
    assert receipt["last_success"]["workspace_commit"] == WORKSPACE
    assert receipt["last_failure"]["category"] == "authorization"
    publish(configured, NOW + timedelta(seconds=2))
    publish(configured, NOW)  # Delayed receipt must not regress the shared store.
    receipt, _ = shared.read_dashboard_record(dashboard)
    assert receipt["last_success"]["at"] == (NOW + timedelta(seconds=2)).isoformat()
    assert receipt["last_failure"]["category"] == "authorization"


@pytest.mark.parametrize("age", [901, -1])
def test_freshness_including_future_clock(configured, age):
    publish(configured)
    html = status.render_status(configured, NOW + timedelta(seconds=age))
    assert "stale / no recent verification" in html
    assert WORKSPACE in html


@pytest.mark.parametrize("key,value", [
    ("GITHUB_BACKUP_ORIGIN", "other_workspace"),
    ("GITHUB_BACKUP_REPOSITORY", "somewhere/else"),
    ("GITHUB_BACKUP_BRANCH", "other"),
    ("GITHUB_BACKUP_ORIGIN", ""),
    ("GITHUB_BACKUP_RECEIPT_BACKEND", "invalid"),
    ("GITHUB_BACKUP_RECEIPT_READ_DATABASE_URL", ""),
])
def test_binding_and_configuration_never_fall_back(configured, monkeypatch, key, value):
    publish(configured)
    monkeypatch.setenv(key, value)
    html = status.render_status(configured, NOW)
    assert "Status unavailable" in html or "Unknown" in html
    assert WORKSPACE not in html and REMOTE not in html


def test_missing_shared_receipt_does_not_show_local_success(configured):
    status.write_result(configured, workspace_commit=WORKSPACE, remote_tip=REMOTE, now=NOW)
    assert "Unknown" in status.render_status(configured, NOW)
    assert WORKSPACE not in status.render_status(configured, NOW)


@pytest.mark.parametrize("role", ["reader", "writer"])
def test_origin_binding_cannot_be_changed_by_runtime_roles(configured, database, role):
    with psycopg.connect(database[role]) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(f"UPDATE {shared.TABLE} SET origin = 'other'")


@pytest.mark.parametrize("query", [
    f"UPDATE {shared.TABLE} SET outcome = NULL",
    f"DELETE FROM {shared.TABLE}",
    f"INSERT INTO {shared.TABLE} (origin, repository, branch) VALUES ('x','x/y','main')",
    f"TRUNCATE {shared.TABLE}",
    f"ALTER TABLE {shared.TABLE} ADD COLUMN secret text",
])
def test_reader_credentials_cannot_mutate(configured, database, query):
    with psycopg.connect(database["reader"]) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(query)


@pytest.mark.parametrize("role", ["writer", "owner"])
def test_dashboard_rejects_overprivileged_credentials(configured, database, monkeypatch, role):
    publish(configured)
    monkeypatch.setenv("GITHUB_BACKUP_RECEIPT_READ_DATABASE_URL", database[role])
    html = status.render_status(configured, NOW)
    assert "Status unavailable" in html and WORKSPACE not in html


def test_writer_validates_actual_repository_and_database_binding(configured, monkeypatch):
    status.write_result(configured, workspace_commit=WORKSPACE, remote_tip=REMOTE, now=NOW)
    with pytest.raises(ValueError, match=shared.SAFE_ERROR):
        shared.publish_record(configured, repository="different/repo")
    monkeypatch.setenv("GITHUB_BACKUP_ORIGIN", "wrong_workspace")
    with pytest.raises(ValueError, match=shared.SAFE_ERROR):
        shared.publish_record(configured, repository=sync.GITHUB_REPO)


def test_transport_failures_never_leak_or_read_local(configured, monkeypatch, capsys):
    publish(configured)
    monkeypatch.setattr(sync, "STATUS_PATH", configured)
    def broken(*args, **kwargs):
        raise RuntimeError("postgresql://private-secret@private-host/secret-db")
    monkeypatch.setattr(shared, "_connect", broken)
    html = status.render_status(configured, NOW)
    sync._publish_receipt()
    assert "Status unavailable" in html and WORKSPACE not in html
    output = capsys.readouterr().out
    assert "Shared backup receipt unavailable" in output
    assert "private-secret" not in output + html and "private-host" not in output + html


def test_publication_projects_safe_fields(configured, database):
    status.write_result(configured, failure="conflict", now=NOW)
    raw = json.loads(configured.read_text())
    raw.update(error="private-secret", credentials={"token": "private-secret"})
    raw["last_failure"]["message"] = "private-secret"
    configured.write_text(json.dumps(raw))
    shared.publish_record(configured, repository=sync.GITHUB_REPO)
    with psycopg.connect(database["reader"]) as connection:
        row = connection.execute(f"SELECT row_to_json(r) FROM {shared.TABLE} r").fetchone()[0]
    assert "private-secret" not in json.dumps(row, default=str)
    html = status.render_status(configured, NOW)
    assert "Needs attention" in html and "histories could not be safely merged" in html


def test_local_default_never_contacts_database(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_BACKUP_RECEIPT_BACKEND", raising=False)
    monkeypatch.setattr(shared, "_connect", lambda *a, **kw: pytest.fail("No DB in local mode"))
    path = tmp_path / "receipt.json"
    publish(path)
    assert "Source: local workspace receipt" in status.render_status(path, NOW)


def test_watcher_publishes_failure_and_keeps_local_alerts(configured, monkeypatch):
    monkeypatch.setattr(sync, "STATUS_PATH", configured)
    calls = []
    monkeypatch.setattr(sync, "check_backup_alerts", lambda path: calls.append(path))
    sync._record_failure("verification")
    receipt, _ = shared.read_dashboard_record(configured)
    assert receipt["last_failure"]["category"] == "verification"
    assert calls == [configured]


def test_dashboard_is_read_only_with_writer_secret_present(configured, monkeypatch):
    publish(configured)
    def forbidden(*args, **kwargs):
        pytest.fail("Dashboard must never publish, push, renew credentials, or write local files")
    monkeypatch.setattr(shared, "publish_record", forbidden)
    monkeypatch.setattr(sync, "_get_github_token", forbidden)
    monkeypatch.setattr(sync, "sync_once", forbidden)
    monkeypatch.setattr(status, "atomic_write_json", forbidden)
    assert WORKSPACE in status.render_status(configured, NOW)


def test_authenticated_hosted_dashboard_reads_shared_store(configured, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main
    publish(configured)
    hosted_disk = tmp_path / "hosted" / "receipt.json"
    reads = []
    def render():
        reads.append(True)
        return status.render_status(hosted_disk, NOW)
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "synthetic-receipt-admin")
    monkeypatch.setattr(main, "render_github_backup_status", render)
    with_client = TestClient(main.app, base_url="https://testserver")
    try:
        denied = with_client.get("/admin", follow_redirects=False)
        assert denied.status_code == 401 and not reads
        response = with_client.get("/admin", headers={"X-Admin-Token": "synthetic-receipt-admin"})
    finally:
        with_client.close()
    assert response.status_code == 200
    assert "shared workspace receipt (read-only)" in response.text
    assert WORKSPACE in response.text and REMOTE in response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert not hosted_disk.parent.exists()


def test_store_wait_does_not_block_event_loop(configured, monkeypatch):
    import asyncio
    import threading
    import httpx
    from app import main
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "synthetic-receipt-admin")
    started, release = threading.Event(), threading.Event()
    def slow_receipt():
        started.set()
        assert release.wait(timeout=5)
        return "<p>Shared receipt unavailable</p>"
    monkeypatch.setattr(main, "render_github_backup_status", slow_receipt)
    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="https://testserver",
            headers={"X-Admin-Token": "synthetic-receipt-admin"},
        ) as client:
            pending = asyncio.create_task(client.get("/admin"))
            try:
                assert await asyncio.to_thread(started.wait, 3)
                response = await asyncio.wait_for(client.get("/admin/provider-pause"), timeout=1)
                assert response.status_code == 200
            finally:
                release.set()
                assert (await pending).status_code == 200
    asyncio.run(scenario())
