"""Tests for the /admin dashboard: auth behaviour and log parsing."""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import httpx
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.main as main
from app.main import (
    app,
    _check_admin_token,
    _read_feedback_log,
    _read_questions_stats,
)

client = TestClient(app)

VALID_TOKEN = "test-admin-token-123"


@pytest.fixture
def admin_token(monkeypatch):
    monkeypatch.setattr(main, "_ADMIN_TOKEN", VALID_TOKEN)
    return VALID_TOKEN


# ── Admin configuration at startup ──────────────────────────────────


@pytest.mark.parametrize("configured_token", [None, "   ", VALID_TOKEN], ids=[
    "unset", "blank", "configured",
])
def test_admin_startup_never_prints_password(tmp_path, configured_token):
    # Start a fresh interpreter to capture import-time diagnostics without
    # changing the running test app or using any workspace credentials.
    fallback = "generated-admin-test-sentinel"
    python_paths = [Path(__file__).resolve().parents[1]]
    python_paths.extend(Path(path).resolve() for path in sys.path if path)
    env = {
        "PYTHONPATH": os.pathsep.join(map(str, python_paths)),
        "SCHEDULED_REINDEX_ENABLED": "false",
        "GITHUB_BACKUP_MONITOR_ENABLED": "false",
    }
    if configured_token is not None:
        env["ADMIN_TOKEN"] = configured_token
    (tmp_path / "static").mkdir()
    result = subprocess.run(
        [sys.executable, "-c", f"""
import os
from unittest.mock import patch
from fastapi.testclient import TestClient

with patch("secrets.token_urlsafe", return_value={fallback!r}) as generate:
    from app import main

configured = os.environ.get("ADMIN_TOKEN", "").strip()
if not configured:
    generate.assert_called_once_with(32)
    assert main._ADMIN_TOKEN == {fallback!r}
else:
    generate.assert_not_called()

with patch.object(main, "initialize_rag_background"):
    # The admin session cookie is Secure, so exercise it on an HTTPS test origin.
    with TestClient(main.app, base_url="https://localhost") as client:
        assert client.get("/health").status_code == 200
        if configured:
            response = client.post("/admin/login", data={{"token": configured}},
                                   follow_redirects=False)
            assert response.status_code == 303
            assert response.headers["location"] == "/admin"
            assert client.get("/admin").status_code == 200
"""],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    for token in (fallback, VALID_TOKEN):
        assert token not in output
    if configured_token == VALID_TOKEN:
        assert "ADMIN_TOKEN is not set" not in output
    else:
        assert "ADMIN_TOKEN is not set" in output
        assert "set ADMIN_TOKEN in your shell" in output
        assert "restart and sign in at /admin/login" in output


# ── _check_admin_token ────────────────────────────────────────────────


def test_check_admin_token_missing_raises_401(admin_token):
    with pytest.raises(HTTPException) as exc:
        _check_admin_token(None)
    assert exc.value.status_code == 401


def test_check_admin_token_wrong_raises_403(admin_token):
    with pytest.raises(HTTPException) as exc:
        _check_admin_token("wrong-token")
    assert exc.value.status_code == 403


def test_check_admin_token_valid_passes(admin_token):
    _check_admin_token(admin_token)
    _check_admin_token(admin_token, "invalid-session")


# ── /admin endpoint auth ──────────────────────────────────────────────


def test_admin_no_token_returns_401(admin_token):
    resp = client.get("/admin")
    assert resp.status_code == 401


@pytest.mark.parametrize("query_token", [VALID_TOKEN, "wrong-token", ""])
def test_admin_query_token_does_not_authenticate_scripts(admin_token, query_token):
    resp = client.get("/admin", params={"token": query_token}, follow_redirects=False)
    assert resp.status_code == 401
    assert "X-Admin-Token" in resp.json()["detail"]
    assert "location" not in resp.headers
    assert "set-cookie" not in resp.headers
    assert VALID_TOKEN not in resp.text
    assert "wrong-token" not in resp.text
    assert resp.headers["cache-control"] == "no-store"


def test_legacy_bookmark_redirects_to_clean_sign_in_without_a_session(admin_token):
    with closing(TestClient(app, base_url="https://localhost")) as browser:
        resp = browser.get(
            "/admin", params={"token": admin_token, "unused": "value"},
            headers={"Accept": "text/html"}, follow_redirects=True,
        )

        assert [(r.status_code, r.headers["location"]) for r in resp.history] == [
            (303, "/admin/login"),
        ]
        redirect = resp.history[0]
        assert redirect.headers["referrer-policy"] == "no-referrer"
        assert redirect.headers["cache-control"] == "no-store"
        assert "set-cookie" not in redirect.headers
        assert resp.status_code == 200
        assert resp.url.path == "/admin/login"
        assert not resp.url.query
        assert "Admin password" in resp.text
        assert admin_token not in resp.text
        assert browser.get("/admin").status_code == 401


@pytest.mark.parametrize("auth", ["header", "cookie"])
def test_legacy_bookmark_cleans_url_when_already_authenticated(admin_token, clear_login_attempts, auth):
    with closing(TestClient(app, base_url="https://localhost")) as browser:
        headers = {"Accept": "text/html"}
        if auth == "header":
            headers["X-Admin-Token"] = admin_token
        else:
            assert browser.post("/admin/login", data={"token": admin_token}, follow_redirects=False).status_code == 303
        resp = browser.get(
            "/admin", params={"token": admin_token}, headers=headers, follow_redirects=True,
        )
    assert [(r.status_code, r.headers["location"]) for r in resp.history] == [(303, "/admin")]
    assert resp.history[0].headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in resp.history[0].headers
    assert resp.status_code == 200
    assert resp.url.path == "/admin"
    assert not resp.url.query
    assert "Knowledge Base" in resp.text
    assert admin_token not in resp.text


def test_admin_wrong_header_token_returns_403(admin_token):
    resp = client.get("/admin", headers={"X-Admin-Token": "wrong-token"})
    assert resp.status_code == 403


def test_admin_browser_no_token_redirects_to_login(admin_token):
    """Browsers (Accept: text/html) with no credentials get the login form."""
    resp = client.get(
        "/admin", headers={"Accept": "text/html"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/login"


def test_admin_valid_header_token_returns_dashboard(admin_token):
    resp = client.get("/admin", headers={"X-Admin-Token": admin_token})
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert not resp.request.url.query
    assert admin_token not in str(resp.request.url)
    assert "set-cookie" not in resp.headers
    body = resp.text
    assert admin_token not in body
    assert "Knowledge Base" in body
    assert 'id="testAlertBtn"' in body
    assert "Send test email" in body
    assert "fetch('/admin/alerts/test'" in body
    assert "Top 10 Most-Retrieved Sources" in body
    assert "Last 50 Feedback Submissions" in body
    assert 'id="cacheTotal"' in body
    assert 'id="cacheExpiring"' in body
    assert "Re-crawl expiring pages" in body
    assert "fetch('/admin/crawl/expiring'" in body


@pytest.mark.parametrize(("headers", "dashboard_status", "refresh_status"), [
    ({}, 401, 401),
    ({"X-Admin-Token": "wrong-token"}, 403, 403),
    ({"Accept": "text/html"}, 303, 401),
])
@pytest.mark.parametrize("path", ["/admin", "/admin/provider-pause"])
def test_admin_provider_pause_is_not_read_without_auth(
    admin_token, monkeypatch, headers, dashboard_status, refresh_status, path,
):
    llm_client = Mock()
    monkeypatch.setattr(main, "_rag_system", SimpleNamespace(llm_client=llm_client))

    response = client.get(path, headers=headers, follow_redirects=False)

    assert response.status_code == (dashboard_status if path == "/admin" else refresh_status)
    assert 'id="providerPause"' not in response.text
    llm_client.rate_limit_remaining_seconds.assert_not_called()


@pytest.fixture
def pause_clock(monkeypatch):
    clock = [datetime(2026, 12, 3, 17, 30, 0, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", Clock)
    return clock


def test_admin_provider_pause_is_unavailable_before_client_loads(admin_token, monkeypatch, pause_clock):
    monkeypatch.setattr(main, "_rag_system", None)
    load_rag = Mock(side_effect=AssertionError("Admin status must not initialize RAG"))
    monkeypatch.setattr(main, "_load_rag_system", load_rag)

    response = client.get("/admin", headers={"X-Admin-Token": admin_token})

    assert response.status_code == 200
    assert "Status unavailable" in response.text
    assert "No active pause" not in response.text
    assert "Local to the serving process only" in response.text
    assert 'id="providerPauseCheckedAt" datetime="2026-12-03T17:30:00Z"' in response.text
    assert "2026-12-03 17:30:00 UTC" in response.text
    assert "not a live countdown or global provider status" in response.text

    for reader in ("_read_feedback_log", "_read_questions_stats", "_read_kb_health"):
        monkeypatch.setattr(main, reader, Mock(side_effect=AssertionError("Refresh must not rebuild dashboard")))
    response = client.get("/admin/provider-pause", headers={"X-Admin-Token": admin_token})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "badge": "badge-none",
        "label": "Status unavailable",
        "detail": "The provider client is not ready in this process.",
        "checked_at": "2026-12-03T17:30:00Z",
    }
    load_rag.assert_not_called()


def test_admin_provider_pause_shows_current_local_snapshot(
    admin_token, clear_login_attempts, monkeypatch, caplog, pause_clock,
):
    from rag import llm_client as llm_module

    now = 100.0
    monkeypatch.setattr(llm_module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setenv("LLM_RATE_LIMIT_COOLDOWN_SECONDS", "30")
    monkeypatch.setenv("LLM_MODEL", "private-test-model")
    provider = Mock(api_key="private-test-key")
    monkeypatch.setattr(llm_module, "_build_openai_client", lambda: provider)
    llm_client = llm_module.UKAutismLLMClient()
    monkeypatch.setattr(main, "_rag_system", SimpleNamespace(llm_client=llm_client))
    with closing(TestClient(app, base_url="https://testserver")) as admin:
        assert admin.post("/admin/login", data={"token": admin_token}, follow_redirects=False).status_code == 303
        assert "No active pause" in admin.get("/admin").text
        assert admin.get("/admin/provider-pause").json()["label"] == "No active pause"

        pause_clock[0] += timedelta(seconds=10)
        llm_client._record_provider_429("test", httpx.Headers({
            "Retry-After": "45", "X-Provider-Detail": "private-provider-detail",
        }))
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=llm_module.__name__):
            response = admin.get("/admin")
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert "Provider calls paused" in response.text
            assert "About 45 seconds remaining" in response.text
            assert "Local to the serving process only" in response.text
            assert 'id="providerPauseCheckedAt" datetime="2026-12-03T17:30:10Z"' in response.text
            pause_clock[0] += timedelta(seconds=2)
            refreshed = admin.get("/admin/provider-pause")
            assert refreshed.status_code == 200
            assert refreshed.headers["cache-control"] == "no-store"
            assert refreshed.json() == {
                "badge": "badge-run",
                "label": "Provider calls paused",
                "detail": "About 45 seconds remaining.",
                "checked_at": "2026-12-03T17:30:12Z",
            }
            for private_value in ("private-test-model", "private-test-key", "private-provider-detail"):
                assert private_value not in response.text
                assert private_value not in refreshed.text

            now = 144.75
            assert admin.get("/admin/provider-pause").json()["detail"] == "About 1 second remaining."

            now = 145.0
            pause_clock[0] += timedelta(seconds=45)
            assert admin.get("/admin/provider-pause").json() == {
                "badge": "badge-ok",
                "label": "No active pause",
                "detail": "No local rate-limit pause is active.",
                "checked_at": "2026-12-03T17:30:57Z",
            }

        assert not any(record.name == llm_module.__name__ for record in caplog.records)
        assert not provider.mock_calls


def test_provider_pause_refresh_only_updates_its_panel(admin_token):
    resp = client.get("/admin", headers={"X-Admin-Token": admin_token})
    assert resp.status_code == 200
    button = re.search(
        r'<button id="providerPauseRefresh" type="button"[^>]*onclick="([^"]+)"', resp.text,
    )
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", resp.text, re.DOTALL)
    assert button and scripts
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("admin_provider_pause_runner.cjs"))],
        input=json.dumps({"script": "\n".join(scripts), "click": button.group(1)}),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


def test_admin_rendered_javascript_is_valid(admin_token, tmp_path):
    """Check the emitted JavaScript, including Python template escaping."""
    resp = client.get("/admin", headers={"X-Admin-Token": VALID_TOKEN})
    assert resp.status_code == 200
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", resp.text, re.DOTALL)
    assert scripts, "The dashboard must include its interactive controls"
    for index, source in enumerate(scripts):
        script = tmp_path / f"admin-{index}.js"
        script.write_text(source, encoding="utf-8")
        result = subprocess.run(
            ["node", "--check", str(script)],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr


def test_test_email_pending_key_survives_reload(admin_token):
    """Exercise real rendered controls with mocked HTTP, never real delivery."""
    resp = client.get("/admin", headers={"X-Admin-Token": VALID_TOKEN})
    assert resp.status_code == 200
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", resp.text, re.DOTALL)
    logout = re.search(r'<a href="/admin/logout" onclick="([^"]+)"', resp.text)
    assert scripts and logout
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("admin_test_alert_retry_runner.cjs"))],
        input=json.dumps({"script": "\n".join(scripts), "logout": logout.group(1)}),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr


# ── live re-index status history ──────────────────────────────────────


def test_seed_reindex_completion_appears_in_polled_history(tmp_path, monkeypatch):
    original_rag_system = main._rag_system
    original_startup_complete = main._startup_complete
    token = "crawl-test-token"
    monkeypatch.setenv("ADMIN_CRAWL_TOKEN", token)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()

    history_logger = logging.getLogger(f"test.reindex-history.{id(tmp_path)}")
    history_logger.setLevel(logging.INFO)
    history_logger.propagate = False
    handler = logging.FileHandler(tmp_path / "logs" / "reindex.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s"))
    history_logger.addHandler(handler)
    monkeypatch.setattr(main, "_reindex_logger", history_logger)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="indexed", stderr=""),
    )
    monkeypatch.setattr(main, "_initialize_rag_sync", lambda: SimpleNamespace())
    monkeypatch.setattr(main.notifications, "reset_throttle", lambda: None)

    main._crawl_status.update(
        {"running": False, "last_run": None, "last_result": None, "alert": None}
    )
    headers = {"Authorization": f"Bearer {token}"}

    async def run_reindex_and_poll():
        started = await main.admin_reindex(authorization=headers["Authorization"])
        assert started["status"] == "started"
        assert main._crawl_status["running"] is True

        completed_entry = None
        for _ in range(200):
            payload = await main.admin_crawl_status(
                authorization=headers["Authorization"]
            )
            completed_entry = next(
                (
                    entry
                    for entry in payload["history"]
                    if entry["source"] == "manual-reindex"
                    and entry["outcome"] == "SUCCESS"
                ),
                None,
            )
            if not payload["running"] and completed_entry is not None:
                break
            await asyncio.sleep(0.01)

        assert completed_entry is not None
        assert datetime.strptime(
            completed_entry["ts"], "%Y-%m-%d %H:%M:%S,%f"
        )

    try:
        asyncio.run(run_reindex_and_poll())
    finally:
        main._rag_system = original_rag_system
        main._startup_complete = original_startup_complete
        handler.close()
        history_logger.removeHandler(handler)


