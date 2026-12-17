#!/usr/bin/env python3
"""Shared stdlib-only core library for the `conductor` v2 skill.

Centralizes:
- Strict `<git-common-dir>/conductor/config.json` loading & atomic saving
- Exact project-scoped tmux session membership (eliminating hyphenated-slug collisions)
- Approved network/CA environment key allowlist & embedded-credential rejection
- Safe single-line text sanitization
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

APPROVED_PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
)
APPROVED_PROXY_ENV_SET: frozenset[str] = frozenset(APPROVED_PROXY_ENV_KEYS)
PROXY_URL_KEYS: frozenset[str] = frozenset(
    ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
)
VALID_VENDORS: frozenset[str] = frozenset(("agy", "claude", "codex"))


def sanitize_slug(raw: str) -> str:
    s = (raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    s = s[:20].strip("-")
    return s or "proj"


def sanitize_single_line(text: str, max_len: int | None = None) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", str(text or "")).strip()
    if max_len is not None and max_len > 0 and len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def default_config(default_slug: str = "") -> dict[str, Any]:
    slug = sanitize_slug(default_slug) if default_slug else ""
    return {
        "protocol_version": 2,
        "project_slug": slug,
        "coordinator_session": f"conductor-{slug}" if slug else "",
        "coordinator_vendor": "",
        "heavy_lock_cmd": "",
        "specialists": [],
        "configured": False,
        "config_path": "",
    }


def needs_coordinator_env_check(
    session: str,
    slug: str,
    coord_session: str,
    specialists: list[str] | set[str],
) -> bool:
    if not session or not slug:
        return False
    expected_coord = coord_session or f"conductor-{slug}"
    if session in (expected_coord, f"conductor-{slug}"):
        return False
    if session in set(specialists or ()):
        return True
    if session in {f"{v}-{slug}" for v in VALID_VENDORS}:
        return True
    return bool(re.match(rf"^(?:agy|claude|codex)-{re.escape(slug)}-[a-z0-9][a-z0-9-]*$", session))


def has_embedded_url_credentials(value: str) -> bool:
    """Return True if a proxy URL value contains embedded userinfo (user@ or user:pass@)."""
    v = (value or "").strip()
    if not v:
        return False
    # Handle both scheme://user:pass@host and bare user:pass@host forms.
    candidate = v if "://" in v else f"http://{v}"
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return "@" in v
    return parsed.username is not None or parsed.password is not None or "@" in parsed.netloc


def resolve_git_common_dir(repo_dir: Path) -> Path | None:
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--git-common-dir"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (repo_dir / p).resolve()
    return p


def resolve_main_root(repo_dir: Path) -> Path:
    common_dir = resolve_git_common_dir(repo_dir)
    if common_dir is not None and common_dir.name == ".git" and common_dir.parent.is_dir():
        return common_dir.parent.resolve()
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0 and res.stdout.strip():
        return Path(res.stdout.strip()).resolve()
    return repo_dir.resolve()


def _expect_str_field(
    raw_data: dict[str, Any],
    key: str,
    default: str,
    cfg_path: Path,
    strict: bool,
) -> str:
    if key not in raw_data:
        return default
    val = raw_data[key]
    if not isinstance(val, str):
        if strict:
            raise ValueError(
                f"conductor config {cfg_path}: {key!r} must be a JSON string (got {type(val).__name__})"
            )
        return default
    return val


def load_config(cfg_path: Path, default_slug: str = "", *, strict: bool = True) -> dict[str, Any]:
    """Load conductor config.json. When strict=True, fail closed on unreadable or malformed JSON/types."""
    raw_data: dict[str, Any] = {}
    exists = cfg_path.exists()
    if exists:
        try:
            text = cfg_path.read_text(encoding="utf-8")
            loaded = json.loads(text)
        except (OSError, ValueError) as exc:
            if strict:
                raise ValueError(f"malformed or unreadable conductor config {cfg_path}: {exc}") from exc
            loaded = {}
        if not isinstance(loaded, dict):
            if strict:
                raise ValueError(f"conductor config {cfg_path} must be a JSON object")
            loaded = {}
        raw_data = loaded

    slug = (_expect_str_field(raw_data, "project_slug", "", cfg_path, strict) or default_slug or "").strip()
    raw_coord = _expect_str_field(raw_data, "coordinator_session", "", cfg_path, strict).strip()
    coord_session = raw_coord or (f"conductor-{slug}" if slug else "")
    coord_vendor = _expect_str_field(raw_data, "coordinator_vendor", "", cfg_path, strict).strip()
    if strict and coord_vendor and coord_vendor not in VALID_VENDORS:
        raise ValueError(f"conductor config {cfg_path}: invalid coordinator_vendor {coord_vendor!r}")
    heavy_lock_cmd = sanitize_single_line(
        _expect_str_field(raw_data, "heavy_lock_cmd", "", cfg_path, strict)
    )
    if "specialists" not in raw_data:
        specialists: list[str] = []
    elif isinstance(raw_data["specialists"], list):
        raw_specs = raw_data["specialists"]
        specialists = []
        for idx, x in enumerate(raw_specs):
            if not isinstance(x, str):
                if strict:
                    raise ValueError(
                        f"conductor config {cfg_path}: 'specialists[{idx}]' must be a JSON string"
                    )
                continue
            sx = sanitize_single_line(x)
            if sx:
                specialists.append(sx)
    else:
        if strict:
            raise ValueError(
                f"conductor config {cfg_path}: 'specialists' must be a JSON array (got {type(raw_data['specialists']).__name__})"
            )
        specialists = []
    raw_proto = raw_data.get("protocol_version", 2)
    if isinstance(raw_proto, bool) or not isinstance(raw_proto, int):
        if strict:
            raise ValueError(f"conductor config {cfg_path}: invalid protocol_version {raw_proto!r}")
        proto = 2
    else:
        proto = raw_proto

    return {
        "protocol_version": proto,
        "project_slug": slug,
        "coordinator_session": coord_session,
        "coordinator_vendor": coord_vendor,
        "heavy_lock_cmd": heavy_lock_cmd,
        "specialists": specialists,
        "configured": exists,
        "config_path": str(cfg_path),
    }


def save_config(cfg_path: Path, data: dict[str, Any]) -> None:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "protocol_version": int(data.get("protocol_version") or 2),
        "project_slug": str(data.get("project_slug") or ""),
        "coordinator_session": str(data.get("coordinator_session") or ""),
        "coordinator_vendor": str(data.get("coordinator_vendor") or ""),
        "heavy_lock_cmd": sanitize_single_line(str(data.get("heavy_lock_cmd") or "")),
        "specialists": [sanitize_single_line(str(x)) for x in (data.get("specialists") or []) if sanitize_single_line(str(x))],
    }
    tmp = cfg_path.with_name(f".{cfg_path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_path)


def get_tmux_session_env(session: str, key: str, tmux_bin: str = "tmux") -> str:
    """Read a tmux session environment variable safely using exact `=<session>` targeting."""
    res = subprocess.run(
        [tmux_bin, "show-environment", "-t", f"={session}", key],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return ""
    line = res.stdout.strip()
    prefix = f"{key}="
    if line.startswith(prefix):
        return line[len(prefix):]
    return ""


def classify_project_session(
    session: str,
    slug: str,
    coord_session: str,
    specialists: list[str] | set[str],
    *,
    env_coordinator: str | None = None,
) -> str | None:
    """Return exact project role ('COORD' | 'SPEC' | 'WORKER') or None if session belongs elsewhere.

    Eliminates hyphenated-slug collisions (e.g. project `demo` NEVER matches `codex-demo-api`
    from project `demo-api` unless explicitly listed in `specialists` or carrying
    `CONDUCTOR_COORDINATOR == coord_session` in its tmux environment).
    """
    if not session:
        return None
    expected_coord = coord_session or (f"conductor-{slug}" if slug else "")
    if expected_coord and session == expected_coord:
        return "COORD"
    if slug and session == f"conductor-{slug}":
        return "COORD"
    # Reject conflicting coordinator binding BEFORE matching standard worker or specialist names
    # (prevents project `demo-api` from claiming `demo`'s suffixed worker `codex-demo-api`).
    if env_coordinator and expected_coord and env_coordinator != expected_coord:
        return None
    spec_set = set(specialists or ())
    if session in spec_set:
        return "SPEC"
    if not slug:
        return None
    standard_workers = {f"{v}-{slug}" for v in VALID_VENDORS}
    if session in standard_workers:
        return "WORKER"
    # Suffixed worker (<vendor>-<slug>-<suffix>) requires verified coordinator binding!
    if re.match(rf"^(?:agy|claude|codex)-{re.escape(slug)}-[a-z0-9][a-z0-9-]*$", session):
        if expected_coord and env_coordinator == expected_coord:
            return "WORKER"
    return None
