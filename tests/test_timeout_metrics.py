"""Timeout observability uses only bounded aggregates, never live provider reads."""

import asyncio
import json
from pathlib import Path
import re
import subprocess
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from rag import answerer, llm_client, timeout_metrics as metrics


@pytest.fixture(autouse=True)
def isolated_metrics(monkeypatch):
    monkeypatch.setattr(metrics, "_buckets", deque(maxlen=metrics.WINDOW_SECONDS + 1))
    monkeypatch.setattr(main, "_ADMIN_TOKEN", "test-timeout-admin")
    monkeypatch.setattr(main, "_log_question", Mock())


def test_bounded_window_expiry_and_fixed_schema(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(metrics, "monotonic", lambda: now[0])
    for _ in range(10000):
        metrics.ChatTimeoutState().record()
    assert len(metrics._buckets) == 1
    assert metrics.snapshot()["counts"] == {"provider": 0, "queue": 10000, "knowledge_base": 0}
    for second in range(1001, 2001):
        now[0] = float(second)
        state = metrics.ChatTimeoutState()
        state.phase("knowledge_base")
        state.record()
    assert len(metrics._buckets) <= 901
    assert metrics.snapshot() == {
        "counts": {"provider": 0, "queue": 0, "knowledge_base": 900},
        "window_seconds": 900, "total": 900,
        "scope": "serving_process", "resets_on_restart": True,
    }
    now[0] += 900
    assert metrics.snapshot()["total"] == 0
    with pytest.raises(ValueError):
        metrics.ChatTimeoutState().phase("private question")


def test_one_count_even_with_late_provider_timeout_and_concurrent_readers():
    state = metrics.ChatTimeoutState()
    state.phase("provider")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: (state.record(), metrics.snapshot()), range(500)))
    state.phase("knowledge_base")
    state.record()
    assert metrics.snapshot()["counts"] == {"provider": 1, "queue": 0, "knowledge_base": 0}


@pytest.mark.parametrize("stage", ["moderation", "enhancement", "synthesis"])
def test_provider_timeout_is_counted_once_without_sensitive_content(monkeypatch, stage, caplog):
    client = object.__new__(llm_client.UKAutismLLMClient)
    client.client = Mock()
    client.client.chat.completions.create.side_effect = httpx.ReadTimeout(
        "PRIVATE provider body credential question"
    )
    state = metrics.ChatTimeoutState()
    state.phase("knowledge_base")
    token = metrics.current_chat.set(state)
    try:
        with pytest.raises(answerer.ChatTimeout):
            client._complete(stage, messages=[{"content": "PRIVATE question"}], api_key="PRIVATE key")
        state.record()  # The route observes the same timeout.
    finally:
        metrics.current_chat.reset(token)
    assert metrics.snapshot()["counts"]["provider"] == 1
    assert metrics.snapshot()["total"] == 1
    assert "PRIVATE" not in str(metrics.snapshot()) + caplog.text


@pytest.mark.parametrize("failure", [None, httpx.ConnectError("not a timeout")])
def test_non_timeouts_do_not_increment(monkeypatch, failure):
    client = object.__new__(llm_client.UKAutismLLMClient)
    client.client = Mock()
    if failure:
        client.client.chat.completions.create.side_effect = failure
        with pytest.raises(httpx.ConnectError):
            client._complete("synthesis")
    else:
        client._complete("synthesis")
    assert metrics.snapshot()["total"] == 0


@pytest.mark.parametrize("phase", ["provider", "knowledge_base"])
def test_stalled_worker_and_queued_chat_have_distinct_counts(monkeypatch, phase):
    async def scenario():
        entered, release = Event(), Event()

        def blocked_answer(*args, **kwargs):
            if phase == "provider":
                client = object.__new__(llm_client.UKAutismLLMClient)
                client.client = Mock()

                def stalled(**kwargs):
                    entered.set()
                    assert release.wait(3)
                    raise httpx.ReadTimeout("PRIVATE body")

                client.client.chat.completions.create.side_effect = stalled
                return client._complete("synthesis")
            entered.set()
            assert release.wait(3)
            return {"answer": "finished", "sources": []}

        monkeypatch.setattr(main, "_CHAT_TIMEOUT_SECONDS", 0.15)
        monkeypatch.setattr(main, "_load_rag_system", lambda: SimpleNamespace(answer_question=blocked_answer))
        for name in ("_read_feedback_log", "_read_questions_stats", "_read_kb_health"):
            monkeypatch.setattr(main, name, Mock(side_effect=AssertionError("Must not read dashboard logs")))
        with ThreadPoolExecutor(max_workers=1) as executor:
            monkeypatch.setattr(main, "_rag_executor", executor)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=main.app), base_url="https://test",
            ) as api:
                first = asyncio.create_task(api.post("/chat", json={"question": "PRIVATE ordinary question"}))
                try:
                    assert await asyncio.to_thread(entered.wait, 1)
                    second = asyncio.create_task(api.post("/chat", json={"question": "PRIVATE queued question"}))
                    await asyncio.gather(first, second)
                    response = await asyncio.wait_for(api.get(
                        "/admin/chat-timeouts", headers={"X-Admin-Token": "test-timeout-admin"},
                    ), 0.5)
                    assert response.headers["cache-control"] == "no-store"
                    counts = dict.fromkeys(metrics.CAUSES, 0)
                    counts[phase] = 1
                    counts["queue"] = 1
                    assert response.json()["counts"] == counts
                    assert response.json()["total"] == 2
                    assert "PRIVATE" not in response.text
                finally:
                    release.set()
                    await main._run_rag_work(lambda: None)
                # Late worker exceptions must not count the same chat again.
                assert metrics.snapshot()["total"] == 2
                main._log_question.assert_not_called()

    asyncio.run(scenario())


def test_summary_requires_auth_and_supports_staff_session(monkeypatch):
    read = Mock(wraps=metrics.snapshot)
    monkeypatch.setattr(metrics, "snapshot", read)
    api = TestClient(main.app, base_url="https://test")
    assert api.get("/admin/chat-timeouts").status_code == 401
    assert api.get("/admin/chat-timeouts", headers={"X-Admin-Token": "wrong"}).status_code == 403
    read.assert_not_called()
    # Use the same signed cookie mechanism as the dashboard, without real secrets.
    api.cookies.set(main._ADMIN_COOKIE_NAME, main._new_admin_session())
    assert api.get("/admin/chat-timeouts").status_code == 200


def test_dashboard_shows_counts_and_refresh_without_loading_provider(monkeypatch):
    monkeypatch.setattr(main, "_rag_system", None)
    monkeypatch.setattr(main, "_load_rag_system", Mock(side_effect=AssertionError("No RAG load")))
    api = TestClient(main.app)
    html = api.get("/admin", headers={"X-Admin-Token": "test-timeout-admin"}).text
    assert "Recent chat timeouts" in html
    assert "Last 15 minutes" in html
    assert "counts reset on restart" in html
    for cause in metrics.CAUSES:
        assert f'id="timeout-{cause}">0</span>' in html
    assert "fetch('/admin/chat-timeouts'" in html
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("admin_timeout_counts_runner.cjs"))],
        input=json.dumps({"script": script}), text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