def test_failed_seed_reindex_appears_in_live_status(tmp_path, monkeypatch):
    """HTTP polling exposes the failed subprocess result, newest history and alert."""
    token = "test-failed-reindex-token"
    detail = "Seed index failed: invalid knowledge entry"
    notifications_sent = []
    monkeypatch.setenv("ADMIN_CRAWL_TOKEN", token)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(main, "_crawl_status", {
        "running": False, "last_run": None, "last_result": None, "alert": None,
    })
    monkeypatch.setattr(main, "_crawl_task", None)
    monkeypatch.setattr(
        subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=2, stdout="", stderr=f"  {detail}\n",
        ),
    )
    monkeypatch.setattr(
        main.notifications, "notify_reindex_failure_async",
        lambda source, message, when: notifications_sent.append((source, message, when)),
    )

    def unexpected_reload():
        pytest.fail("A failed re-index must not replace the running knowledge base")

    monkeypatch.setattr(main, "_initialize_rag_sync", unexpected_reload)
    history_logger = logging.getLogger(f"test.failed-reindex.{id(tmp_path)}")
    history_logger.setLevel(logging.INFO)
    history_logger.propagate = False
    handler = logging.FileHandler(tmp_path / "logs/reindex.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s  %(message)s"))
    history_logger.addHandler(handler)
    monkeypatch.setattr(main, "_reindex_logger", history_logger)
    history_logger.info("[previous-run] SUCCESS — earlier run")

    async def trigger_and_poll():
        # One event loop keeps the endpoint's create_task alive between requests.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://testserver",
            headers={"Authorization": f"Bearer {token}"},
        ) as http:
            response = await http.post("/admin/reindex")
            assert response.status_code == 200
            assert response.json()["status"] == "started"
            for _ in range(200):
                response = await http.get("/admin/crawl/status")
                assert response.status_code == 200
                payload = response.json()
                if not payload["running"]:
                    break
                await asyncio.sleep(0.01)
            assert payload["running"] is False
            assert payload["last_result"] == {
                "success": False, "exit_code": 2, "stderr_tail": detail,
            }
            newest = payload["history"][0]
            assert newest["source"] == "manual-reindex"
            assert newest["outcome"] == "FAILURE"
            assert newest["detail"] == detail
            assert datetime.strptime(newest["ts"], "%Y-%m-%d %H:%M:%S,%f")
            assert payload["history"][1]["source"] == "previous-run"
            alert = payload["alert"]
            assert alert["level"] == "warning"
            assert alert["source"] == newest["source"]
            assert alert["message"] == f"Re-index failed (manual-reindex): {detail}"
            alert_at = datetime.fromisoformat(alert["at"].replace("Z", "+00:00"))
            finished_at = datetime.fromisoformat(payload["last_run"].replace("Z", "+00:00"))
            assert started_at <= alert_at <= finished_at
            assert notifications_sent == [("manual-reindex", detail, alert["at"])]

    started_at = datetime.now(timezone.utc)
    try:
        asyncio.run(trigger_and_poll())
    finally:
        handler.close()
        history_logger.removeHandler(handler)


