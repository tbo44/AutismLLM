"""Startup status distinguishes a wait from a failure without leaking errors."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app import main


@pytest.fixture(autouse=True)
def isolate_startup(monkeypatch):
    monkeypatch.setattr(main, "_startup_complete", False)
    monkeypatch.setattr(main, "_startup_failed", False)
    monkeypatch.setattr(main, "_rag_system", None)


async def assert_status(client, expected):
    response = await client.get("/status")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "maya-autism-hounslow",
        "rag_ready": expected == "ready",
        "rag_status": expected,
    }
    health = await client.get("/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}


def test_loading_failure_and_successful_retry(monkeypatch, caplog):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        system = object()
        failure = RuntimeError("private startup exception: secret-path")

        async def initialize(*args):
            entered.set()
            await release.wait()
            if failure:
                raise failure
            return system

        monkeypatch.setattr(main, "_run_rag_work", initialize)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            await assert_status(client, "loading")
            startup = asyncio.create_task(main.initialize_rag_background())
            await asyncio.wait_for(entered.wait(), timeout=2)
            await asyncio.wait_for(assert_status(client, "loading"), timeout=1)
            release.set()
            await startup
            await assert_status(client, "failed")
            # Operators can still diagnose the error in server logs.
            assert str(failure) in caplog.text

            failure = None
            entered.clear()
            release.clear()
            retry = asyncio.create_task(main.initialize_rag_background())
            await asyncio.wait_for(entered.wait(), timeout=2)
            await assert_status(client, "loading")
            release.set()
            await retry
            assert main._rag_system is system
            await assert_status(client, "ready")

    asyncio.run(scenario())


def test_successful_reindex_recovers_status_after_startup_failure(monkeypatch):
    monkeypatch.setattr(main, "_startup_failed", True)
    monkeypatch.setattr(main, "_crawl_status", {})
    monkeypatch.setattr(main, "_record_reindex_result", Mock())
    system = object()
    monkeypatch.setattr(main, "_run_rag_work", AsyncMock(return_value=system))
    monkeypatch.setattr(
        "subprocess.run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr="")),
    )

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        ) as client:
            await assert_status(client, "failed")
            await main._run_reindex_only_background()
            assert main._rag_system is system
            await assert_status(client, "ready")

    asyncio.run(scenario())
