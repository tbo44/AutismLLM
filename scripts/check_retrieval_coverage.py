"""Provision the pinned model, then run the retrieval merge check offline."""

import argparse
import ctypes
import errno
import os
from pathlib import Path
import subprocess
import sys
import sysconfig


TEST_FILE = "tests/test_retrieval_coverage.py"
CACHE_ERROR = 20
ISOLATION_ERROR = 21


def _provision_model():
    from scripts import cache_retrieval_model as cache

    try:
        path = cache.cached_retrieval_model_path()
    except cache.RetrievalModelCacheError:
        print(f"Staging retrieval model {cache.MODEL_ID}@{cache.MODEL_REVISION}", flush=True)
        if cache.main() != 0:
            raise RuntimeError("Could not stage the pinned snapshot.")
        path = cache.cached_retrieval_model_path()
    print(f"Retrieval model cache ready: {path}", flush=True)


def _disable_network():
    """Block socket creation at the kernel level, including for native code."""
    if sys.platform != "linux":
        raise RuntimeError("This check requires Linux with libseccomp.")
    try:
        lib = ctypes.CDLL("libseccomp.so.2")
    except OSError:
        # Replit's Nix Python does not search the host's multiarch directory.
        multiarch = sysconfig.get_config_var("MULTIARCH") or ""
        host_lib = Path("/usr/lib") / multiarch / "libseccomp.so.2"
        lib = ctypes.CDLL(str(host_lib))

    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None

    allow = 0x7FFF0000  # SCMP_ACT_ALLOW
    deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO(EPERM)
    ctx = lib.seccomp_init(allow)
    if not ctx:
        raise RuntimeError("Could not allocate the seccomp filter.")
    try:
        # io_uring can create sockets without the socket syscall. socketpair
        # remains available for local self-pipes (e.g. asyncio).
        for name in (b"socket", b"io_uring_setup"):
            nr = lib.seccomp_syscall_resolve_name(name)
            if nr < 0 or lib.seccomp_rule_add(ctx, deny, nr, 0) != 0:
                raise RuntimeError(f"Could not block {name.decode()}.")
        result = lib.seccomp_load(ctx)
        if result != 0:
            raise OSError(-result, os.strerror(-result))
    finally:
        lib.seccomp_release(ctx)


def _run_offline_tests():
    try:
        _disable_network()
    except (OSError, RuntimeError) as exc:
        print(
            f"RETRIEVAL NETWORK ISOLATION FAILED: {exc}\nNo retrieval tests ran.",
            file=sys.stderr,
        )
        return ISOLATION_ERROR

    import pytest

    print("Running retrieval coverage with socket creation blocked.", flush=True)
    result = pytest.main([TEST_FILE, "-v"])
    if result:
        print(f"RETRIEVAL COVERAGE FAILED (pytest exit {result}).", file=sys.stderr)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-worker", action="store_true", help=argparse.SUPPRESS)
    if parser.parse_args().offline_worker:
        return _run_offline_tests()

    try:
        _provision_model()
    except Exception as exc:
        print(
            f"RETRIEVAL CACHE PROVISIONING FAILED: {exc}\nNo retrieval tests ran.",
            file=sys.stderr,
        )
        return CACHE_ERROR

    # A new process has no sockets from the staging phase. Set the Hub's
    # offline mode before importing any model libraries in the worker.
    return subprocess.run(
        [sys.executable, "-m", "scripts.check_retrieval_coverage", "--offline-worker"],
        env={**os.environ, "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"},
        check=False,
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