def test_dashboard_polling_renders_completed_history_without_reload(admin_token):
    response = client.get("/admin", headers={"X-Admin-Token": admin_token})
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", response.text, re.DOTALL)
    runner = str(Path(__file__).parent / "admin_history_runner.cjs")
    result = subprocess.run(
        ["node", runner],
        input=json.dumps({"script": scripts[0]}),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["requests"] == [
        ["POST", "/admin/crawl"],
        ["GET", "/admin/crawl/status"],
        ["GET", "/admin/crawl/status"],
    ]
    assert "2026-09-10 08:45:00,000" in output["historyHtml"]
    assert "manual-crawl" in output["historyHtml"]
    assert 'class="ok">SUCCESS' in output["historyHtml"]
    assert output["pollingStopped"] is True

def test_dashboard_email_throttle_updates_and_expires_without_reload():
    """Exercise emitted JS with polled status changes and a controlled clock."""
    html = main._render_admin_html([], {
        "top_sources": [], "questions_7d": 0, "total_questions": 0,
    }, {
        "email_alerts": {
            "configured": True,
            "recipient_display": "staff@example.org",
            "last_sent_at": "2026-09-10T00:00:00Z",
            "throttled": True,
            "next_allowed_at": "2026-09-10T00:00:01Z",
        },
        "schedule": {"enabled": False},
        "history": [],
    })
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL)
    result = subprocess.run(
        ["node", str(Path(__file__).parent / "admin_email_throttle_runner.cjs")],
        input=json.dumps({"script": scripts[0]}),
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
@pytest.fixture
def logs_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    d = tmp_path / "logs"
    d.mkdir()
    return d


def _write_lines(path, entries):
    path.write_text(
        "\n".join(json.dumps(e) if isinstance(e, dict) else e for e in entries) + "\n",
        encoding="utf-8",
    )


def test_read_feedback_log_missing_file(logs_dir):
    assert _read_feedback_log() == []


def test_read_feedback_log_parses_entries_newest_first(logs_dir):
    entries = [
        {"ts": "2026-07-01T10:00:00", "issue_type": "wrong_info", "q_len": 10, "has_comment": True},
        {"ts": "2026-07-02T11:00:00", "issue_type": "unclear", "q_len": 20, "has_comment": False},
    ]
    _write_lines(logs_dir / "feedback.log", entries)
    result = _read_feedback_log()
    assert len(result) == 2
    assert result[0]["ts"] == "2026-07-02T11:00:00"
    assert result[1]["issue_type"] == "wrong_info"


def test_read_feedback_log_skips_malformed_and_blank_lines(logs_dir):
    _write_lines(
        logs_dir / "feedback.log",
        [
            {"ts": "2026-07-01T10:00:00", "issue_type": "other"},
            "not-json {{{",
            "",
            {"ts": "2026-07-02T10:00:00"},  # missing optional fields
        ],
    )
    result = _read_feedback_log()
    assert len(result) == 2
    assert result[0] == {"ts": "2026-07-02T10:00:00"}


def test_read_feedback_log_respects_limit(logs_dir):
    entries = [{"ts": f"2026-07-01T10:00:{i:02d}"} for i in range(10)]
    _write_lines(logs_dir / "feedback.log", entries)
    result = _read_feedback_log(limit=3)
    assert len(result) == 3
    assert result[0]["ts"] == "2026-07-01T10:00:09"


@pytest.fixture
def rotated_feedback(logs_dir):
    entries = [{"issue_type": f"feedback-{i:02d}"} for i in range(80)]
    for backup in range(4):
        name = "feedback.log" + (f".{backup}" if backup else "")
        start = 60 - backup * 20
        _write_lines(logs_dir / name, entries[start:start + 20])
    # Files beyond the configured retention must not be included.
    _write_lines(logs_dir / "feedback.log.4", [{"issue_type": "not-retained"}])
    return entries


def test_feedback_rotation_order_and_default_limit(rotated_feedback):
    assert _read_feedback_log() == list(reversed(rotated_feedback))[:50]
    assert _read_feedback_log(limit=100) == list(reversed(rotated_feedback))
    assert _read_feedback_log(limit=0) == []


def test_dashboard_shows_latest_50_across_rotation(admin_token, rotated_feedback):
    response = client.get("/admin", headers={"X-Admin-Token": admin_token})
    assert response.status_code == 200
    displayed = re.findall(r"<td>(feedback-\d+)</td>", response.text)
    assert displayed == [entry["issue_type"] for entry in reversed(rotated_feedback[30:])]
    assert "not-retained" not in response.text


def test_feedback_missing_active_and_middle_backup(logs_dir):
    _write_lines(logs_dir / "feedback.log.1", [{"issue_type": "newer"}])
    _write_lines(logs_dir / "feedback.log.3", [{"issue_type": "older"}])
    assert _read_feedback_log() == [{"issue_type": "newer"}, {"issue_type": "older"}]


@pytest.mark.parametrize("broken_backup", [0, 1, 2, 3])
@pytest.mark.parametrize("failure", ["bad_json", "bad_encoding", "unreadable"])
def test_feedback_bad_file_does_not_hide_other_files(logs_dir, broken_backup, failure):
    for backup in range(4):
        name = "feedback.log" + (f".{backup}" if backup else "")
        path = logs_dir / name
        if backup != broken_backup:
            _write_lines(path, [{"backup": backup}])
        elif failure == "bad_json":
            path.write_text('not-json\nnull\n[]\n42\n"not-an-entry"\n\n', encoding="utf-8")
        elif failure == "bad_encoding":
            path.write_bytes(b"\xff\xfe")
        else:
            path.mkdir()  # Reading this path raises an OSError on all platforms.
    assert _read_feedback_log() == [
        {"backup": backup} for backup in range(4) if backup != broken_backup
    ]


def test_read_questions_stats_missing_file(logs_dir):
    stats = _read_questions_stats()
    assert stats == {"top_sources": [], "questions_7d": 0, "total_questions": 0}


def test_read_questions_stats_counts_and_top_sources(logs_dir):
    now = datetime.now(timezone.utc)
    recent = now.isoformat()
    old = (now - timedelta(days=30)).isoformat()
    entries = [
        # Entry without optional "question" field
        {"ts": recent, "q_len": 12, "source_ids": ["https://a.example", "https://b.example"]},
        {"ts": recent, "question": "What is an EHCP?", "source_ids": ["https://a.example"]},
        {"ts": old, "question": "Old one", "source_ids": ["https://a.example"]},
        # Missing source_ids entirely
        {"ts": recent, "question": "No sources"},
        # Bad timestamp — still counted in total, not in 7d
        {"ts": "not-a-date", "source_ids": ["https://c.example"]},
        "malformed line",
    ]
    _write_lines(logs_dir / "questions.log", entries)
    stats = _read_questions_stats()
    assert stats["total_questions"] == 5
    assert stats["questions_7d"] == 3
    top = dict(stats["top_sources"])
    assert top["https://a.example"] == 3
    assert top["https://b.example"] == 1
    assert top["https://c.example"] == 1
    # Most-retrieved source is first
    assert stats["top_sources"][0][0] == "https://a.example"


def test_read_questions_stats_naive_timestamp_treated_as_utc(logs_dir):
    naive_recent = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    _write_lines(logs_dir / "questions.log", [{"ts": naive_recent, "source_ids": []}])
    stats = _read_questions_stats()
    assert stats["total_questions"] == 1
    assert stats["questions_7d"] == 1


def test_read_questions_stats_includes_rotated_backups(logs_dir):
    now = datetime.now(timezone.utc)
    recent = now.isoformat()
    old = (now - timedelta(days=8)).isoformat()
    _write_lines(
        logs_dir / "questions.log",
        [{"ts": recent, "source_ids": ["https://current.example"]}],
    )
    _write_lines(
        logs_dir / "questions.log.1",
        [
            {"ts": recent, "source_ids": ["https://backup.example"]},
            {"ts": old, "source_ids": ["https://backup.example"]},
        ],
    )
    _write_lines(
        logs_dir / "questions.log.3",
        [{"ts": recent, "source_ids": ["https://backup.example"]}],
    )

    stats = _read_questions_stats()

    assert stats["total_questions"] == 4
    assert stats["questions_7d"] == 3
    assert dict(stats["top_sources"]) == {
        "https://backup.example": 3,
        "https://current.example": 1,
    }


def test_read_questions_stats_uses_backup_when_current_log_is_missing(logs_dir):
    recent = datetime.now(timezone.utc).isoformat()
    _write_lines(
        logs_dir / "questions.log.1",
        [{"ts": recent, "source_ids": ["https://backup.example"]}],
    )

    stats = _read_questions_stats()

    assert stats["total_questions"] == 1
    assert stats["questions_7d"] == 1
    assert stats["top_sources"] == [("https://backup.example", 1)]


# ── /admin/login  (GET) ───────────────────────────────────────────────


def test_login_get_shows_form(admin_token):
    """GET /admin/login with no cookie returns the sign-in form."""
    resp = client.get("/admin/login", follow_redirects=False)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    body = resp.text
    assert "Sign in" in body
    assert "Admin password" in body
    assert 'method="post" action="/admin/login"' in body
    assert admin_token not in body


def test_login_get_already_signed_in_redirects_to_admin(signed_in_browser):
    """GET /admin/login with a valid session cookie goes straight to /admin."""
    resp = signed_in_browser.get("/admin/login", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin"


# ── /admin/login  (POST) ──────────────────────────────────────────────


@pytest.fixture(autouse=False)
def clear_login_attempts():
    """Reset the in-memory login-attempts store before and after each test."""
    main._login_attempts.clear()
    yield
    main._login_attempts.clear()


@pytest.fixture
def signed_in_browser(admin_token, clear_login_attempts):
    with closing(TestClient(app, base_url="https://localhost")) as browser:
        login = browser.post("/admin/login", data={"token": admin_token}, follow_redirects=False)
        assert login.status_code == 303
        yield browser


def test_login_post_correct_token_redirects_and_sets_cookie(admin_token, clear_login_attempts):
    """Submitting the password in the form reaches the dashboard on a clean URL."""
    with closing(TestClient(app, base_url="https://localhost")) as browser:
        resp = browser.post("/admin/login", data={"token": admin_token}, follow_redirects=True)

    assert [(r.status_code, r.headers["location"]) for r in resp.history] == [(303, "/admin")]
    submitted = resp.history[0]
    assert submitted.request.method == "POST"
    assert submitted.request.url.path == "/admin/login"
    set_cookie = submitted.headers["set-cookie"]
    assert admin_token not in set_cookie
    cookie = SimpleCookie(set_cookie)[main._ADMIN_COOKIE_NAME]
    assert cookie.value
    assert cookie["secure"] and cookie["httponly"]
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    assert int(cookie["max-age"]) == 12 * 60 * 60
    assert submitted.headers["cache-control"] == "no-store"
    assert resp.status_code == 200
    assert resp.request.method == "GET"
    assert resp.url.path == "/admin"
    assert "Knowledge Base" in resp.text
    for response in [submitted, resp]:
        assert not response.request.url.query
        assert admin_token not in str(response.request.url)
        assert admin_token not in response.text


def test_login_post_query_token_does_not_set_cookie(admin_token, clear_login_attempts):
    resp = client.post("/admin/login", params={"token": admin_token}, follow_redirects=False)
    assert resp.status_code == 401
    assert "set-cookie" not in resp.headers
    assert admin_token not in resp.text


def test_login_post_wrong_token_rerenders_form_with_error(admin_token, clear_login_attempts):
    """Submitting a wrong token returns 401 and shows the form with an error message."""
    resp = client.post(
        "/admin/login",
        data={"token": "definitely-wrong"},
        follow_redirects=False,
    )
    assert resp.status_code == 401
    assert "text/html" in resp.headers["content-type"]
    assert "Incorrect password" in resp.text


def test_login_post_empty_token_rerenders_form(admin_token, clear_login_attempts):
    """Submitting an empty token also returns 401 with the sign-in form."""
    resp = client.post(
        "/admin/login",
        data={"token": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 401
    assert "Sign in" in resp.text


def test_login_lockout_triggers_429_after_max_attempts(admin_token, monkeypatch, clear_login_attempts):
    """After LOGIN_MAX_ATTEMPTS wrong passwords the next attempt returns 429."""
    monkeypatch.setattr(main, "_LOGIN_MAX_ATTEMPTS", 3)

    # Submit exactly _LOGIN_MAX_ATTEMPTS wrong passwords to exhaust the allowance.
    for _ in range(3):
        resp = client.post(
            "/admin/login",
            data={"token": "definitely-wrong"},
            follow_redirects=False,
        )
        # Each of these fails but is not yet blocked (or triggers the lockout on
        # the last one, which still returns 401 with the lockout message).
        assert resp.status_code in (401, 429)

    # The NEXT attempt must be rate-limited regardless of password.
    resp = client.post(
        "/admin/login",
        data={"token": "definitely-wrong"},
        follow_redirects=False,
    )
    assert resp.status_code == 429
    assert "Too many failed attempts" in resp.text


def test_login_lockout_blocks_correct_password(admin_token, monkeypatch, clear_login_attempts):
    """A correct password submitted while locked out still returns 429, not 303."""
    monkeypatch.setattr(main, "_LOGIN_MAX_ATTEMPTS", 3)

    # Exhaust attempts so the IP is locked.
    for _ in range(3):
        client.post(
            "/admin/login",
            data={"token": "wrong"},
            follow_redirects=False,
        )

    # Submit the correct password — must still be blocked.
    resp = client.post(
        "/admin/login",
        data={"token": VALID_TOKEN},
        follow_redirects=False,
    )
    assert resp.status_code == 429
    assert "Too many failed attempts" in resp.text


def test_login_failed_attempt_count_resets_after_window_expires(
    admin_token, monkeypatch, clear_login_attempts
):
    """A failure from an expired window starts a new count instead of locking out."""
    monkeypatch.setattr(main, "_LOGIN_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(main, "_is_locked_out", lambda ip: (False, 0))
    main._login_attempts["testclient"] = {
        "count": main._LOGIN_MAX_ATTEMPTS - 1,
        "window_start": (
            main._time.monotonic() - main._LOGIN_LOCKOUT_SECONDS - 1
        ),
        "locked_until": 0,
    }

    resp = client.post(
        "/admin/login",
        data={"token": "wrong"},
        follow_redirects=False,
    )

    assert resp.status_code == 401
    assert main._login_attempts["testclient"]["count"] == 1


def test_login_success_clears_failed_attempts(admin_token, monkeypatch, clear_login_attempts):
    """A successful login below the limit removes the client's failure record."""
    monkeypatch.setattr(main, "_LOGIN_MAX_ATTEMPTS", 3)

    for _ in range(main._LOGIN_MAX_ATTEMPTS - 1):
        resp = client.post(
            "/admin/login",
            data={"token": "wrong"},
            follow_redirects=False,
        )
        assert resp.status_code == 401

    assert len(main._login_attempts) == 1

    resp = client.post(
        "/admin/login",
        data={"token": VALID_TOKEN},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin"
    assert main._login_attempts == {}


def test_login_remaining_attempts_warning_shown(admin_token, monkeypatch, clear_login_attempts):
    """When within 2 attempts of the limit, the form shows how many attempts remain."""
    monkeypatch.setattr(main, "_LOGIN_MAX_ATTEMPTS", 5)

    # Three wrong attempts → 2 remaining → warning should appear.
    for _ in range(3):
        resp = client.post(
            "/admin/login",
            data={"token": "wrong"},
            follow_redirects=False,
        )

    assert resp.status_code == 401
    assert "attempt" in resp.text.lower()
    assert "remaining" in resp.text.lower()


# ── /admin/logout ─────────────────────────────────────────────────────


def test_logout_clears_cookie_and_redirects(signed_in_browser):
    """GET /admin/logout deletes the session cookie and redirects to /admin/login."""
    assert signed_in_browser.get("/admin").status_code == 200
    resp = signed_in_browser.get("/admin/logout", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/login"
    cookie = SimpleCookie(resp.headers["set-cookie"])[main._ADMIN_COOKIE_NAME]
    assert cookie["max-age"] == "0"
    assert cookie["path"] == "/"
    assert main._ADMIN_COOKIE_NAME not in signed_in_browser.cookies
    assert signed_in_browser.get("/admin").status_code == 401
    assert "Admin password" in signed_in_browser.get(resp.headers["location"]).text


def test_logout_works_without_existing_cookie(admin_token):
    """Logout with no cookie still redirects cleanly (no crash)."""
    resp = client.get("/admin/logout", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/login"


# ── Cookie-based /admin access ────────────────────────────────────────


def test_admin_valid_cookie_returns_dashboard(signed_in_browser):
    resp = signed_in_browser.get("/admin")
    assert resp.status_code == 200
    assert "Knowledge Base" in resp.text


def test_browser_session_expires_on_server_even_when_cookie_is_sent(admin_token, clear_login_attempts, monkeypatch):
    now = 1_750_000_000
    clock = Mock(wraps=main.time)
    clock.time.side_effect = lambda: now
    monkeypatch.setattr(main, "time", clock)
    with closing(TestClient(app, base_url="https://localhost")) as browser:
        login = browser.post("/admin/login", data={"token": admin_token}, follow_redirects=False)
        assert login.status_code == 303
        now += 12 * 60 * 60 - 1
        assert browser.get("/admin").status_code == 200

        now += 1
        expired = browser.get("/admin/provider-pause")
        assert main._ADMIN_COOKIE_NAME in expired.request.headers.get("cookie", "")
        assert expired.status_code == 403
        response = browser.get("/admin", headers={"Accept": "text/html"}, follow_redirects=True)
        assert [(r.status_code, r.headers["location"]) for r in response.history] == [(303, "/admin/login")]
        assert "Admin password" in response.text
        assert main._ADMIN_COOKIE_NAME not in browser.cookies
        assert browser.get("/admin", headers={"X-Admin-Token": admin_token}).status_code == 200


def test_old_password_cookie_is_rejected_and_cleared(admin_token):
    with closing(TestClient(app, base_url="https://localhost")) as browser:
        headers = {"Cookie": f"{main._ADMIN_COOKIE_NAME}={admin_token}"}
        assert browser.get("/admin").status_code == 401
        assert browser.get("/admin", headers=headers).status_code == 403
        assert browser.get("/admin/provider-pause", headers=headers).status_code == 403
        login = browser.get("/admin/login", headers=headers, follow_redirects=False)
        assert login.status_code == 200
        assert SimpleCookie(login.headers["set-cookie"])[main._ADMIN_COOKIE_NAME]["max-age"] == "0"


def test_session_cannot_extend_its_expiry_or_authenticate_as_a_script(signed_in_browser):
    credential = signed_in_browser.cookies[main._ADMIN_COOKIE_NAME]
    version, expiry, nonce, signature = credential.split(".")
    altered = f"{version}.{int(expiry) + 3600}.{nonce}.{signature}"
    with closing(TestClient(app, base_url="https://localhost")) as other:
        assert other.get("/admin", headers={"Cookie": f"{main._ADMIN_COOKIE_NAME}={altered}"}).status_code == 403
        assert other.get("/admin", headers={"X-Admin-Token": credential}).status_code == 403


def test_password_change_invalidates_old_sessions(signed_in_browser, monkeypatch):
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "replacement-test-password")
    assert signed_in_browser.get("/admin").status_code == 403


def test_successive_logins_issue_distinct_session_credentials(signed_in_browser, admin_token):
    first = signed_in_browser.cookies[main._ADMIN_COOKIE_NAME]
    next_login = signed_in_browser.post("/admin/login", data={"token": admin_token}, follow_redirects=False)
    assert next_login.status_code == 303
    assert signed_in_browser.cookies[main._ADMIN_COOKIE_NAME] != first
