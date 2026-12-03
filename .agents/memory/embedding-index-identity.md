---
name: Embedding index identity policy
description: Why unknown model provenance blocks retrieval and how local models are treated.
---

Treat an index with unknown embedding provenance as incompatible, even if its
vector dimension matches. Do not infer its model from the app's current default
or stamp existing vectors with that default.

**Why:** Different embedding models can have identical vector sizes but
incompatible semantic spaces. Historical collections contain no proof of which
model produced their vectors; assuming one can produce plausible wrong advice.

**How to apply:** Require an operator-approved rebuild for unknown provenance.
Keep compatibility detection read-only. Local model paths are conservatively
distinct from Hub names; deployment paths and mutable weights are not proof of
equivalence. If extending identity tracking, prefer pinned revisions or content
fingerprints over guessing equivalence from a basename or dimension.
