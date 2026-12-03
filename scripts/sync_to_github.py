#!/usr/bin/env python3
"""
sync_to_github.py — push Replit main branch to GitHub (tbo44/AutismLLM).

Run from any directory:
    python scripts/sync_to_github.py

Uses the Replit GitHub integration (no personal token needed).
The script:
  1. Fetches an OAuth token from the Replit connector proxy.
  2. Clones the local workspace into /tmp/maya-sync-<pid>.
  3. Fetches and merges GitHub main in the temporary clone, then pushes safely.
  4. Removes the temporary clone.
"""

import json
import argparse
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

GITHUB_REPO = "tbo44/AutismLLM"
WORKSPACE = str(Path(__file__).resolve().parents[1])
GITHUB_URL = f"https://github.com/{GITHUB_REPO}.git"

# Direct script execution puts scripts/, not the project root, on sys.path.
if WORKSPACE not in sys.path:
    sys.path.insert(0, WORKSPACE)
from app.github_backup_status import STATUS_PATH, write_result
from app.github_backup_alerts import check_backup_alerts
from app.shared_backup_receipt import publish_record


class BackupFailure(RuntimeError):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


def _publish_receipt():
    try:
        publish_record(STATUS_PATH, repository=GITHUB_REPO)
    except ValueError:
        print("Shared backup receipt unavailable; hosted status may be stale. "
              "Check receipt configuration/storage privately.", flush=True)


def _record_failure(category):
    try:
        write_result(STATUS_PATH, failure=category)
    except (OSError, ValueError):
        print("Backup status could not be saved; check status storage.", flush=True)
    else:
        _publish_receipt()
    check_backup_alerts(STATUS_PATH)


