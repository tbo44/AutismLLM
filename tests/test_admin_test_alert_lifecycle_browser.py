"""Real browser lifecycle checks; isolated storage and mocked delivery only.

Run with:
    python -m pytest tests/test_admin_test_alert_lifecycle_browser.py -q
"""

import shutil
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

import app.main as main
from app.test_alert_attempts import TestAlertAttemptStore


PENDING_KEY = "maya_admin_pending_test_alert"
TOKEN_KEY = "maya_admin_crawl_token"
UNCERTAIN = (
    "Could not confirm whether the test email was sent. "
    "Check your connection, then click Send test email again."
)


@pytest.fixture
def alert_server(tmp_path, monkeypatch):
    """No lifespan, providers, real credentials, project files, or mail transport."""
    monkeypatch.chdir(tmp_path)
    token = "isolated-lifecycle-admin"
    monkeypatch.setattr(main, "_ADMIN_TOKEN", token)
    monkeypatch.setattr(main, "_ADMIN_SESSION_SECRET", b"isolated-lifecycle-signing-key")
    monkeypatch.setenv("ADMIN_CRAWL_TOKEN", token)
    monkeypatch.setattr(main, "_login_attempts", {})
    monkeypatch.setattr(main, "_startup_complete", True)
    monkeypatch.setattr(main, "_rag_system", None)
    monkeypatch.setattr(main, "_crawl_status", {
        "running": False, "last_run": None, "last_result": None, "alert": None,
    })
    store = TestAlertAttemptStore(tmp_path / "attempts.sqlite3")
    monkeypatch.setattr(main, "_test_alert_store", store)
    monkeypatch.setattr(main, "_test_alert_tasks", set())
    delivery = Mock(return_value={
        "sent": True, "configured": True,
        "recipient": "isolated@example.test", "error": None,
    })
    monkeypatch.setattr(main.notifications, "send_test_alert", delivery)
    monkeypatch.setattr(main.notifications, "get_status", lambda: {"configured": False})

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(main.app, lifespan="off", log_level="error"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        yield SimpleNamespace(
            url=f"http://127.0.0.1:{port}", token=token, delivery=delivery, store=store,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive()
        assert not main._test_alert_tasks


@pytest.fixture
def lifecycle_browser():
    with sync_playwright() as playwright:
        # Playwright disables BFCache by default. Do not use request routing,
        # CDP sessions, or synthetic pageshow events: they can mask eviction.
        browser = playwright.chromium.launch(
            headless=True,
            executable_path=shutil.which("chromium"),
            ignore_default_args=["--disable-back-forward-cache"],
        )
        context = browser.new_context()
        context.add_init_script("""
            window.lifecycleShows = [];
            window.lifecycleDocument = crypto.randomUUID();
            window.addEventListener('pageshow', event => {
                window.lifecycleShows.push(event.persisted);
            });
        """)
        try:
            yield context
        finally:
            context.close()
            browser.close()


def sign_in(page, server):
    page.get_by_label("Admin password").fill(server.token)
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_url(server.url + "/admin")
    expect(page.locator("#testAlertBtn")).to_be_enabled()


def open_dashboard(context, server):
    page = context.new_page()
    page.goto(server.url + "/admin")
    sign_in(page, server)
    return page


def stored(page, key):
    return page.evaluate("key => sessionStorage.getItem(key)", key)


def lose_completed_response(page, server):
    """Let the real endpoint finish mocked delivery, then hide its result from UI."""
    requests, dialogs, errors = [], [], []
    page.on("request", lambda request: requests.append(request)
            if request.url == server.url + "/admin/alerts/test"
            and request.method == "POST" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))

    def accept(dialog):
        dialogs.append(dialog.type)
        if dialog.type == "prompt":
            dialog.accept(server.token)
        else:
            assert dialog.type == "confirm"
            assert "duplicate delivery" in dialog.message
            dialog.accept()

    page.on("dialog", accept)
    page.evaluate("""() => {
        const original = window.fetch;
        let loseNext = true;
        window.fetch = async function(url, options) {
            const response = await original.apply(this, arguments);
            if (url === '/admin/alerts/test' && loseNext) {
                loseNext = false;
                await response.text();
                throw new TypeError('Isolated lost-response simulation');
            }
            return response;
        };
    }""")
    page.get_by_role("button", name="Send test email").click()
    expect(page.locator("#testAlertMsg")).to_have_text(UNCERTAIN)
    expect(page.locator("#testAlertBtn")).to_be_enabled()
    expect(page.locator("#newTestAlertBtn")).to_be_enabled()
    assert dialogs == ["prompt", "confirm"]
    assert len(requests) == 1
    key = requests[0].headers["idempotency-key"]
    assert len(key) == 32
    assert stored(page, PENDING_KEY) == key
    assert page.evaluate("_testAlertKey") == key
    assert stored(page, TOKEN_KEY) is None  # Prompt credentials are never retained.
    assert server.store.read(key)[0] == "completed"
    server.delivery.assert_called_once_with()
    return SimpleNamespace(
        key=key, requests=requests, dialogs=dialogs, errors=errors, dialog_handler=accept,
    )


@pytest.mark.browser
def test_pending_test_email_survives_real_back_and_forward_cache(
    alert_server, lifecycle_browser,
):
    server = alert_server
    page = open_dashboard(lifecycle_browser, server)
    # Put a neutral same-origin document before the dashboard in history.
    page.goto(server.url + "/health")
    page.goto(server.url + "/admin")
    attempt = lose_completed_response(page, server)
    document = page.evaluate("window.lifecycleDocument")

    # A cached document does not fire load again; wait for the history commit
    # and actual pageshow instead of Playwright's normal load-event wait.
    page.go_back(wait_until="commit")
    page.wait_for_url(server.url + "/health", wait_until="commit")
    page.go_forward(wait_until="commit")
    page.wait_for_url(server.url + "/admin", wait_until="commit")
    page.wait_for_function("window.lifecycleShows.at(-1) === true")
    assert page.evaluate("window.lifecycleDocument") == document
    assert stored(page, PENDING_KEY) == attempt.key
    assert page.evaluate("_testAlertKey") == attempt.key
    expect(page.locator("#testAlertMsg")).to_have_text(UNCERTAIN)

    page.goto(server.url + "/health")
    page.go_back(wait_until="commit")
    page.wait_for_url(server.url + "/admin", wait_until="commit")
    page.wait_for_function("window.lifecycleShows.length === 3")
    assert page.evaluate("window.lifecycleShows") == [False, True, True]
    assert page.evaluate("window.lifecycleDocument") == document
    assert len(attempt.requests) == 1  # Restoration must not send automatically.
    server.delivery.assert_called_once_with()
    page.get_by_role("button", name="Send test email").click()
    expect(page.locator("#testAlertMsg")).to_have_text("Email sent to isolated@example.test.")
    assert [r.headers["idempotency-key"] for r in attempt.requests] == [
        attempt.key, attempt.key,
    ]
    assert attempt.dialogs == ["prompt", "confirm", "prompt"]  # Retry, not new-send.
    assert stored(page, PENDING_KEY) is None
    assert page.evaluate("_testAlertKey") == ""
    server.delivery.assert_called_once_with()
    assert attempt.errors == []


@pytest.mark.browser
def test_closed_dashboard_tab_does_not_copy_pending_attempt_to_new_tab(
    alert_server, lifecycle_browser,
):
    server = alert_server
    page = open_dashboard(lifecycle_browser, server)
    attempt = lose_completed_response(page, server)
    # Keep the browser session alive, but close the actual dashboard tab.
    keeper = lifecycle_browser.new_page()
    keeper.goto(server.url + "/health")
    page.close()
    reopened = lifecycle_browser.new_page()  # No opener/sessionStorage clone.
    reopened.goto(server.url + "/admin")
    expect(reopened.locator("#testAlertBtn")).to_be_enabled()
    assert stored(reopened, PENDING_KEY) is None
    assert stored(reopened, TOKEN_KEY) is None
    assert reopened.evaluate("_testAlertKey") == ""
    expect(reopened.locator("#testAlertMsg")).to_be_empty()
    server.delivery.assert_called_once_with()
    assert server.store.read(attempt.key)[0] == "completed"
    assert_new_attempt_requires_confirmation(reopened, server, attempt.key)
    assert attempt.errors == []


def assert_new_attempt_requires_confirmation(page, server, old_key):
    """No forgotten attempt is silently resumed or resent after a clear boundary."""
    requests, confirmations = [], []
    allow = False
    page.on("request", lambda r: requests.append(r)
            if r.url == server.url + "/admin/alerts/test" and r.method == "POST" else None)

    def answer(dialog):
        if dialog.type == "prompt":
            dialog.accept(server.token)
        else:
            assert dialog.type == "confirm"
            assert "duplicate delivery" in dialog.message
            assert "inbox" in dialog.message
            confirmations.append(dialog.message)
            dialog.accept() if allow else dialog.dismiss()

    page.on("dialog", answer)
    page.get_by_role("button", name="Send test email").click()
    assert len(confirmations) == 1
    assert requests == []
    assert stored(page, PENDING_KEY) is None
    server.delivery.assert_called_once_with()
    allow = True
    page.get_by_role("button", name="Send test email").click()
    expect(page.locator("#testAlertMsg")).to_have_text("Email sent to isolated@example.test.")
    assert len(confirmations) == 2
    assert len(requests) == 1
    assert requests[0].headers["idempotency-key"] != old_key
    assert server.delivery.call_count == 2
    assert stored(page, PENDING_KEY) is None
    assert stored(page, TOKEN_KEY) is None
    assert server.store.read(old_key)[0] == "completed"


@pytest.mark.browser
def test_returning_after_sign_out_cannot_resurrect_pending_test_email(
    alert_server, lifecycle_browser,
):
    server = alert_server
    page = open_dashboard(lifecycle_browser, server)
    attempt = lose_completed_response(page, server)
    # Sign-out must clear both browser keys, not the server's duplicate protection.
    page.evaluate("""token => {
        sessionStorage.setItem('maya_admin_crawl_token', token);
        _crawlToken = token;
    }""", server.token)
    page.get_by_role("link", name="Sign out").click()
    page.wait_for_url(server.url + "/admin/login")
    assert stored(page, PENDING_KEY) is None
    assert stored(page, TOKEN_KEY) is None
    server.delivery.assert_called_once_with()

    page.go_back(wait_until="commit")
    # Chromium may restore the already-rendered dashboard even though the
    # cookie was deleted. That must not resurrect its in-memory retry key.
    if page.url == server.url + "/admin":
        assert page.evaluate("_testAlertKey") == ""
        assert page.evaluate("_crawlToken") == ""
    assert stored(page, PENDING_KEY) is None
    assert stored(page, TOKEN_KEY) is None
    assert len(attempt.requests) == 1
    # A new authenticated request, unlike a cached image of the dashboard,
    # must require sign-in again.
    response = lifecycle_browser.request.get(
        server.url + "/admin", headers={"Accept": "text/html"}, max_redirects=0,
    )
    assert response.status == 303
    assert response.headers["location"] == "/admin/login"
    page.goto(server.url + "/admin")
    expect(page.get_by_label("Admin password")).to_be_visible()
    sign_in(page, server)
    assert stored(page, PENDING_KEY) is None
    assert stored(page, TOKEN_KEY) is None
    assert page.evaluate("_testAlertKey") == ""
    expect(page.locator("#testAlertMsg")).to_be_empty()
    # Replace the first page's dialog handler before checking a fresh send.
    page.remove_listener("dialog", attempt.dialog_handler)
    assert_new_attempt_requires_confirmation(page, server, attempt.key)
    assert attempt.errors == []
