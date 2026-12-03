"""Exercise native crisis call links in the actual HTML and answer renderer."""

import json
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


class Links(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links = []
        self.depth = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            assert self.depth == 0, "Links must not be nested"
            self.depth += 1
            self.links.append(dict(attrs))

    def handle_endtag(self, tag):
        if tag == "a":
            self.depth -= 1


def render(payload):
    proc = subprocess.run(
        ["node", str(ROOT / "tests/acronym_runner.cjs")],
        input=json.dumps(payload), capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["result"]


def assert_call_links(html, count=1):
    calls = [a for a in Links(html).links if a.get("href", "").startswith("tel:")]
    for target, label in (
        ("999", "Call emergency services on 999"),
        ("116123", "Call Samaritans on 116 123"),
    ):
        matches = [a for a in calls if a["href"] == f"tel:{target}"]
        assert len(matches) == count
        for a in matches:
            assert a["aria-label"] == label
            assert a["class"] == "crisis-call"
            # Ordinary anchors participate in keyboard navigation and require activation.
            assert "tabindex" not in a
            assert "onclick" not in a
            assert "target" not in a


def test_banner_and_about_panel_have_native_call_links():
    assert_call_links((ROOT / "static/index.html").read_text(), count=2)


@pytest.mark.parametrize("raw", [
    "If you're in crisis or feel unable to stay safe: call 999, go to A&E. "
    "You can also call Samaritans on 116 123 (free, 24/7).",
    "## Important Note\nCall **999** or Samaritans **116 123**.",
    "Call 999 or Samaritans 116123.",
    "Call 999 or Samaritans 116\u00a0123.",
])
def test_plain_and_structured_crisis_answers(raw):
    assert_call_links(render({"op": "render", "raw": raw}))


def test_existing_links_and_longer_numbers_are_not_rewritten():
    html = render({"op": "render", "raw":
        "[999](https://example.org/999) [116 123](https://example.org/116123) "
        "1999 9990 1161234 abc999 <script>alert(999)</script>"})
    links = Links(html).links
    assert links[0]["href"] == "https://example.org/999"
    assert links[1]["href"] == "https://example.org/116123"
    assert len([a for a in links if a["href"].startswith("tel:")]) == 1
    assert "<script>" not in html


def test_source_disclaimer_has_call_links():
    assert_call_links(render({"op": "sources", "sources": [
        {"url": "https://example.org", "title": "Guidance"},
    ]}))


def test_touch_targets_and_visible_keyboard_focus():
    css = (ROOT / "static/styles.css").read_text()
    rules = css.split("a.crisis-call {", 1)[1].split("}", 1)[0]
    assert "min-height: 44px" in rules
    assert "white-space: nowrap" in rules
    assert "text-decoration: underline" in rules
    focus = css.split("a.crisis-call:focus-visible {", 1)[1].split("}", 1)[0]
    assert "outline: 3px solid currentColor" in focus
