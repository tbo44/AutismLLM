---
name: Rendered dashboard checks
description: Validate JavaScript after Python template rendering, not only HTTP responses.
---

Validate emitted JavaScript when changing scripts embedded in Python HTML templates.

**Why:** Python can turn JavaScript escape sequences into literal newlines. Login and dashboard requests can both succeed while the browser rejects the entire script and Preview reports an artifact error.

**How to apply:** Parse the rendered script with a JavaScript syntax checker. A successful HTTP response or a text-presence assertion does not establish that dashboard controls can run.

Real history-cache checks must prove the browser restored a document rather than
silently loading a replacement.

**Why:** Playwright disables back/forward caching by default. When enabled,
restoration does not emit another load event, and Chromium can show a previously
rendered dashboard after sign-out without granting access to new server requests.

**How to apply:** Remove the default cache-disabling launch argument, avoid request
routing, and assert a real persisted pageshow plus unchanged document identity.
Wait for history commits rather than another load event. Check cleared browser
state and server authentication separately after sign-out.