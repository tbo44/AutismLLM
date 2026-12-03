"""Connector failures use synthetic responses only; never read real credentials."""
import io
import json
import subprocess
import urllib.error

import pytest

from scripts import sync_to_github as sync


@pytest.fixture(autouse=True)
def connector_environment(monkeypatch):
    monkeypatch.setenv("REPLIT_CONNECTORS_HOSTNAME", "connector.example.invalid")
    monkeypatch.setenv("REPL_IDENTITY", "synthetic-identity")


@pytest.mark.parametrize("payload", [
    [{"connector_name": "github", "settings": {"access_token": "synthetic-token"}}],
    {"items": [{"connector": "GitHub", "secrets": {"token": "synthetic-token"}}]},
    {"connections": [{"connector": "github", "settings": None,
                      "secrets": {"access_token": "synthetic-token"}}]},
])
def test_reads_supported_connector_shapes(monkeypatch, payload):
    def respond(request, timeout):
        assert request.full_url.endswith("/api/v2/connection?include_secrets=true")
        assert timeout == 10
        return io.BytesIO(json.dumps(payload).encode())
    monkeypatch.setattr(sync.urllib.request, "urlopen", respond)
    assert sync._get_github_token() == "synthetic-token"


@pytest.mark.parametrize("payload", [
    None, [], {"items": None}, {"connections": "invalid"}, [None],
    [{"connector": "github", "settings": {"access_token": 123}}],
    [{"connector": "github", "settings": {"access_token": " "}}],
    [{"connector": "github", "settings": [], "secrets": "invalid"}],
])
def test_missing_or_malformed_token_has_reconnect_guidance(monkeypatch, payload):
    monkeypatch.setattr(sync.urllib.request, "urlopen",
                        lambda *a, **kw: io.BytesIO(json.dumps(payload).encode()))
    with pytest.raises(sync.BackupFailure, match="Replit Integrations"):
        sync._get_github_token()


@pytest.mark.parametrize("error, guidance", [
    (urllib.error.HTTPError("https://example.invalid", 401, "private", {}, None),
     "connector authorization was rejected"),
    (urllib.error.HTTPError("https://example.invalid", 403, "private", {}, None),
     "connector authorization was rejected"),
    (urllib.error.HTTPError("https://example.invalid", 503, "private", {}, None),
     "HTTP 503"),
    (urllib.error.URLError("private"), "network/service availability"),
    (TimeoutError("private"), "network/service availability"),
])
def test_proxy_failure_is_actionable_and_sanitized(monkeypatch, error, guidance):
    def fail(*a, **kw):
        raise error
    monkeypatch.setattr(sync.urllib.request, "urlopen", fail)
    with pytest.raises(sync.BackupFailure, match=guidance) as exc:
        sync._get_github_token()
    assert "private" not in str(exc.value)


def test_invalid_json_is_actionable(monkeypatch):
    monkeypatch.setattr(sync.urllib.request, "urlopen",
                        lambda *a, **kw: io.BytesIO(b"not json"))
    with pytest.raises(sync.BackupFailure, match="connector proxy"):
        sync._get_github_token()


def test_git_diagnostics_redact_token(monkeypatch, capsys):
    monkeypatch.setattr(sync.subprocess, "run", lambda *a, **kw:
                        subprocess.CompletedProcess(a[0], 1, "synthetic-token",
                                                    "Authentication failed synthetic-token"))
    with pytest.raises(sync.GitCommandError) as exc:
        sync._run(["git", "push"], env={"MAYA_GITHUB_TOKEN": "synthetic-token"})
    assert "synthetic-token" not in exc.value.output
    assert "synthetic-token" not in capsys.readouterr().out
