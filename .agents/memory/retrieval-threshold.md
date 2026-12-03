---
name: Retrieval relevance threshold & coverage gap
description: Why short natural questions silently get "no answer", the 0.8 distance cut-off trade-off, and how the coverage test + acronym expansion guard it
---

# Retrieval relevance threshold (MIN_RELEVANCE_THRESHOLD = 0.8)

The retriever drops every ChromaDB hit whose cosine **distance** is >= 0.8 and,
if nothing survives, returns the "not in my knowledge base" fallback.

**The non-obvious gap:** with the `all-MiniLM-L6-v2` embeddings, SHORT / natural
phrasings of topics that ARE in the seed still score 0.8–1.4 even when the
correct chunk is the top hit — e.g. "What is an EHCP and how do I apply?" ≈ 1.07,
"How do I renew my Blue Badge?" ≈ 0.90. Only a precise, keyword-rich phrasing
("What is the EHCP annual review process for autism?" ≈ 0.51) clears the bar.
So the same question can silently get no answer or a good answer depending on
wording. This is a distance scale quirk, not missing data — though some "gap"
questions are also genuinely absent from the seed (e.g. there is NO general
"how to claim PIP" or "how to apply for an EHCP" entry; only appeal/review ones).

**Why:** lowering the threshold means more "no information" misses; raising it
risks answering from a weak, only-loosely-related chunk. Off-topic questions are
already filtered upstream by the LLM appropriateness check, so the real risk of
raising it is in-domain-but-wrong answers.

**How to apply:**
- Mitigation in place: `expand_query_with_synonyms` appends full forms for UK
  acronyms (EHCP→Education, Health and Care Plan, etc.). The retriever runs it as
  a *fallback* only when the first pass returns nothing below threshold.
  Expansion pulls the EHCP example from ~1.07 to ~0.61.
- Guard: `tests/test_retrieval_coverage.py` builds a fresh seed-only store and
  checks CORE_TOPICS retrieve below threshold; KNOWN_GAPS are `xfail(strict=True)`
  tripwires — if one starts passing, promote it into CORE_TOPICS.
- The coverage test is deterministic (no LLM): embeddings are deterministic, so
  borderline distances near 0.8 are stable, not flaky.

Treat an embedding revision change as a retrieval calibration change, not a
routine dependency update.

**Why:** the relevance gates were calibrated on distances produced by a
specific model; different weights can move relevant or unrelated topics
across either threshold without a seed or code change.

**How to apply:** evaluate the strict and second-tier recall and off-topic
assertions with both revisions before updating the test baseline.

## Offline enforcement on Replit

Use a kernel socket filter in a fresh process for the offline test phase.

**Why:** Replit's task runner denies unprivileged network namespaces, so a
passing check based only on `unshare --net` elsewhere won't work here.
Hugging Face's offline flag alone doesn't block other libraries' network calls.

**How to apply:** Keep model staging outside the blocked process. On Replit,
the host can provide `libseccomp` even when Nix Python cannot find it by name.

## Second-tier gate (July 2026)
- Recall fix that closed all five original KNOWN_GAPS without touching 0.8: when
  nothing clears the strict bar, `apply_relevance_gate` may return the SINGLE
  best chunk if distance < 1.45 AND distinctive words from the raw user question
  appear in the chunk TITLE (≥2 matches, or 1 match if distance < 1.0).
- **Why:** measured against the seed, truly off-topic questions score ≥ ~1.48,
  but in-domain-but-wrong ones ("housing benefit in Scotland") reach ~1.09 — a
  pure distance tier can't separate them; the title lexical anchor can.
- **How to apply:** the gate is shared by retriever and coverage tests; anchor on
  the RAW user question (not the LLM-enhanced query). Precision is guarded by
  off-topic tests in the coverage file — tune SECOND_TIER_* constants against them.

## Distance metric & seed wording
- ChromaDB distances here are squared-L2 on normalised embeddings ≈ 2× cosine distance, so the 0.8 threshold ≈ 0.4 cosine.
- **How to apply:** when a needed seed entry scores just above the bar, an FAQ-style title matching the natural question (e.g. "What is an EHCP and how do I apply for one? (…)") moves distance far more than rewording the body (~0.81 → ~0.69 in one case).

## Compound-topic overview seeds

For broad questions that must surface several distinct entitlements, add compact
overview records alongside the detailed procedural records. Use the broad natural
question as the overview title and name the entitlement in its concise
description. For respite, put the specific service types in a short title and
the natural question plus the next action in the description.

**Why:** long procedural chunks dilute the embedding signal, and raising the
strict 0.8 threshold admitted an in-domain-but-wrong housing result. Compact
overviews recovered the related carer benefits, Motability eligibility, and
respite route while preserving the existing precision guard.

**How to apply:** keep detailed guides for eligibility and steps; assert the
compound question returns every required overview below the strict threshold,
not through the single-hit second-tier fallback.