def _get_github_token() -> str:
    """Retrieve the GitHub OAuth access token from the Replit connector proxy."""
    hostname = os.environ.get("REPLIT_CONNECTORS_HOSTNAME")
    repl_identity = os.environ.get("REPL_IDENTITY")

    if not hostname or not repl_identity:
        raise BackupFailure("authorization",
            "ERROR: REPLIT_CONNECTORS_HOSTNAME or REPL_IDENTITY env vars are not set.\n"
            "This script must run inside the Replit workspace."
        )

    url = f"https://{hostname}/api/v2/connection?include_secrets=true"
    req = urllib.request.Request(
        url,
        headers={"X_REPLIT_TOKEN": f"repl {repl_identity}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise BackupFailure(
                "authorization",
                "Replit connector authorization was rejected. Ask the workspace owner to "
                "check or reconnect GitHub in Replit Integrations, then retry."
            ) from None
        raise BackupFailure(
            "authorization",
            f"Replit connector proxy returned HTTP {exc.code}. Check service availability "
            "and retry; no GitHub push was attempted."
        ) from None
    except (OSError, ValueError):
        raise BackupFailure(
            "authorization",
            "Could not read GitHub authorization from the Replit connector proxy. "
            "Check network/service availability and retry; if it persists, check "
            "the GitHub connection in Replit Integrations."
        ) from None

    connections = (
        data if isinstance(data, list)
        else data.get("items", data.get("connections", [])) if isinstance(data, dict)
        else []
    )
    if not isinstance(connections, list):
        connections = []
    for conn in connections:
        if not isinstance(conn, dict):
            continue
        connector = conn.get("connector_name", "") or conn.get("connector", "")
        if isinstance(connector, str) and connector.lower() == "github":
            # Token is nested under settings (from include_secrets=true)
            settings = conn.get("settings") or {}
            if not isinstance(settings, dict):
                settings = {}
            token = settings.get("access_token")
            if not token:
                # Fallback: check legacy secrets dict
                secrets = conn.get("secrets") or {}
                if not isinstance(secrets, dict):
                    secrets = {}
                token = secrets.get("access_token") or secrets.get("token")
            if isinstance(token, str) and token.strip():
                return token

    raise BackupFailure("authorization",
        "GitHub connection or access token is unavailable from the Replit connector proxy. "
        "Ask the workspace owner to check or reconnect GitHub in Replit Integrations, then retry."
    )


class GitCommandError(RuntimeError):
    """Keep command diagnostics available for narrowly scoped push retries."""

    def __init__(self, cmd: list[str], output: str):
        super().__init__(f"Command failed: {' '.join(cmd)}")
        self.output = output


def _run(cmd: list[str], cwd: str | None = None, env: dict | None = None) -> str:
    result = subprocess.run(
        cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=180,
    )
    if result.returncode != 0:
        output = result.stdout + result.stderr
        token = (env or {}).get("MAYA_GITHUB_TOKEN")
        if token:
            output = output.replace(token, "[REDACTED]")
        print(output, flush=True)
        raise GitCommandError(cmd, output)
    return result.stdout.strip()


def sync_once() -> str:
    try:
        return _sync_once()
    except (RuntimeError, OSError, subprocess.TimeoutExpired, SystemExit) as exc:
        category = exc.category if isinstance(exc, BackupFailure) else (
            "authorization" if isinstance(exc, SystemExit) else "sync"
        )
        _record_failure(category)
        if isinstance(exc, BackupFailure):
            print(f"ERROR: {exc}", flush=True)
        raise


def _sync_once() -> str:
    """Back up committed main plus remote history; return the workspace commit.

    The returned commit is the watcher's checkpoint, not necessarily GitHub's tip:
    temporary merge commits must not trigger another sync every minute.
    """
    print("Fetching fresh GitHub authorization.", flush=True)
    token = _get_github_token()

    temp_dir = tempfile.mkdtemp(prefix="maya-sync-")
    clone_dir = str(Path(temp_dir) / "repo")
    try:
        # Keep credentials out of command arguments, git config, and logs.
        askpass = Path(temp_dir) / "github-askpass"
        askpass.write_text(
            '#!/bin/sh\ncase "$1" in\n'
            '  *Username*) printf "%s\\n" "x-access-token" ;;\n'
            '  *) printf "%s\\n" "$MAYA_GITHUB_TOKEN" ;;\nesac\n'
        )
        askpass.chmod(0o700)

        env = {
            **os.environ, "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": str(askpass), "MAYA_GITHUB_TOKEN": token,
        }
        git = ["git", "-c", "credential.helper="]
        refreshed = False

        def remote_run(args, cwd=None):
            """Retry explicit credential rejection once, without replaying a whole sync."""
            nonlocal refreshed
            while True:
                try:
                    return _run(git + args, cwd=cwd, env=env)
                except GitCommandError as exc:
                    diagnostic = exc.output.lower()
                    invalid_token = any(marker in diagnostic for marker in (
                        "authentication failed", "bad credentials", "invalid username or",
                        "token has expired", "expired token", "error: 401",
                    ))
                    if invalid_token and not refreshed:
                        refreshed = True
                        print("GitHub rejected authorization; fetching a fresh token and "
                              "retrying once.", flush=True)
                        env["MAYA_GITHUB_TOKEN"] = _get_github_token()
                        continue
                    if invalid_token or any(marker in diagnostic for marker in (
                        "permission denied", "denied to", "error: 403", "repository not found",
                        "write access to repository not granted",
                    )):
                        raise BackupFailure(
                            "authorization",
                            "GitHub rejected repository access. Ask the workspace owner to "
                            "check or reconnect GitHub in Replit Integrations and confirm "
                            f"the connected account can write to {GITHUB_REPO}, then retry. "
                            "Do not force-push."
                        ) from None
                    raise

        print("Checking GitHub access before cloning or pushing.", flush=True)
        remote = remote_run(["ls-remote", "--heads", GITHUB_URL, "refs/heads/main"])
        print(f"Cloning workspace → {clone_dir} …", flush=True)
        _run(["git", "clone", "--branch", "main", WORKSPACE, clone_dir])
        _run(["git", "remote", "set-url", "origin", GITHUB_URL], cwd=clone_dir)
        local_head = _run(["git", "rev-parse", "refs/heads/main"], cwd=clone_dir)
        # A remote writer may advance main between fetch and push. Retry only
        # explicit non-fast-forward rejections, with a bounded fresh fetch/merge.
        for attempt in range(3):
            if attempt:
                remote = remote_run(["ls-remote", "--heads", "origin", "refs/heads/main"],
                                    cwd=clone_dir)
            if remote:
                remote_run(["fetch", "--no-tags", "origin", "refs/heads/main"], cwd=clone_dir)
                try:
                    _run(git + [
                        "-c", "user.name=Maya GitHub Backup",
                        "-c", "user.email=maya-backup@users.noreply.github.com",
                        "merge", "--no-edit", "FETCH_HEAD",
                    ], cwd=clone_dir, env=env)
                except GitCommandError as exc:
                    conflicts = _run(["git", "diff", "--name-only", "--diff-filter=U"],
                                     cwd=clone_dir)
                    detail = f" Conflicting files: {conflicts}." if conflicts else ""
                    raise BackupFailure(
                        "conflict",
                        "Cannot safely merge GitHub main with workspace main."
                        + detail + " Resolve the histories in a working checkout and commit "
                        "the resolution before retrying. Nothing was pushed; workspace "
                        "and GitHub commits are unchanged."
                    ) from exc
            print(f"Pushing combined main history → github.com/{GITHUB_REPO} …", flush=True)
            try:
                remote_run(["push", "origin", "refs/heads/main:refs/heads/main"], cwd=clone_dir)
                break
            except GitCommandError as exc:
                if not ("[rejected]" in exc.output and
                        ("non-fast-forward" in exc.output or "fetch first" in exc.output)):
                    raise BackupFailure(
                        "sync",
                        "GitHub push failed or was rejected. Check repository rules, branch "
                        "protection, connected-account write permission, and network access "
                        "before retrying. Do not force-push; backup is not verified."
                    ) from None
                if attempt == 2:
                    raise BackupFailure(
                        "remote_changed",
                        "GitHub main kept advancing during sync; stopped after 3 attempts. "
                        "No commits were overwritten. Retry when remote updates settle."
                    ) from exc
                print("GitHub main advanced during sync; fetching and merging again.",
                      flush=True)
        combined_head = _run(["git", "rev-parse", "refs/heads/main"], cwd=clone_dir)
        try:
            remote = remote_run(["ls-remote", "origin", "refs/heads/main"], cwd=clone_dir)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            raise BackupFailure("verification", "GitHub verification could not complete.") from exc
        if not remote or remote.split()[0] != combined_head:
            raise BackupFailure("verification", "GitHub verification failed: main changed during the sync.")

        write_result(STATUS_PATH, workspace_commit=local_head, remote_tip=combined_head)
        _publish_receipt()
        check_backup_alerts(STATUS_PATH)
        print(f"Verified GitHub main at {combined_head} "
              f"(workspace main {local_head}).", flush=True)
        return local_head
    finally:
        # Remove the clone and credential helper unconditionally.
        shutil.rmtree(temp_dir, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="Check for new commits every 60 seconds")
    args = parser.parse_args()
    # Manual runs and the watcher must not race each other.
    with open(Path(tempfile.gettempdir()) / "maya-github-sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("GitHub sync is already running.")
        last_synced = None
        last_verified = 0.0
        while True:
            attempted = False
            try:
                head = _run(["git", "rev-parse", "refs/heads/main"], cwd=WORKSPACE)
                if head != last_synced or time.monotonic() - last_verified >= 300:
                    attempted = True
                    last_synced = sync_once()
                    last_verified = time.monotonic()
            except (RuntimeError, OSError, subprocess.TimeoutExpired, SystemExit) as exc:
                if not attempted:
                    _record_failure("sync")
                if not args.watch:
                    raise
                print(f"GitHub sync failed; retrying in 60 seconds: {exc}", flush=True)
            if not args.watch:
                break
            time.sleep(60)


if __name__ == "__main__":
    main()
