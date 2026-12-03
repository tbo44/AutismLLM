---
name: Chat provider admission
description: Why the chat work queue preserves single-flight provider admission.
---

Keep one provider-backed answer pipeline at a time per server process unless explicitly changing the provider admission policy.

**Why:** The original synchronous flow serialised answers. Simply using a general worker pool would let multiple chats start provider requests before the first 429 could establish the shared pause. A worker that keeps running after its caller is cancelled must still count as in flight.

**How to apply:** Keep lightweight routes independent of the chat queue. When changing chat offloading or timeouts, verify that the next waiting chat sees a 429 cooldown before it can make its own provider call.

Treat the user-facing deadline and the end of a synchronous provider call as separate events. Socket timeouts are per phase or read, and a response can arrive after the user sees a timeout. Reject new provider attempts after the deadline, but keep the running worker occupied until it exits and record a real 429 even if it arrived late.

Use cancellable async connection I/O behind the synchronous pipeline, rather than freeing admission when a timer stops waiting for a thread. Preserve a 429 from its headers without waiting for its body.

**Why:** A provider can trickle bytes indefinitely under a per-read timeout. Abandoning its thread does not stop that connection, and a stalled error body must not hide a known rate limit. Connection cleanup must finish before releasing the worker.

**How to apply:** When changing the SDK or transport, verify deadline cancellation with a trickling stream and ensure the next chat starts only after closure. Keep Retry-After and the shared cooldown when the deadline interrupts cleanup after 429 headers.

Keep crisis guidance outside the whole knowledge-base queue, not just ahead of calls to the provider or in the error fallback. A stalled initialization never reaches either of those checks. Verify that a crisis request completes before releasing the blocked worker, while ordinary questions still wait their turn.

Test browser abandonment with an explicit ASGI disconnect event as well as
cancelling the requesting task.

**Why:** In-process HTTP clients can propagate task cancellation to the route,
masking the fact that a real browser disconnect need not cancel a normal HTTP
handler. Passing cancellation tests alone does not establish queue removal.

**How to apply:** Deliver the complete body first, occupy the single worker,
then inject the disconnect without cancelling the route. Drain the worker
before asserting that no abandoned provider call ran.

Abandonment must stop later provider stages without interrupting the current
response or freeing its worker.

**Why:** An early successful response otherwise lets an abandoned chat continue
through enhancement and synthesis; interrupting that response instead can lose
a late 429 needed by the next chat.

**How to apply:** Keep abandonment separate from transport cancellation, check it
at stage boundaries, and verify that the next chat retains independent state.

Timeout diagnostics describe the phase where waiting expired, not a proven root
cause. Treat a user-facing deadline and a later provider timeout as one incident.

**Why:** The sole worker can continue cleaning up after the route has returned.
Counting both observations would exaggerate provider incidents, while a queued
timeout alone does not prove that the provider was responsible for the wait.

**How to apply:** Preserve per-chat count-once ownership when changing deadline or
worker handling, and keep operational counters separate from question analytics.
