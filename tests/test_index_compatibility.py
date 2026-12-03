"""Model identity checks use disposable Chroma stores and no model downloads."""

from unittest.mock import Mock

import numpy as np
import pytest

from rag.vector_store import UKAutismVectorStore, IndexCompatibilityError


@pytest.fixture
def store_factory(tmp_path, monkeypatch):
    class FakeModel:
        def __init__(self, name, **kwargs):
            self.dimension = 4 if name == "larger-model" else 3

        def get_sentence_embedding_dimension(self):
            return self.dimension

        def encode(self, texts):
            return np.array([[1.0] * self.dimension for _ in texts])

    monkeypatch.setattr("rag.vector_store.SentenceTransformer", FakeModel)
    monkeypatch.setenv("EMBEDDING_MODEL", "model-a")

    def make(**kwargs):
        return UKAutismVectorStore(str(tmp_path / "index"), **kwargs)

    return make


def chunk():
    return {
        "text": "Example knowledge",
        "metadata": {
            "source_name": "NHS", "chunk_index": 0, "total_chunks": 1,
            "url": "https://example.org", "title": "Example", "authority": 1,
            "crawled_at": "2026-12-03", "location_specific": False,
        },
    }


def test_new_index_records_identity_and_reopens(store_factory):
    store = store_factory()
    store.initialize()
    store.add_documents([chunk()])
    assert store.collection.metadata["embedding_model"] == "hub:sentence-transformers/model-a"
    assert store.collection.metadata["embedding_dimension"] == 3
    reopened = store_factory()
    reopened.initialize()
    assert reopened.search("Example")[0]["text"] == "Example knowledge"


@pytest.mark.parametrize("replacement", ["model-b", "larger-model"])
def test_startup_blocks_other_models_without_mutation(store_factory, monkeypatch, replacement):
    store = store_factory()
    store.initialize()
    store.add_documents([chunk()])
    original = store.collection.get(include=["embeddings", "documents", "metadatas"])
    metadata = dict(store.collection.metadata)
    monkeypatch.setenv("EMBEDDING_MODEL", replacement)
    reopened = store_factory()
    with pytest.raises(IndexCompatibilityError, match="python scripts/reindex.py"):
        reopened.initialize()
    assert reopened.collection.metadata == metadata
    unchanged = reopened.collection.get(include=["embeddings", "documents", "metadatas"])
    np.testing.assert_array_equal(unchanged.pop("embeddings"), original.pop("embeddings"))
    assert unchanged == original
    with pytest.raises(IndexCompatibilityError):
        reopened.search("Example")
    with pytest.raises(IndexCompatibilityError):
        reopened.add_documents([chunk()])
    assert reopened.collection.count() == 1


def test_setting_change_blocks_already_running_store(store_factory, monkeypatch):
    store = store_factory()
    store.initialize()
    monkeypatch.setenv("EMBEDDING_MODEL", "model-b")
    with pytest.raises(IndexCompatibilityError, match="changed after startup"):
        store.search("Example")
    with pytest.raises(IndexCompatibilityError):
        store.add_documents([chunk()])
    assert "changed after startup" in store.get_collection_stats()["error"]


@pytest.mark.parametrize("populated", [True, False])
def test_legacy_index_is_not_silently_adopted(store_factory, populated):
    store = store_factory()
    store.initialize()
    if populated:
        store.add_documents([chunk()])
    store.collection.modify(metadata={"description": "legacy"})
    reopened = store_factory()
    with pytest.raises(IndexCompatibilityError, match="no verified"):
        reopened.initialize()
    assert reopened.collection.metadata == {"description": "legacy"}
    assert reopened.collection.count() == int(populated)


def test_fresh_metadata_detects_external_model_change(store_factory):
    store = store_factory()
    store.initialize()
    store.client.get_collection(store.collection_name).modify(metadata={
        "embedding_model": "hub:sentence-transformers/model-b",
        "embedding_identity_version": 1, "embedding_dimension": 3,
    })
    with pytest.raises(IndexCompatibilityError):
        store.search("Example")


def test_standard_hub_alias_is_compatible(store_factory, monkeypatch):
    store = store_factory()
    store.initialize()
    monkeypatch.setenv("EMBEDDING_MODEL", "sentence-transformers/model-a")
    store_factory().initialize()
    store.check_compatibility()


def test_explicit_rebuild_allows_recovery_but_not_unsafe_append(store_factory, monkeypatch):
    store = store_factory()
    store.initialize()
    store.add_documents([chunk()])
    monkeypatch.setenv("EMBEDDING_MODEL", "model-b")
    rebuild = store_factory()
    rebuild.initialize(for_reindex=True)
    with pytest.raises(IndexCompatibilityError):
        rebuild.add_documents([chunk()])
    assert rebuild.collection.count() == 1
    rebuild.reset_collection()
    rebuild.add_documents([chunk()])
    assert rebuild.collection.metadata["embedding_model"].endswith("/model-b")
    store_factory().initialize()


