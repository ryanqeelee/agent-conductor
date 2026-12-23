#!/usr/bin/env python3
"""Shared stdlib-only core library for the `conductor` v2 skill.

Centralizes:
- Strict `<git-common-dir>/conductor/config.json` loading & atomic saving
- Exact project-scoped tmux session membership (eliminating hyphenated-slug collisions)
- Approved network/CA environment key allowlist & embedded-credential rejection
- Safe single-line text sanitization
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator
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
VALID_EFFORTS: frozenset[str] = frozenset(("low", "medium", "high", "xhigh", "max"))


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
        "coordinator_epoch": 0,
        "heavy_lock_cmd": "",
        "default_worker_effort": "",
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
    default_worker_effort = _expect_str_field(
        raw_data, "default_worker_effort", "", cfg_path, strict
    ).strip().lower()
    if strict and default_worker_effort and default_worker_effort not in VALID_EFFORTS:
        raise ValueError(
            f"conductor config {cfg_path}: invalid default_worker_effort {default_worker_effort!r}"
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

    raw_epoch = raw_data.get("coordinator_epoch", 0)
    if isinstance(raw_epoch, bool) or not isinstance(raw_epoch, int) or raw_epoch < 0:
        if strict:
            raise ValueError(f"conductor config {cfg_path}: invalid coordinator_epoch {raw_epoch!r}")
        coord_epoch = 0
    else:
        coord_epoch = raw_epoch

    return {
        "protocol_version": proto,
        "project_slug": slug,
        "coordinator_session": coord_session,
        "coordinator_vendor": coord_vendor,
        "coordinator_epoch": coord_epoch,
        "heavy_lock_cmd": heavy_lock_cmd,
        "default_worker_effort": default_worker_effort,
        "specialists": specialists,
        "configured": exists,
        "config_path": str(cfg_path),
    }


def save_config(cfg_path: Path, data: dict[str, Any]) -> None:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    raw_epoch = data.get("coordinator_epoch", 0)
    if isinstance(raw_epoch, bool) or not isinstance(raw_epoch, int) or raw_epoch < 0:
        raise ValueError(f"invalid coordinator_epoch {raw_epoch!r}")
    eff = str(data.get("default_worker_effort") or "").strip().lower()
    if eff and eff not in VALID_EFFORTS:
        raise ValueError(f"invalid default_worker_effort {eff!r}")
    payload = {
        "protocol_version": int(data.get("protocol_version") or 2),
        "project_slug": str(data.get("project_slug") or ""),
        "coordinator_session": str(data.get("coordinator_session") or ""),
        "coordinator_vendor": str(data.get("coordinator_vendor") or ""),
        "coordinator_epoch": raw_epoch,
        "heavy_lock_cmd": sanitize_single_line(str(data.get("heavy_lock_cmd") or "")),
        "specialists": [sanitize_single_line(str(x)) for x in (data.get("specialists") or []) if sanitize_single_line(str(x))],
    }
    if eff:
        payload["default_worker_effort"] = eff
    tmp = cfg_path.with_name(f".{cfg_path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_path)


def repo_epoch_scope(cfg_path: Path) -> str:
    """Return an immutable repository-identity token derived from `<git-common-dir>` realpath.

    Binding CONDUCTOR_EPOCH_SCOPE to this hash prevents a stale coordinator from bypassing
    fencing by renaming `coordinator_session` or `project_slug`.
    """
    common_dir = cfg_path.parent.parent.resolve()
    return hashlib.sha256(str(common_dir).encode("utf-8")).hexdigest()[:16]


@contextmanager
def with_config_lock(cfg_path: Path) -> Iterator[None]:
    """Acquire exclusive advisory lock on `<git-common-dir>/conductor/config.lock`."""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cfg_path.parent / "config.lock"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def probe_active_operations(common_dir: Path) -> list[str]:
    """Non-blockingly probe active review and merge locks under `<git-common-dir>/conductor/`.

    Uses LOCK_EX | LOCK_NB exclusively so callers holding `config.lock` can NEVER deadlock
    against review_runner.py or squash-to-main.sh.
    """
    issues: list[str] = []
    ar_dir = common_dir / "conductor" / "active-reviews"
    if ar_dir.is_dir():
        for ar_lock in sorted(ar_dir.glob("*.lock")):
            if not ar_lock.is_file():
                continue
            try:
                with open(ar_lock, "r+", encoding="utf-8") as alf:
                    try:
                        fcntl.flock(alf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(alf.fileno(), fcntl.LOCK_UN)
                    except BlockingIOError:
                        alf.seek(0)
                        info = sanitize_single_line(alf.read(), 120)
                        issues.append(f"ACTIVE_REVIEW_RUNNING: {ar_lock.name} ({info or 'locked'})")
            except OSError as exc:
                issues.append(f"ACTIVE_REVIEW_LOCK_UNREADABLE: {ar_lock.name}: {sanitize_single_line(str(exc), 80)}")
    merge_lock = common_dir / "conductor" / "merge.lock"
    if merge_lock.is_file():
        try:
            with open(merge_lock, "r+", encoding="utf-8") as mlf:
                try:
                    fcntl.flock(mlf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(mlf.fileno(), fcntl.LOCK_UN)
                except BlockingIOError:
                    issues.append(f"MERGE_IN_PROGRESS: active squash-to-main lock held ({merge_lock})")
        except OSError as exc:
            issues.append(f"MERGE_LOCK_UNREADABLE: {merge_lock}: {sanitize_single_line(str(exc), 80)}")
    return issues


def locked_config_update(
    cfg_path: Path,
    updater: Callable[[dict[str, Any], bool], Any],
    default_slug: str = "",
    require_epoch: bool = False,
) -> Any:
    """Serialize read-modify-write mutations to config.json under `<git-common-dir>/conductor/config.lock`.

    When `require_epoch=True`, validates `check_epoch_fence(cfg_path)` *inside* the lock
    before invoking `updater`, raising `PermissionError` on mismatch so concurrent rotation
    cannot race past configuration writers.

    `updater(data, existed)` may mutate `data` in place and return:
    - `(True, result)` -> atomically save `data` and return `result`
    - `(False, result)` -> leave `config.json` untouched and return `result`
    - `("delete", result)` -> unlink `config.json` (used when rolling back a newly created config)
    """
    with with_config_lock(cfg_path):
        if require_epoch:
            ok_ep, err_ep = check_epoch_fence(cfg_path)
            if not ok_ep:
                raise PermissionError(err_ep)
        existed = cfg_path.exists()
        data = load_config(cfg_path, default_slug=default_slug, strict=True)
        action, result = updater(data, existed)
        if action == "delete":
            try:
                cfg_path.unlink()
            except FileNotFoundError:
                pass
        elif action:
            save_config(cfg_path, data)
        return result


def check_epoch_fence(
    cfg_path: Path,
    env_epoch: str | None = None,
    env_scope: str | None = None,
    env_depth: str | None = None,
) -> tuple[bool, str]:
    """Fail closed when a top-level coordinator's CONDUCTOR_EPOCH disagrees with config.json.

    - Leaf workers/reviewers (`ORCHESTRATOR_DEPTH` non-empty and != '0') are exempt from epoch
      fencing (they are governed by the depth circuit breaker and retain read-only helpers).
    - Repos without a persisted config.json have no configured epoch and are not fenced
      (prevents a rotated coordinator in Repo A from false-blocking standalone runs in Repo B).
    - When CONDUCTOR_EPOCH_SCOPE is set and differs from this repo's immutable `repo_epoch_scope`,
      the fence applies only to the scoped repository.
    - Once a repo has rotated (`coordinator_epoch > 0`), an empty `CONDUCTOR_EPOCH` in a top-level
      coordinator shell is treated as generation 0 and fenced with an explicit adopt command.
    """
    depth = (os.environ.get("ORCHESTRATOR_DEPTH", "") if env_depth is None else env_depth).strip()
    if depth not in ("", "0"):
        return True, ""
    raw = (os.environ.get("CONDUCTOR_EPOCH", "") if env_epoch is None else env_epoch).strip()
    if raw and not raw.isdigit():
        return False, f"BLOCKED: invalid CONDUCTOR_EPOCH={raw!r}"
    if not cfg_path.exists():
        return True, ""
    try:
        cfg = load_config(cfg_path, strict=True)
    except ValueError as exc:
        return False, f"BLOCKED: cannot verify CONDUCTOR_EPOCH={raw!r}: {exc}"
    expected_scope = repo_epoch_scope(cfg_path)
    scope = (os.environ.get("CONDUCTOR_EPOCH_SCOPE", "") if env_scope is None else env_scope).strip()
    if scope and scope != expected_scope:
        return True, ""
    active = int(cfg.get("coordinator_epoch") or 0)
    if not raw:
        if active == 0:
            return True, ""
        return (
            False,
            f"BLOCKED: stale CONDUCTOR_EPOCH='' (active coordinator_epoch={active}; "
            f"adopt in a fresh coordinator shell with: export CONDUCTOR_EPOCH={active} "
            f"CONDUCTOR_EPOCH_SCOPE={expected_scope})",
        )
    if int(raw) != active:
        return False, f"BLOCKED: stale CONDUCTOR_EPOCH={raw!r} (active coordinator_epoch={active})"
    return True, ""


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


def _cli(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "check-epoch":
        ok, err = check_epoch_fence(Path(argv[1]))
        if not ok:
            sys.stderr.write(err + "\n")
            return 77
        return 0
    if len(argv) >= 2 and argv[0] == "check-epoch-locked":
        cfg_p = Path(argv[1])
        with with_config_lock(cfg_p):
            ok, err = check_epoch_fence(cfg_p)
        if not ok:
            sys.stderr.write(err + "\n")
            return 77
        return 0
    if len(argv) >= 2 and argv[0] == "repo-scope":
        print(repo_epoch_scope(Path(argv[1])))
        return 0
    sys.stderr.write("Usage: conductor_lib.py <check-epoch|check-epoch-locked|repo-scope> <config.json>\n")
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
