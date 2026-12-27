"""Helpers for the owner-only /redeploy Telegram command.

On GitHub Actions a clean exit makes the supervisor finish its backup and the
workflow queue a fresh run on the latest ``main``. On other hosts a deploy hook
(Render, Railway, etc.) can build and replace the copy from the latest GitHub
commit. No secrets are written to replies or logs.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BRANCH = "main"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def repo() -> str:
    raw = _env("GITHUB_REPO")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw):
        return raw
    return ""


def branch() -> str:
    raw = _env("GITHUB_BRANCH") or DEFAULT_BRANCH
    if re.fullmatch(r"[A-Za-z0-9_./-]+", raw) and ".." not in raw:
        return raw
    return DEFAULT_BRANCH


def hook_url() -> str:
    """Optional host deploy hook that rebuilds from the latest GitHub commit."""
    return _env("REDEPLOY_HOOK_URL") or _env("RENDER_DEPLOY_HOOK_URL")


def mode() -> str:
    """Return ``actions``, ``hook`` or ``unsupported`` for this host."""
    if _env("GITHUB_ACTIONS").lower() in {"1", "true", "yes"}:
        return "actions"
    if hook_url():
        return "hook"
    return "unsupported"


def _mask_url(match: re.Match[str]) -> str:
    try:
        parts = urllib.parse.urlsplit(match.group(0))
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}/..."
    except Exception:  # noqa: BLE001
        pass
    return "<url>"


def short_error(exc: Any, *, hide: tuple[str, ...] = (), limit: int = 180) -> str:
    """One-line error text with URLs and hook secrets removed."""
    if isinstance(exc, BaseException):
        text = str(exc) or type(exc).__name__
    else:
        text = str(exc or "")
    text = " ".join(text.split())
    # Mask whole URLs first so query tokens cannot survive a later replacement.
    text = re.sub(r"https?://[^\s'\"<>]+", _mask_url, text)
    secrets = [x for x in (*hide, hook_url()) if x]
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "<deploy hook>")
    return (text[:limit] or "unknown error")


def github_latest(repo_name: str | None = None, branch_name: str | None = None,
                  timeout: float = 8.0) -> dict[str, Any]:
    """Read the latest commit on the configured GitHub branch (never raises)."""
    full = repo_name or repo()
    if not full:
        return {"ok": False, "error": "GITHUB_REPO is not set"}
    ref = branch_name or branch()
    url = (f"https://api.github.com/repos/{full}/commits/"
           + urllib.parse.quote(ref, safe=""))
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "tlbot-redeploy"}
    token = _env("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            raw = resp.read()
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        data = json.loads(raw.decode("utf-8"))
        sha = str(data.get("sha") or "")
        if not sha:
            return {"ok": False, "repo": full, "branch": ref, "error": "GitHub returned no commit"}
        commit = data.get("commit") if isinstance(data.get("commit"), dict) else {}
        message = str(commit.get("message") or "").splitlines()[0][:100]
        committer = commit.get("committer") if isinstance(commit.get("committer"), dict) else {}
        date = str(committer.get("date") or "")
        return {"ok": True, "repo": full, "branch": ref, "sha": sha, "short": sha[:7],
                "message": message, "date": date}
    except Exception as exc:  # noqa: BLE001 - info only; redeploy still works
        return {"ok": False, "repo": full, "branch": ref, "error": short_error(exc)}


def trigger_hook(url: str | None = None, timeout: float = 15.0) -> tuple[bool, str]:
    """Ask the host to rebuild and start the latest GitHub version."""
    target = (url if url is not None else hook_url()).strip()
    if not target:
        return False, "REDEPLOY_HOOK_URL is not set"
    if not re.match(r"^https?://", target, re.I):
        return False, "deploy hook URL must start with http:// or https://"
    req = urllib.request.Request(
        target, data=b"", method="POST",
        headers={"User-Agent": "tlbot-redeploy", "Accept": "*/*"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            status = int(getattr(resp, "status", 200) or 200)
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()
        if 200 <= status < 300:
            return True, ""
        return False, f"deploy hook returned HTTP {status}"
    except Exception as exc:  # noqa: BLE001 - hide hook URL/token from the reply
        return False, short_error(exc, hide=(target,))