@pytest.mark.parametrize("no_reset", [False, True])
def test_reindex_cli_recovers_only_with_explicit_reset(store_factory, monkeypatch, tmp_path, no_reset):
    from scripts import reindex

    store = store_factory()
    store.initialize()
    store.add_documents([chunk()])
    monkeypatch.setenv("EMBEDDING_MODEL", "model-b")
    monkeypatch.setattr("rag.vector_store.UKAutismVectorStore", store_factory)
    seed = tmp_path / "seed.jsonl"
    seed.write_text("{}\n")
    monkeypatch.setattr("rag.structured_importer.StructuredKnowledgeImporter.import_file",
                        lambda *args: [chunk()])
    monkeypatch.setattr("pathlib.Path.glob", lambda *args: iter([]))
    monkeypatch.setattr("sys.argv", ["reindex.py", "--seed-file", str(seed)]
                        + (["--no-reset"] if no_reset else []))
    if no_reset:
        with pytest.raises(SystemExit) as exc:
            reindex.main()
        assert exc.value.code == 1
        assert store.collection.metadata["embedding_model"].endswith("/model-a")
    else:
        reindex.main()
        rebuilt = store_factory()
        rebuilt.initialize()
        assert rebuilt.collection.count() == 1


def test_retriever_propagates_incompatibility_without_no_results_fallback():
    from rag.retriever import UKAutismRetriever

    store = Mock()
    store.search.side_effect = IndexCompatibilityError("rebuild required")
    llm = Mock()
    llm.enhance_query.return_value = "Example"
    with pytest.raises(IndexCompatibilityError):
        UKAutismRetriever(store, llm).retrieve("Example")


def test_answer_does_not_synthesize_using_incompatible_index():
    from rag.rag_system import UKAutismRAGSystem

    system = UKAutismRAGSystem()
    system.initialized = True
    system.llm_client = Mock()
    system.llm_client.check_content_appropriateness.return_value = {"appropriate": True}
    system.retriever = Mock()
    system.retriever.retrieve.side_effect = IndexCompatibilityError("rebuild required")
    result = system.answer_question("What autism support is available?")
    assert result["error"] == "index_incompatible"
    assert result["sources"] == []
    system.llm_client.synthesize_response.assert_not_called()


def test_startup_reports_incompatible_index_as_error(store_factory, monkeypatch):
    import asyncio
    from rag.rag_system import UKAutismRAGSystem, InitializationState

    store = store_factory()
    store.initialize()
    monkeypatch.setenv("EMBEDDING_MODEL", "model-b")
    monkeypatch.setattr("rag.rag_system.UKAutismVectorStore", store_factory)
    system = UKAutismRAGSystem()
    asyncio.run(system.initialize_async())
    assert system.init_state == InitializationState.ERROR
    assert system.initialized is False
    assert "python scripts/reindex.py" in system.init_error


def test_dashboard_shows_actionable_escaped_compatibility_warning(store_factory, monkeypatch):
    import app.main as main

    store = store_factory()
    store.initialize()
    monkeypatch.setenv("EMBEDDING_MODEL", "<different-model>")
    monkeypatch.setattr(main, "_rag_system", Mock(vector_store=store))
    health = main._read_kb_health()
    assert "python scripts/reindex.py" in health["compatibility_error"]
    html = main._render_admin_html(
        [], {"top_sources": [], "questions_7d": 0, "total_questions": 0},
        {**health, "compatibility_error": health["compatibility_error"] + "<script>bad()</script>"},
    )
    assert "python scripts/reindex.py" in html
    assert "&lt;script&gt;bad()" in html
    assert "<script>bad()" not in html


def test_storage_failure_never_creates_replacement_collection(store_factory, monkeypatch):
    store = store_factory()
    client = Mock()
    client.get_collection.side_effect = RuntimeError("storage unavailable")
    monkeypatch.setattr("rag.vector_store.chromadb.PersistentClient", lambda **kwargs: client)
    with pytest.raises(RuntimeError, match="storage unavailable"):
        store.initialize()
    client.create_collection.assert_not_called()
    client.delete_collection.assert_not_called()


def test_dashboard_keeps_compatibility_warning_when_startup_has_no_system(store_factory, monkeypatch):
    import app.main as main
    from rag.rag_system import UKAutismRAGSystem

    store = store_factory()
    store.initialize()
    monkeypatch.setenv("EMBEDDING_MODEL", "model-b")
    monkeypatch.setattr("rag.rag_system.UKAutismVectorStore", store_factory)
    monkeypatch.setattr("rag.rag_system.get_rag_system", UKAutismRAGSystem)
    monkeypatch.setattr(main, "_rag_system", None)
    monkeypatch.setattr(main, "_index_compatibility_error", None)
    with pytest.raises(IndexCompatibilityError):
        main._load_rag_system()
    assert main._rag_system is None
    assert "python scripts/reindex.py" in main._read_kb_health()["compatibility_error"]
    # A deliberate rebuild and successful reload clear the retained warning.
    rebuild = store_factory()
    rebuild.initialize(for_reindex=True)
    rebuild.reset_collection()
    main._load_rag_system()
    assert main._index_compatibility_error is None
    assert main._read_kb_health()["compatibility_error"] is None


def test_local_model_paths_are_not_assumed_compatible(store_factory, tmp_path):
    first = tmp_path / "model-a"
    second = tmp_path / "model-b"
    first.mkdir()
    second.mkdir()
    store_factory(embedding_model_path=str(first)).initialize()
    with pytest.raises(IndexCompatibilityError):
        store_factory(embedding_model_path=str(second)).initialize()
