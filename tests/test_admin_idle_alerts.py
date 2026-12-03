"""Idle alert refresh is read-only, session-authenticated and independent of crawls."""

import json
import re
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient

import app.main as main


def test_idle_refresh_sees_scheduled_failure_without_crawl_token(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "idle-staff-test")
    monkeypatch.delenv("ADMIN_CRAWL_TOKEN", raising=False)
    monkeypatch.setenv("REINDEX_ALERT_EMAIL_TO", "staff@example.invalid")
    monkeypatch.setattr(main.notifications, "_THROTTLE_FILE", tmp_path / "throttle")
    monkeypatch.setattr(main, "_read_reindex_history", lambda: [])
    monkeypatch.setattr(main, "_reindex_logger", Mock())
    monkeypatch.setattr(main, "_crawl_status", {
        "running": False, "last_run": None, "last_result": None, "alert": None,
    })
    # Simulate successful transport recording a timestamp, without sending mail.
    def sent(*args):
        main.notifications._THROTTLE_FILE.write_text(datetime.now(timezone.utc).isoformat())

    monkeypatch.setattr(main.notifications, "notify_reindex_failure_async", sent)
    with closing(TestClient(main.app, base_url="https://testserver")) as http:
        assert http.get("/admin/crawl/status").status_code == 401
        assert http.get("/admin/crawl/status", headers={"X-Admin-Token": "wrong"}).status_code == 403
        http.cookies.set(main._ADMIN_COOKIE_NAME, main._new_admin_session())
        before = http.get("/admin/crawl/status")
        assert before.status_code == 200
        assert before.json()["email_alerts"]["throttled"] is False
        main._record_reindex_result("scheduled", {"success": False, "error": "test failure"})
        after = http.get("/admin/crawl/status")
        assert after.status_code == 200
        payload = after.json()
        assert payload["running"] is False
        assert payload["alert"]["source"] == "scheduled"
        assert payload["email_alerts"]["throttled"] is True
        assert payload["email_alerts"]["last_sent_at"]
        # Staff read access must not grant crawl or email-send permissions.
        for endpoint in ("/admin/crawl", "/admin/crawl/expiring", "/admin/reindex", "/admin/alerts/test"):
            assert http.post(endpoint).status_code == 503
        monkeypatch.setenv("ADMIN_CRAWL_TOKEN", "idle-crawl-test")
        assert http.post("/admin/crawl").status_code == 401
        assert http.get("/admin/crawl/status", headers={
            "Authorization": "Bearer wrong",
        }).status_code == 403
        http.cookies.clear()
        assert http.get("/admin/crawl/status", headers={
            "Authorization": "Bearer idle-crawl-test",
        }).status_code == 200
        assert http.get("/admin/crawl/status", headers={
            "X-Admin-Token": "idle-staff-test",
        }).status_code == 200
        http.cookies.set(main._ADMIN_COOKIE_NAME, "expired-or-invalid")
        assert http.get("/admin/crawl/status").status_code == 403

    html = main._render_admin_html(
        [], {"top_sources": [], "questions_7d": 0, "total_questions": 0},
        {**before.json(), "schedule": {"enabled": False}},
    )
    script, = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL)
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("admin_idle_alerts_runner.cjs"))],
        input=json.dumps({"script": script, "scheduled": payload}),
        text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
