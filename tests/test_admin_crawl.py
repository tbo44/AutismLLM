"""Admin crawl status uses post-deduplication counts, without live services."""

import asyncio
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import app.main as main
import rag.crawler as crawler


def _chunk(url, index=0):
    return {
        "text": f"Test content {index}",
        "metadata": {"url": url, "chunk_index": index},
    }


@pytest.fixture
def admin_crawl(monkeypatch, tmp_path):
    # Even accidental file writes stay away from the project's crawl/index data.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "_crawl_status", {
        "running": False,
        "last_run": "2000-01-01T00:00:00Z",
        "last_result": {"success": False, "total_chunks": 999},
        "alert": None,
    })
    monkeypatch.setattr(main, "_rag_system", None)
    monkeypatch.setattr(main, "_startup_complete", False)
    real_record_result = main._record_reindex_result
    record_result = Mock()
    monkeypatch.setattr(main, "_record_reindex_result", record_result)
    reload_rag = Mock(return_value=object())
    monkeypatch.setattr(main, "_initialize_rag_sync", reload_rag)

    crawl = AsyncMock(return_value=[])
    save = Mock()
    # Keep the real filtering so a seed duplicate cannot be counted as new.
    dedupe = Mock(wraps=crawler.dedupe_crawled_chunks)
    monkeypatch.setattr(crawler, "crawl_and_chunk_all", crawl)
    monkeypatch.setattr(crawler, "save_crawled_chunks", save)
    monkeypatch.setattr(crawler, "dedupe_crawled_chunks", dedupe)

    store = Mock()
    store_cls = Mock(return_value=store)
    monkeypatch.setattr("rag.vector_store.UKAutismVectorStore", store_cls)
    importer = Mock()
    monkeypatch.setattr(
        "rag.structured_importer.StructuredKnowledgeImporter",
        Mock(return_value=importer),
    )
    return SimpleNamespace(
        crawl=crawl, save=save, dedupe=dedupe, store=store,
        importer=importer, reload_rag=reload_rag, record_result=record_result,
        real_record_result=real_record_result,
    )


@pytest.mark.parametrize("case", ["mixed", "all_duplicates", "empty"])
def test_admin_crawl_reports_post_deduplication_counts(admin_crawl, case):
    seed = [_chunk("https://example.com/seed"), _chunk("https://example.com/other")]
    duplicate = [_chunk("https://example.com/seed", i) for i in range(2)]
    # Multiple chunks from one new page must all survive deduplication.
    unique = [_chunk("https://example.com/new", i) for i in range(3)]
    crawled, retained = {
        "mixed": (duplicate + unique, unique),
        "all_duplicates": (duplicate, []),
        "empty": ([], []),
    }[case]
    admin_crawl.crawl.return_value = crawled
    admin_crawl.importer.import_file.return_value = seed
    admin_crawl.store.get_collection_stats.return_value = {
        "total_chunks": len(seed) + len(retained),
    }

    asyncio.run(main._run_crawl_and_reindex_background())

    admin_crawl.crawl.assert_awaited_once_with(
        only_urls=None, refresh_report={"failed_urls": []},
    )
    if crawled:
        admin_crawl.save.assert_called_once_with(crawled)
    else:
        admin_crawl.save.assert_not_called()
    admin_crawl.dedupe.assert_called_once_with(
        crawled, {"https://example.com/seed", "https://example.com/other"},
    )
    admin_crawl.importer.import_file.assert_called_once_with(
        "data/maya_hounslow_knowledge_seed.jsonl",
    )
    admin_crawl.store.initialize.assert_called_once_with()
    admin_crawl.store.reset_collection.assert_called_once_with()
    admin_crawl.store.add_documents.assert_called_once_with(seed + retained)
    result = main._crawl_status["last_result"]
    assert result["success"] is True
    assert result["index_success"] is True
    assert result["reload_success"] is True
    assert result["seed_chunks"] == 2
    assert result["crawled_chunks"] == len(retained)
    assert result["total_chunks"] == 2 + len(retained)
    assert result["failed_refresh_count"] == 0
    assert result["failed_refresh_urls"] == []


