---
name: CPU-only publishing
description: Prevent GPU dependency bloat from blocking Maya publishing.
---

Keep Maya's embedding runtime CPU-only unless a GPU runtime is explicitly required.

**Why:** A publish failed at image packaging with the explicit 8 GiB limit. Default PyTorch had pulled in several GB of CUDA and Triton dependencies, despite Maya not requiring GPU inference. Replacing PyTorch does not automatically uninstall those transitive packages.

**How to apply:** Preserve the CPU-only dependency constraint and publish exclusions for leftover GPU packages and package download caches. Keep the Hugging Face model cache: it is used by offline retrieval checks. Check a real local embedding after changing PyTorch, not only an import.

Package-helper caveat observed during repair: direct wheel URL tokens were rejected; adding a package by name did not honor the requirements file's extra index. Removing PyTorch through the helper also reinstalled an unpinned newer CPU build through sentence-transformers. Verify the actual version and dependency files after helper operations. A targeted workspace install was needed to restore the intended CPU version; bare pip on the Nix interpreter targets an externally managed installation.