def test_admin_crawl_replaces_stale_result_and_finishes(admin_crawl):
    async def crawl_while_running(**kwargs):
        assert main._crawl_status["running"] is True
        assert main._crawl_status["last_result"] is None
        return [_chunk("https://example.com/new")]

    admin_crawl.crawl.side_effect = crawl_while_running
    admin_crawl.importer.import_file.return_value = []
    admin_crawl.store.get_collection_stats.return_value = {"total_chunks": 1}

    asyncio.run(main._run_crawl_and_reindex_background())

    assert main._crawl_status["running"] is False
    result = main._crawl_status["last_result"]
    assert result is not None
    assert result["success"] is True
    assert result["total_chunks"] == 1
    assert result["elapsed_seconds"] >= 0
    assert main._crawl_status["last_run"] != "2000-01-01T00:00:00Z"
    datetime.fromisoformat(main._crawl_status["last_run"].replace("Z", "+00:00"))
    admin_crawl.reload_rag.assert_called_once_with()
    assert main._rag_system is admin_crawl.reload_rag.return_value
    assert main._startup_complete is True
    admin_crawl.record_result.assert_called_once_with("manual-crawl", result)


@pytest.mark.parametrize("already_running", [True, False])
@pytest.mark.parametrize("failed_refresh", [True, False])
def test_successful_rebuild_with_failed_reload_is_reported_accurately(
    admin_crawl, monkeypatch, already_running, failed_refresh,
):
    """A failed hot reload is not a failed rebuild or a refreshed assistant."""
    original_rag = object() if already_running else None
    monkeypatch.setattr(main, "_rag_system", original_rag)
    monkeypatch.setattr(main, "_startup_complete", already_running)
    admin_crawl.reload_rag.side_effect = RuntimeError("Model reload unavailable")
    admin_crawl.importer.import_file.return_value = [_chunk("https://example.com/seed")]
    admin_crawl.store.get_collection_stats.return_value = {"total_chunks": 1}
    failed_urls = ["https://example.com/unavailable"] if failed_refresh else []

    async def crawl(**kwargs):
        kwargs["refresh_report"]["failed_urls"] = failed_urls
        return []

    admin_crawl.crawl.side_effect = crawl
    history_logger = Mock()
    notify = Mock()
    monkeypatch.setattr(main, "_reindex_logger", history_logger)
    monkeypatch.setattr(main.notifications, "notify_reindex_failure_async", notify)
    record = Mock(wraps=admin_crawl.real_record_result)
    monkeypatch.setattr(main, "_record_reindex_result", record)

    asyncio.run(main._run_crawl_and_reindex_background(source="manual-expiring-crawl"))

    result = main._crawl_status["last_result"]
    assert result["success"] is False
    assert result["index_success"] is True
    assert result["reload_success"] is False
    assert result["total_chunks"] == result["seed_chunks"] == 1
    assert result["crawled_chunks"] == 0
    assert result["failed_refresh_urls"] == failed_urls
    assert result["failed_refresh_count"] == len(failed_urls)
    assert "Index rebuilt successfully" in result["error"]
    assert "Model reload unavailable" in result["error"]
    assert "running assistant was not refreshed" in result["error"]
    assert main._crawl_status["running"] is False
    datetime.fromisoformat(main._crawl_status["last_run"].replace("Z", "+00:00"))
    assert main._rag_system is original_rag
    assert main._startup_complete is already_running
    admin_crawl.store.add_documents.assert_called_once()
    admin_crawl.reload_rag.assert_called_once_with()
    record.assert_called_once_with("manual-expiring-crawl", result)
    history_logger.info.assert_not_called()
    assert "FAILURE" in history_logger.warning.call_args.args[0]
    assert "running assistant was not refreshed" in history_logger.warning.call_args.args[0]
    alert = main._crawl_status["alert"]
    assert alert["message"].startswith("Assistant reload failed (manual-expiring-crawl):")
    notify.assert_called_once_with("manual-expiring-crawl", result["error"], alert["at"])

    # Both initial HTML and live polling must identify the reload phase correctly.
    html = main._render_admin_html(
        [], {"top_sources": [], "questions_7d": 0, "total_questions": 0},
        main._crawl_status,
    )
    assert '>Reload failed</span>' in html
    assert "Index rebuilt successfully" in html
    script, = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL)
    executed = subprocess.run(
        ["node", str(Path(__file__).with_name("admin_history_runner.cjs"))],
        input=json.dumps({"script": script, "statusSnapshots": [main._crawl_status]}),
        text=True, capture_output=True, timeout=15,
    )
    assert executed.returncode == 0, executed.stderr
    snapshot, = json.loads(executed.stdout)
    assert "Reload failed" in snapshot["badge"]
    assert snapshot["message"].startswith("Assistant reload failed:")
    assert "Index rebuilt successfully" in snapshot["details"]
    assert "running assistant was not refreshed" in snapshot["message"]
    assert "finished successfully" not in snapshot["message"]
