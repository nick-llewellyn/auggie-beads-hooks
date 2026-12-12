#!/usr/bin/env python3
"""Cross-agent Beads lifecycle hooks for Auggie CLI and Antigravity.

Subcommands:
  prime  (SessionStart)      Optional short-timeout pull + `bd prime` context injection
  guard  (PreToolUse)        Block interactive `bd edit` and unconsented schema migrations
  sync   (Stop / SessionEnd) State-based Dolt commit + optional push under fcntl.flock
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from shell_tokens import (
    MAX_SUBST_DEPTH,
    ShellItem,
    ShellOp,
    ShellSegment,
    Token,
    split_shell_segments,
    tokenize_shell_units,
)

HOOK_LOCK_NAME = ".beads-hook.lock"

# Whole-hook budgets stay safely inside the installed host timeouts
# (15s for SessionStart, 60s for Stop/SessionEnd) so output is always flushed.
DEFAULT_PRIME_TOTAL_TIMEOUT_S = 13.5
DEFAULT_SYNC_TOTAL_TIMEOUT_S = 55.0
DEFAULT_PRIME_RESERVE_S = 6.0

DEFAULT_LOCK_TIMEOUT_S = 25.0
DEFAULT_PULL_TIMEOUT_S = 5.0
DEFAULT_PRIME_TIMEOUT_S = 12.0
DEFAULT_COMMIT_TIMEOUT_S = 25.0
DEFAULT_PUSH_TIMEOUT_S = 30.0
DEFAULT_PROBE_TIMEOUT_S = 4.0

SHELL_TOOL_NAMES = {"bash", "launch-process", "run_command"}

# Global flags accepted by `bd` before a subcommand, split by whether they take
# a separate value argument.
BD_VALUE_FLAGS = {
    "-C",
    "--directory",
    "--db",
    "--database",
    "--actor",
    "--dolt-auto-commit",
    "--mem-profile",
}
BD_BOOL_FLAGS = {
    "-q",
    "--quiet",
    "-v",
    "--verbose",
    "--json",
    "--no-color",
    "--readonly",
    "--sandbox",
    "--global",
    "--ignore-schema-skew",
    "--cpu-profile",
}

WRAPPER_VALUE_FLAGS: dict[str, set[str]] = {
    "env": {"-u", "-C", "-S"},
    "exec": {"-a"},
    "nice": {"-n"},
    "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U"},
}
WRAPPER_COMMANDS = {"env", "command", "exec", "nohup", "time", "nice", "sudo"}
SHELL_COMMANDS = {"sh", "bash", "zsh", "dash"}
CONTROL_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "coproc"}

SHELL_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$", re.DOTALL)

PREFIX_COMPOUND_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "coproc", "time"}
)
CLOSING_COMPOUND_KEYWORDS = frozenset({"fi", "done", "esac", "}"})
HEADER_COMPOUND_KEYWORDS = frozenset({"for", "case"})

MIGRATE_CONSENT_ENV_VARS = frozenset({"BD_ALLOW_MIGRATE", "BD_ALLOW_REMOTE_MIGRATE"})

BD_EDIT_BLOCK_MESSAGE = (
    "beads: 'bd edit' opens an interactive $EDITOR and hangs agent sessions. "
    "Use non-interactive 'bd update <id> --title/--description/--notes/--design/--acceptance' instead."
)

BD_MIGRATE_BLOCK_MESSAGE = (
    "beads: schema migrations ('bd migrate schema', 'bd migrate --force', "
    "'BD_ALLOW_MIGRATE', 'BD_ALLOW_REMOTE_MIGRATE') are one-way and require "
    "explicit operator consent. Stop and ask the user to back up the store "
    "and run the migration manually."
)


class LockTimeoutError(Exception):
    """Raised when the per-store flock cannot be acquired within the timeout."""


@dataclass(frozen=True)
class StoreTarget:
    run_dir: Path
    beads_dir: Path
    db_id: str


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError:
        return default


def _remaining(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


def _bounded_timeout(op_timeout: float, deadline: float) -> float:
    rem = _remaining(deadline)
    if rem <= 0.0:
        return 0.0
    return min(op_timeout, rem)


def clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("CDPATH", None)
    if extra:
        env.update(extra)
    return env


def resolve_bd() -> str | None:
    """Resolve `bd` executable, preferring the pre-anchored BEADS_HOOK_BD env var."""
    anchored = os.environ.get("BEADS_HOOK_BD", "").strip()
    if anchored:
        if os.path.isabs(anchored):
            if os.path.isfile(anchored) and os.access(anchored, os.X_OK):
                return anchored
            return None
        found = shutil.which(anchored)
        if found:
            return found
    return shutil.which("bd")


def read_event_json() -> dict[str, Any]:
    """Read optional JSON hook payload from stdin without failing on empty/bad input."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
    except OSError:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def holds_store(beads_dir: Path) -> bool:
    """Return True if `beads_dir` holds Beads project files (matches bd 1.3.4)."""
    if not beads_dir.is_dir():
        return False
    for marker in ("metadata.json", "config.yaml", "dolt", "embeddeddolt", "redirect"):
        p = beads_dir / marker
        if marker in {"dolt", "embeddeddolt"}:
            if p.is_dir():
                return True
        elif marker == "redirect":
            if p.is_file():
                return True
        elif p.exists():
            return True
    try:
        for entry in beads_dir.iterdir():
            name = entry.name
            if name.endswith(".db") and name != "vc.db" and ".backup" not in name:
                return True
    except OSError:
        return False
    return False


def _read_dolt_database_from_metadata(beads_dir: Path) -> str | None:
    meta_path = beads_dir / "metadata.json"
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("dolt_database", "database"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _find_nearest_local_beads_dir(candidate_dir: Path) -> Path | None:
    """Walk up from `candidate_dir` (stopping at git root) for a local `.beads/` store."""
    cur = candidate_dir.resolve()
    while True:
        cand = cur / ".beads"
        if holds_store(cand):
            return cand
        if (cur / ".git").exists() or cur.parent == cur:
            return None
        cur = cur.parent


def _resolve_db_identity(candidate_dir: Path, beads_dir: Path, where_stdout: str) -> str:
    """Determine the effective database identity for deduplicating roots.

    Beads preserves a redirect source's `dolt_database` even when two roots
    redirect to the same `.beads` directory. Combine the `bd where` database
    line with any redirect-source `metadata.json` `dolt_database` override so
    distinct databases sharing a `.beads` directory are never collapsed.
    """
    where_db = ""
    for line in where_stdout.splitlines()[1:]:
        stripped = line.strip()
        if stripped.lower().startswith("database:"):
            where_db = stripped.split(":", 1)[1].strip()
            break

    local_beads = _find_nearest_local_beads_dir(candidate_dir)
    source_db = ""
    if local_beads is not None and local_beads.resolve() != beads_dir:
        source_db = _read_dolt_database_from_metadata(local_beads) or ""

    target_db = _read_dolt_database_from_metadata(beads_dir) or ""
    effective_db = source_db or target_db or where_db or str(beads_dir)
    return effective_db


def extract_workspace_dirs(event: dict[str, Any], agent: str) -> list[Path]:
    """Collect deduplicated candidate workspace directories from event/env/cwd."""
    raw_dirs: list[str] = []

    def add(val: Any) -> None:
        if isinstance(val, str) and val.strip():
            raw_dirs.append(val.strip())

    def add_list(val: Any) -> None:
        if isinstance(val, list):
            for item in val:
                add(item)

    if agent == "antigravity":
        add_list(event.get("workspacePaths"))
        add(event.get("cwd"))
    else:
        add_list(event.get("workspace_roots"))
        add_list(event.get("workspacePaths"))
        add(event.get("cwd"))
        tool_input = event.get("tool_input")
        if isinstance(tool_input, dict):
            add(tool_input.get("cwd"))
        add(os.environ.get("AUGMENT_PROJECT_DIR"))

    if not raw_dirs:
        add(os.getcwd())

    seen: set[str] = set()
    result: list[Path] = []
    for item in raw_dirs:
        abs_path = os.path.abspath(os.path.expanduser(item))
        if abs_path not in seen:
            seen.add(abs_path)
            result.append(Path(abs_path))
    return result


def discover_store(
    bd_path: str, candidate_dir: Path, env: dict[str, str], deadline: float
) -> tuple[StoreTarget | None, str | None]:
    """Resolve the active Beads store for `candidate_dir` via `bd where`.

    Returns `(StoreTarget | None, diagnostic_warning | None)`.
    Normal non-Beads directories return `(None, None)`. Timeouts, launch errors,
    and unexpected `bd where` failures return `(None, warning)` so callers can
    surface them instead of silently dropping an existing store.
    """
    if not candidate_dir.is_dir():
        return None, None

    op_timeout = _bounded_timeout(
        _env_float("BEADS_HOOK_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT_S), deadline
    )
    if op_timeout <= 0.0:
        return None, f"beads: hook time budget exhausted before checking {candidate_dir}"

    try:
        res = subprocess.run(
            [bd_path, "where", "--sandbox", "--json=false"],
            cwd=str(candidate_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=op_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            None,
            f"beads: 'bd where' timed out after {op_timeout:g}s in {candidate_dir}; skipping root.",
        )
    except OSError as exc:
        return None, f"beads: 'bd where' failed to start in {candidate_dir}: {exc}"

    if res.returncode == 0:
        first_line = ""
        for line in res.stdout.splitlines():
            stripped = line.strip()
            if stripped:
                first_line = stripped
                break
        if not first_line:
            return None, None
        beads_dir = Path(first_line)
        if not beads_dir.is_absolute():
            beads_dir = (candidate_dir / beads_dir).resolve()
        else:
            beads_dir = beads_dir.resolve()
        if holds_store(beads_dir):
            db_id = _resolve_db_identity(candidate_dir, beads_dir, res.stdout)
            return StoreTarget(run_dir=candidate_dir, beads_dir=beads_dir, db_id=db_id), None
        return None, None

    combined = (res.stdout + "\n" + res.stderr).strip()
    lower = combined.lower()
    if "no active beads workspace" in lower or "no beads database found" in lower:
        return None, None

    # Only fall back to direct `.beads` check if an older/minimal `bd` binary
    # literally does not recognize the `where` subcommand.
    if "unknown command" in lower and "where" in lower:
        direct = (candidate_dir / ".beads").resolve()
        if holds_store(direct):
            db_id = _read_dolt_database_from_metadata(direct) or str(direct)
            return StoreTarget(run_dir=candidate_dir, beads_dir=direct, db_id=db_id), None
        return None, None

    return (
        None,
        f"beads: 'bd where' failed in {candidate_dir} (exit {res.returncode}): {combined}",
    )


def discover_unique_stores(
    bd_path: str, candidate_dirs: list[Path], env: dict[str, str], deadline: float
) -> tuple[list[StoreTarget], list[str]]:
    """Discover deduplicated stores across workspace dirs, returning `(stores, warnings)`."""
    seen_keys: set[tuple[Path, str]] = set()
    stores: list[StoreTarget] = []
    warnings: list[str] = []
    for candidate in candidate_dirs:
        if _remaining(deadline) <= 0.0:
            warnings.append(
                f"beads: hook time budget exhausted before checking {candidate}; skipping remaining roots."
            )
            break
        target, warning = discover_store(bd_path, candidate, env, deadline)
        if warning:
            warnings.append(warning)
        if target is None:
            continue
        dedup_key = (target.beads_dir, target.db_id)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        stores.append(target)
    return stores, warnings


@contextlib.contextmanager
def lock_store(beads_dir: Path, timeout_s: float) -> Iterator[int]:
    """Acquire an exclusive kernel `flock` on `<beads_dir>/.beads-hook.lock`.

    Fails closed on symlinks (`O_NOFOLLOW`) without ever unlinking the lock path,
    preventing TOCTOU races where a concurrent hook could delete another hook's
    live lock inode. Yields the open file descriptor so callers can pass
    `pass_fds=(lock_fd,)` to `bd` subprocesses.
    """
    lock_path = beads_dir / HOOK_LOCK_NAME
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(
                errno.ELOOP,
                f"refusing to follow symlinked lock path {lock_path}; remove it manually if stale",
            ) from exc
        raise

    locked = False
    try:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(
                        f"timed out after {timeout_s:g}s waiting for {lock_path}"
                    ) from exc
                time.sleep(min(0.05, max(0.005, deadline - time.monotonic())))
        yield fd
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def get_bd_config(
    bd_path: str,
    run_dir: Path,
    key: str,
    env: dict[str, str],
    deadline: float,
    pass_fds: tuple[int, ...] = (),
) -> str | None:
    """Read a `bd config get <key>` setting; return None if unset or unreadable."""
    op_timeout = _bounded_timeout(
        _env_float("BEADS_HOOK_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT_S), deadline
    )
    if op_timeout <= 0.0:
        return None
    try:
        res = subprocess.run(
            [bd_path, "config", "get", key, "--sandbox", "--json=false"],
            cwd=str(run_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=op_timeout,
            pass_fds=pass_fds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        val = line.strip()
        if not val:
            continue
        if "(not set" in val.lower():
            return None
        return val.lower()
    return None


def list_dolt_remotes(
    bd_path: str,
    run_dir: Path,
    env: dict[str, str],
    deadline: float,
    pass_fds: tuple[int, ...] = (),
) -> tuple[set[str] | None, str | None]:
    """Return `(remotes, error)` from `bd dolt remote list --json=false`.

    Distinguishes a clean empty remote listing (`(set(), None)`) from probe
    timeouts, launch failures, or non-zero exits (`(None, warning)`).
    """
    op_timeout = _bounded_timeout(
        _env_float("BEADS_HOOK_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT_S), deadline
    )
    if op_timeout <= 0.0:
        return None, f"beads: hook time budget exhausted before checking Dolt remotes in {run_dir}."
    try:
        res = subprocess.run(
            [bd_path, "dolt", "remote", "list", "--sandbox", "--json=false"],
            cwd=str(run_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=op_timeout,
            pass_fds=pass_fds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            None,
            f"beads: 'bd dolt remote list' timed out after {op_timeout:g}s in {run_dir}.",
        )
    except OSError as exc:
        return None, f"beads: 'bd dolt remote list' failed to start in {run_dir}: {exc}"
    if res.returncode != 0:
        detail = (res.stdout + "\n" + res.stderr).strip()
        return (
            None,
            f"beads: 'bd dolt remote list' failed in {run_dir} (exit {res.returncode}): {detail}",
        )

    remotes: set[str] = set()
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if (
            lower.startswith("no remotes configured")
            or lower.startswith("note:")
            or lower.startswith("warning:")
        ):
            continue
        parts = stripped.split()
        if len(parts) >= 2:
            name, target = parts[0], parts[1]
            if "://" in target or "/" in target or ":" in target:
                remotes.add(name)
    return remotes, None


def resolve_pull_remote(
    bd_path: str,
    run_dir: Path,
    env: dict[str, str],
    deadline: float,
    pass_fds: tuple[int, ...] = (),
) -> tuple[str | None, str | None]:
    """Return `(remote, error)` for SessionStart pull."""
    if get_bd_config(bd_path, run_dir, "dolt.local-only", env, deadline, pass_fds=pass_fds) == "true":
        return None, None
    remotes, err = list_dolt_remotes(bd_path, run_dir, env, deadline, pass_fds=pass_fds)
    if err is not None:
        return None, f"{err} Skipped SessionStart pull (context may be stale)."
    assert remotes is not None
    return ("origin" if "origin" in remotes else None), None


def resolve_push_remote(
    bd_path: str,
    run_dir: Path,
    env: dict[str, str],
    deadline: float,
    pass_fds: tuple[int, ...] = (),
) -> tuple[str | None, str | None]:
    """Return `(remote, error)` for Stop/SessionEnd push."""
    if get_bd_config(bd_path, run_dir, "dolt.local-only", env, deadline, pass_fds=pass_fds) == "true":
        return None, None
    if get_bd_config(bd_path, run_dir, "no-push", env, deadline, pass_fds=pass_fds) == "true":
        return None, None
    if get_bd_config(bd_path, run_dir, "dolt.auto-push", env, deadline, pass_fds=pass_fds) == "false":
        return None, None
    remotes, err = list_dolt_remotes(bd_path, run_dir, env, deadline, pass_fds=pass_fds)
    if err is not None:
        return None, f"{err} Commits are local and remote push status could not be verified."
    assert remotes is not None
    return ("origin" if "origin" in remotes else None), None


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


# ---------------------------------------------------------------------------
# Subcommand: prime (SessionStart)
# ---------------------------------------------------------------------------


def cmd_prime(agent: str) -> int:
    event = read_event_json()
    bd_path = resolve_bd()
    if not bd_path:
        if agent == "antigravity":
            _emit_json({})
        return 0

    total_budget = _env_float("BEADS_HOOK_TOTAL_TIMEOUT", DEFAULT_PRIME_TOTAL_TIMEOUT_S)
    deadline = time.monotonic() + total_budget
    prime_reserve = min(DEFAULT_PRIME_RESERVE_S, total_budget * 0.5)

    env = clean_subprocess_env()
    dirs = extract_workspace_dirs(event, agent)

    pull_enabled = os.environ.get("BEADS_HOOK_NO_PULL", "").strip() != "1"
    pull_cap = _env_float("BEADS_HOOK_PULL_TIMEOUT", DEFAULT_PULL_TIMEOUT_S)
    prime_cap = _env_float("BEADS_HOOK_PRIME_TIMEOUT", DEFAULT_PRIME_TIMEOUT_S)

    # Interleave discovery and priming per candidate root so slow/failing later
    # roots cannot consume the startup budget before an earlier healthy store is
    # primed, while still reserving prime headroom during discovery.
    seen_keys: set[tuple[Path, str]] = set()
    chunks: list[str] = []
    for idx, candidate in enumerate(dirs):
        if _remaining(deadline) <= 0.1:
            skipped = ", ".join(str(d) for d in dirs[idx:])
            chunks.append(
                f"beads: SessionStart time budget exhausted before checking remaining root(s): {skipped}"
            )
            break

        discovery_deadline = max(time.monotonic() + 0.2, deadline - prime_reserve)
        store, warning = discover_store(bd_path, candidate, env, min(deadline, discovery_deadline))
        if warning:
            chunks.append(warning)
        if store is None:
            continue

        dedup_key = (store.beads_dir, store.db_id)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        if pull_enabled:
            pull_budget = min(pull_cap, max(0.0, _remaining(deadline) - prime_reserve))
            if pull_budget > 0.1:
                pull_deadline = min(deadline - prime_reserve, time.monotonic() + pull_budget)
                remote, pull_probe_err = resolve_pull_remote(bd_path, store.run_dir, env, pull_deadline)
                if pull_probe_err:
                    chunks.append(pull_probe_err)
                elif remote:
                    actual_pull_timeout = _bounded_timeout(pull_cap, pull_deadline)
                    if actual_pull_timeout <= 0.05:
                        chunks.append(
                            f"beads: skipped 'bd dolt pull --remote {remote}' in {store.run_dir} "
                            "to preserve SessionStart time for 'bd prime' (context may be stale)."
                        )
                    else:
                        try:
                            lock_wait = min(2.0, actual_pull_timeout * 0.5)
                            with lock_store(store.beads_dir, timeout_s=lock_wait) as lock_fd:
                                run_timeout = _bounded_timeout(actual_pull_timeout, pull_deadline)
                                if run_timeout <= 0.05:
                                    chunks.append(
                                        f"beads: skipped 'bd dolt pull --remote {remote}' in {store.run_dir} "
                                        "(insufficient time remaining; context may be stale)."
                                    )
                                else:
                                    pull_res = subprocess.run(
                                        [bd_path, "dolt", "pull", "--sandbox", "--remote", remote],
                                        cwd=str(store.run_dir),
                                        env=env,
                                        stdin=subprocess.DEVNULL,
                                        capture_output=True,
                                        text=True,
                                        timeout=run_timeout,
                                        pass_fds=(lock_fd,),
                                        check=False,
                                    )
                                    if pull_res.returncode != 0:
                                        detail = (pull_res.stderr or pull_res.stdout).strip()
                                        chunks.append(
                                            f"beads: 'bd dolt pull --remote {remote}' failed at session start "
                                            f"(context may be stale): {detail}"
                                        )
                        except LockTimeoutError:
                            chunks.append(
                                f"beads: skipped 'bd dolt pull --remote {remote}' at session start "
                                "(store lock busy; context may be stale)."
                            )
                        except subprocess.TimeoutExpired:
                            chunks.append(
                                f"beads: 'bd dolt pull --remote {remote}' timed out after {run_timeout:g}s "
                                "(context may be stale)."
                            )
                        except OSError as exc:
                            chunks.append(f"beads: 'bd dolt pull' could not run at session start: {exc}")

        prime_timeout = _bounded_timeout(prime_cap, deadline)
        if prime_timeout <= 0.05:
            chunks.append(
                f"beads: SessionStart time budget exhausted before 'bd prime' in {store.run_dir}."
            )
            break

        try:
            prime_res = subprocess.run(
                [bd_path, "prime", "--sandbox"],
                cwd=str(store.run_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=prime_timeout,
                check=False,
            )
            if prime_res.returncode == 0:
                out = prime_res.stdout.rstrip("\n")
                if out:
                    chunks.append(out)
            else:
                detail = (prime_res.stdout + prime_res.stderr).strip()
                chunks.append(
                    "beads: 'bd prime' failed, so this session has no Beads context "
                    f"and durable task tracking may be unavailable. Output: {detail}"
                )
        except subprocess.TimeoutExpired:
            chunks.append(
                f"beads: 'bd prime' timed out after {prime_timeout:g}s, so this session "
                "has no Beads context and durable task tracking may be unavailable."
            )
        except OSError as exc:
            chunks.append(
                "beads: 'bd prime' failed, so this session has no Beads context "
                f"and durable task tracking may be unavailable. Output: {exc}"
            )

    combined = "\n\n".join(chunks).strip()
    if agent == "antigravity":
        if combined:
            _emit_json({"injectSteps": [{"systemMessage": {"systemMessage": combined}}]})
        else:
            _emit_json({})
    else:
        if combined:
            sys.stdout.write(combined + "\n")
            sys.stdout.flush()
    return 0


# ---------------------------------------------------------------------------
# Subcommand: guard (PreToolUse — block `bd edit` and unconsented migrations)
# ---------------------------------------------------------------------------


@dataclass
class _GuardEnvState:
    exported_migrate_vars: set[str]
    shell_migrate_vars: set[str]
    marked_for_export: set[str]
    readonly_migrate_vars: set[str] = field(default_factory=set)
    allexport: bool = False
    functions: dict[str, frozenset[tuple[ShellItem, ...]]] = field(default_factory=dict)
    exported_functions: set[str] = field(default_factory=set)
    may_local_vars: set[str] = field(default_factory=set)
    must_local_vars: set[str] = field(default_factory=set)

    def copy(self) -> _GuardEnvState:
        return _GuardEnvState(
            exported_migrate_vars=set(self.exported_migrate_vars),
            shell_migrate_vars=set(self.shell_migrate_vars),
            marked_for_export=set(self.marked_for_export),
            readonly_migrate_vars=set(self.readonly_migrate_vars),
            allexport=self.allexport,
            functions=dict(self.functions),
            exported_functions=set(self.exported_functions),
            may_local_vars=set(self.may_local_vars),
            must_local_vars=set(self.must_local_vars),
        )

    def join(self, other: _GuardEnvState) -> _GuardEnvState:
        merged_funcs: dict[str, frozenset[tuple[ShellItem, ...]]] = {}
        for fname in self.functions.keys() | other.functions.keys():
            a = self.functions.get(fname, frozenset({()}))
            b = other.functions.get(fname, frozenset({()}))
            merged_funcs[fname] = a | b
        return _GuardEnvState(
            exported_migrate_vars=self.exported_migrate_vars | other.exported_migrate_vars,
            shell_migrate_vars=self.shell_migrate_vars | other.shell_migrate_vars,
            marked_for_export=self.marked_for_export | other.marked_for_export,
            readonly_migrate_vars=self.readonly_migrate_vars | other.readonly_migrate_vars,
            allexport=self.allexport or other.allexport,
            functions=merged_funcs,
            exported_functions=self.exported_functions | other.exported_functions,
            may_local_vars=self.may_local_vars | other.may_local_vars,
            must_local_vars=self.must_local_vars & other.must_local_vars,
        )


def _join_opt(
    a: _GuardEnvState | None, b: _GuardEnvState | None
) -> _GuardEnvState | None:
    if a is None:
        return b
    if b is None:
        return a
    return a.join(b)


def _split_env_s(text: str) -> list[Token]:
    """Split an `env -S` string using BSD/GNU `env` escaping and splitting rules.

    Supports `\\_` as a word separator outside quotes (literal space inside
    double quotes), `\\c` to stop further processing, unquoted `#` comments at
    word boundaries, standard `\\t`/`\\n`/`\\r`/`\\f`/`\\v` escapes, and single
    or double quotes.
    """
    tokens: list[Token] = []
    buf: list[str] = []
    in_word = False
    word_quoted = False
    quote: str | None = None
    i = 0
    n = len(text)
    escapes = {"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v"}

    def flush() -> None:
        nonlocal in_word, word_quoted
        if in_word:
            tokens.append(Token("".join(buf), quoted=word_quoted))
            buf.clear()
            in_word = False
            word_quoted = False

    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == '"':
                quote = None
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                nxt = text[i + 1]
                if nxt == "_":
                    buf.append(" ")
                else:
                    buf.append(escapes.get(nxt, nxt))
                i += 2
                continue
            buf.append(ch)
            i += 1
            continue

        # Outside quotes
        if ch in " \t\n\r":
            flush()
            i += 1
            continue
        if ch == "#" and not in_word:
            break
        if ch in {"'", '"'}:
            quote = ch
            in_word = True
            word_quoted = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "_":
                flush()
                i += 2
                continue
            if nxt == "c":
                flush()
                break
            buf.append(escapes.get(nxt, nxt))
            in_word = True
            i += 2
            continue
        buf.append(ch)
        in_word = True
        i += 1

    flush()
    return tokens


def _restore_frame_locals(
    caller: _GuardEnvState,
    exit_state: _GuardEnvState,
    prefix_shadowed: set[str],
) -> _GuardEnvState:
    """Restore function-local and prefix-shadowed vars onto `exit_state`."""
    out = exit_state.copy()
    may_restore = exit_state.may_local_vars | prefix_shadowed
    must_restore = exit_state.must_local_vars | prefix_shadowed
    for name in MIGRATE_CONSENT_ENV_VARS:
        if name in must_restore:
            for attr in (
                "exported_migrate_vars",
                "shell_migrate_vars",
                "marked_for_export",
                "readonly_migrate_vars",
            ):
                dst: set[str] = getattr(out, attr)
                if name in getattr(caller, attr):
                    dst.add(name)
                else:
                    dst.discard(name)
        elif name in may_restore:
            for attr in (
                "exported_migrate_vars",
                "shell_migrate_vars",
                "marked_for_export",
                "readonly_migrate_vars",
            ):
                if name in getattr(caller, attr):
                    getattr(out, attr).add(name)
    out.may_local_vars = set(caller.may_local_vars)
    out.must_local_vars = set(caller.must_local_vars)
    return out


def _apply_var_assignment(
    state: _GuardEnvState,
    name: str,
    val: str,
    *,
    append: bool = False,
    force_export: bool = False,
    unexport: bool = False,
    mark_readonly: bool = False,
) -> None:
    if name not in MIGRATE_CONSENT_ENV_VARS:
        return
    if name in state.readonly_migrate_vars:
        return
    has_value = (val != "") or (append and name in state.shell_migrate_vars)
    if has_value:
        state.shell_migrate_vars.add(name)
        if unexport:
            state.marked_for_export.discard(name)
            state.exported_migrate_vars.discard(name)
        elif force_export or state.allexport or name in state.marked_for_export:
            state.marked_for_export.add(name)
            state.exported_migrate_vars.add(name)
    else:
        state.shell_migrate_vars.discard(name)
        state.exported_migrate_vars.discard(name)
        if unexport:
            state.marked_for_export.discard(name)
        elif force_export or state.allexport:
            state.marked_for_export.add(name)
    if mark_readonly:
        state.readonly_migrate_vars.add(name)


def _update_env_builtin(
    cmd_name: str,
    args: list[Token],
    state: _GuardEnvState,
    prefix_assigns: dict[str, bool] | None = None,
    in_function: bool = False,
) -> None:
    """Update tracked shell/export/readonly migration vars for env builtins."""
    k = 0
    n = len(args)

    if cmd_name == "set":
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text in {"--", "-"}:
                break
            if tok.text in {"-o", "+o"}:
                if k + 1 < n and args[k + 1].text.lower().replace("_", "") == "allexport":
                    state.allexport = tok.text == "-o"
                k += 2
                continue
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                if "a" in tok.text[1:]:
                    state.allexport = True
                if tok.text.endswith("o"):
                    if k + 1 < n and args[k + 1].text.lower().replace("_", "") == "allexport":
                        state.allexport = True
                    k += 2
                    continue
                k += 1
                continue
            if tok.text.startswith("+") and not tok.text.startswith("++") and len(tok.text) > 1:
                if "a" in tok.text[1:]:
                    state.allexport = False
                if tok.text.endswith("o"):
                    if k + 1 < n and args[k + 1].text.lower().replace("_", "") == "allexport":
                        state.allexport = False
                    k += 2
                    continue
                k += 1
                continue
            break
        return

    if cmd_name == "unset":
        is_func = False
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                k += 1
                break
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                if "f" in tok.text[1:]:
                    is_func = True
                k += 1
                continue
            if tok.text.startswith("--"):
                k += 1
                continue
            break
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if is_func:
                state.functions.pop(tok.text, None)
                state.exported_functions.discard(tok.text)
            elif (
                tok.text in MIGRATE_CONSENT_ENV_VARS
                and tok.text not in state.readonly_migrate_vars
            ):
                state.shell_migrate_vars.discard(tok.text)
                state.exported_migrate_vars.discard(tok.text)
                state.marked_for_export.discard(tok.text)
            k += 1
        return

    if cmd_name == "readonly":
        is_func = False
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                k += 1
                break
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                if "f" in tok.text[1:]:
                    is_func = True
                k += 1
                continue
            if tok.text.startswith("--"):
                k += 1
                continue
            break
        if is_func:
            return
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            m = SHELL_ASSIGN_RE.match(tok.text)
            if m:
                name, op, val = m.group(1), m.group(2), m.group(3)
                is_append = op == "+="
                if is_append and val == "" and prefix_assigns and prefix_assigns.get(name):
                    val = "1"
                _apply_var_assignment(state, name, val, append=is_append, mark_readonly=True)
            elif tok.text in MIGRATE_CONSENT_ENV_VARS:
                if (
                    prefix_assigns
                    and tok.text in prefix_assigns
                    and tok.text not in state.readonly_migrate_vars
                ):
                    _apply_var_assignment(
                        state, tok.text, "1" if prefix_assigns[tok.text] else ""
                    )
                state.readonly_migrate_vars.add(tok.text)
            k += 1
        return

    if cmd_name == "export":
        unexport = False
        is_func = False
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                k += 1
                break
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                if "n" in tok.text[1:]:
                    unexport = True
                if "f" in tok.text[1:]:
                    is_func = True
                k += 1
                continue
            if tok.text.startswith("--"):
                k += 1
                continue
            break
        if is_func:
            while k < n:
                tok = args[k]
                if tok.is_redir:
                    k += 2
                    continue
                if unexport:
                    state.exported_functions.discard(tok.text)
                else:
                    state.exported_functions.add(tok.text)
                k += 1
            return
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            m = SHELL_ASSIGN_RE.match(tok.text)
            if m:
                name, op, val = m.group(1), m.group(2), m.group(3)
                is_append = op == "+="
                if is_append and val == "" and prefix_assigns and prefix_assigns.get(name):
                    val = "1"
                _apply_var_assignment(
                    state,
                    name,
                    val,
                    append=is_append,
                    force_export=not unexport,
                    unexport=unexport,
                )
            elif tok.text in MIGRATE_CONSENT_ENV_VARS:
                if unexport:
                    if tok.text not in state.readonly_migrate_vars:
                        state.marked_for_export.discard(tok.text)
                        state.exported_migrate_vars.discard(tok.text)
                else:
                    state.marked_for_export.add(tok.text)
                    if (
                        prefix_assigns
                        and tok.text in prefix_assigns
                        and tok.text not in state.readonly_migrate_vars
                    ):
                        if prefix_assigns[tok.text]:
                            state.shell_migrate_vars.add(tok.text)
                            state.exported_migrate_vars.add(tok.text)
                        else:
                            state.shell_migrate_vars.discard(tok.text)
                            state.exported_migrate_vars.discard(tok.text)
                    elif tok.text in state.shell_migrate_vars:
                        state.exported_migrate_vars.add(tok.text)
            k += 1
        return

    if cmd_name in {"declare", "typeset", "local"}:
        if cmd_name == "local" and not in_function:
            return
        exporting = False
        unexport = False
        mark_readonly = False
        is_global = False
        is_func = False
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                k += 1
                break
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                if "x" in tok.text[1:]:
                    exporting = True
                    unexport = False
                if "r" in tok.text[1:]:
                    mark_readonly = True
                if "g" in tok.text[1:] and cmd_name != "local":
                    is_global = True
                if "f" in tok.text[1:] or "F" in tok.text[1:]:
                    is_func = True
                k += 1
                continue
            if tok.text.startswith("+") and not tok.text.startswith("++") and len(tok.text) > 1:
                if "x" in tok.text[1:]:
                    exporting = False
                    unexport = True
                k += 1
                continue
            if tok.text.startswith("--"):
                k += 1
                continue
            break
        if is_func:
            while k < n:
                tok = args[k]
                if tok.is_redir:
                    k += 2
                    continue
                if unexport:
                    state.exported_functions.discard(tok.text)
                elif exporting:
                    state.exported_functions.add(tok.text)
                k += 1
            return
        is_local_decl = (cmd_name == "local") or (in_function and not is_global)
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            m = SHELL_ASSIGN_RE.match(tok.text)
            if m:
                name, op, val = m.group(1), m.group(2), m.group(3)
                is_append = op == "+="
                if is_local_decl and name in MIGRATE_CONSENT_ENV_VARS:
                    if name not in state.readonly_migrate_vars:
                        # Bash local bindings inherit `marked_for_export` from the
                        # enclosing scope; only an explicit unexport clears it.
                        if name not in state.may_local_vars and not is_append:
                            state.shell_migrate_vars.discard(name)
                            state.exported_migrate_vars.discard(name)
                        state.may_local_vars.add(name)
                        state.must_local_vars.add(name)
                if is_append and val == "" and prefix_assigns and prefix_assigns.get(name):
                    val = "1"
                _apply_var_assignment(
                    state,
                    name,
                    val,
                    append=is_append,
                    force_export=exporting,
                    unexport=unexport,
                    mark_readonly=mark_readonly,
                )
            elif tok.text in MIGRATE_CONSENT_ENV_VARS:
                name = tok.text
                if is_local_decl and name not in state.readonly_migrate_vars:
                    # Bare `local VAR` / `declare VAR` leaves the shell variable
                    # unset, but Bash preserves the inherited export attribute and
                    # child-environment value until overwritten or explicitly unset.
                    if name not in state.may_local_vars:
                        state.shell_migrate_vars.discard(name)
                    state.may_local_vars.add(name)
                    state.must_local_vars.add(name)
                if unexport:
                    if name not in state.readonly_migrate_vars:
                        state.marked_for_export.discard(name)
                        state.exported_migrate_vars.discard(name)
                elif exporting:
                    state.marked_for_export.add(name)
                    if (
                        prefix_assigns
                        and name in prefix_assigns
                        and name not in state.readonly_migrate_vars
                    ):
                        if prefix_assigns[name]:
                            state.shell_migrate_vars.add(name)
                            state.exported_migrate_vars.add(name)
                        else:
                            state.shell_migrate_vars.discard(name)
                            state.exported_migrate_vars.discard(name)
                    elif name in state.shell_migrate_vars:
                        state.exported_migrate_vars.add(name)
                if mark_readonly:
                    state.readonly_migrate_vars.add(name)
            k += 1


def _segment_guard_reason(
    tokens: list[Token],
    state: _GuardEnvState,
    depth: int = 0,
    call_stack: frozenset[str] = frozenset(),
    in_function: bool = False,
) -> tuple[str | None, bool]:
    """Evaluate a simple command segment; return `(block_reason, did_return)`."""
    toks = list(tokens)
    idx = 0
    leading_assigns: list[tuple[str, bool, str]] = []
    prefix_assigns: dict[str, bool] = {}
    cmd_migrate_vars = set(state.exported_migrate_vars)
    cmd_exported_funcs: dict[str, frozenset[tuple[ShellItem, ...]]] = {
        fname: state.functions[fname]
        for fname in state.exported_functions
        if fname in state.functions
    }
    saw_wrapper = False
    saw_external_wrapper = False
    s_expansions = 0

    def _unset_env_name(env_name: str) -> None:
        cmd_migrate_vars.discard(env_name)
        if env_name.startswith("BASH_FUNC_"):
            rest_fn = env_name[len("BASH_FUNC_") :]
            for suffix in ("%%", "()"):
                if rest_fn.endswith(suffix):
                    cmd_exported_funcs.pop(rest_fn[: -len(suffix)], None)
                    break

    # Strip leading shell control keywords, redirections, env assignments, and wrappers.
    while idx < len(toks):
        tok = toks[idx]
        if tok.is_redir:
            idx += 2
            continue
        if not tok.quoted and tok.text in CONTROL_KEYWORDS:
            idx += 1
            continue
        if not saw_wrapper and not tok.quoted and tok.text == "time":
            idx += 1
            if idx < len(toks) and not toks[idx].quoted and toks[idx].text == "-p":
                idx += 1
            if idx < len(toks) and not toks[idx].quoted and toks[idx].text == "--":
                idx += 1
            continue
        if not saw_wrapper and tok.assign_prefix_unquoted:
            m = SHELL_ASSIGN_RE.match(tok.text)
            if m:
                name, op, val = m.group(1), m.group(2), m.group(3)
                is_append = op == "+="
                leading_assigns.append((name, is_append, val))
                if name in MIGRATE_CONSENT_ENV_VARS:
                    if name not in state.readonly_migrate_vars:
                        has_val = val != "" or (
                            is_append
                            and (
                                prefix_assigns.get(name, False)
                                or name in cmd_migrate_vars
                                or name in state.shell_migrate_vars
                            )
                        )
                        prefix_assigns[name] = has_val
                        if has_val:
                            cmd_migrate_vars.add(name)
                        else:
                            cmd_migrate_vars.discard(name)
            idx += 1
            continue

        # Resolve known shell functions BEFORE builtins and wrappers (unless bypassed
        # by `command`, `builtin`, `env`, etc., or already active in `call_stack`).
        if (
            not saw_wrapper
            and tok.text in state.functions
            and tok.text not in call_stack
        ):
            fn_name = tok.text
            bodies = state.functions[fn_name]
            caller_snapshot = state.copy()
            call_state = state.copy()
            call_state.may_local_vars = set()
            call_state.must_local_vars = set()
            prefix_shadowed = set(prefix_assigns.keys())
            for name, has_val in prefix_assigns.items():
                if name not in call_state.readonly_migrate_vars:
                    if has_val:
                        call_state.shell_migrate_vars.add(name)
                        call_state.exported_migrate_vars.add(name)
                        call_state.marked_for_export.add(name)
                    else:
                        call_state.shell_migrate_vars.discard(name)
                        call_state.exported_migrate_vars.discard(name)

            exit_states: list[_GuardEnvState] = []
            next_stack = call_stack | {fn_name}
            for body in bodies:
                if not body:
                    exit_states.append(caller_snapshot.copy())
                    continue
                sub_eval = _GuardFlowEvaluator(
                    list(body), depth=depth, call_stack=next_stack, in_function=True
                )
                reason, fallthrough = sub_eval.eval_list(call_state.copy())
                if reason is not None:
                    return reason, False
                body_exits = list(sub_eval.returned_states)
                if fallthrough is not None:
                    body_exits.append(fallthrough)
                for ex in body_exits:
                    exit_states.append(
                        _restore_frame_locals(caller_snapshot, ex, prefix_shadowed)
                    )

            if exit_states:
                merged = exit_states[0]
                for b in exit_states[1:]:
                    merged = merged.join(b)
                state.exported_migrate_vars = merged.exported_migrate_vars
                state.shell_migrate_vars = merged.shell_migrate_vars
                state.marked_for_export = merged.marked_for_export
                state.readonly_migrate_vars = merged.readonly_migrate_vars
                state.allexport = merged.allexport
                state.functions = merged.functions
                state.exported_functions = merged.exported_functions
                state.may_local_vars = merged.may_local_vars
                state.must_local_vars = merged.must_local_vars
            return None, False

        base = os.path.basename(tok.text)
        if tok.text == "builtin":
            saw_wrapper = True
            idx += 1
            if idx < len(toks) and toks[idx].text == "--":
                idx += 1
            continue

        if base in WRAPPER_COMMANDS:
            saw_wrapper = True
            if base != "command":
                saw_external_wrapper = True
            val_flags = WRAPPER_VALUE_FLAGS.get(base, set())
            idx += 1
            cmd_query_only = False
            options_done = False
            while idx < len(toks):
                w = toks[idx]
                if w.is_redir:
                    idx += 2
                    continue
                if not options_done and w.text == "--":
                    idx += 1
                    if base == "env":
                        options_done = True
                        continue
                    break
                if (
                    not options_done
                    and base == "command"
                    and w.text.startswith("-")
                    and not w.text.startswith("--")
                    and any(c in w.text[1:] for c in ("v", "V"))
                ):
                    cmd_query_only = True
                    idx += 1
                    continue
                if base == "env":
                    if not options_done:
                        if w.text in {"-i", "--ignore-environment", "-"}:
                            cmd_migrate_vars.clear()
                            cmd_exported_funcs.clear()
                            idx += 1
                            continue
                        if w.text in {"-u", "--unset"}:
                            if idx + 1 < len(toks):
                                _unset_env_name(toks[idx + 1].text)
                            idx += 2
                            continue
                        if w.text.startswith("-u") and len(w.text) > 2:
                            _unset_env_name(w.text[2:])
                            idx += 1
                            continue
                        if w.text.startswith("--unset="):
                            _unset_env_name(w.text.split("=", 1)[1])
                            idx += 1
                            continue
                        if (
                            w.text in {"-S", "--split-string"}
                            or w.text.startswith("--split-string=")
                            or (w.text.startswith("-S") and len(w.text) > 2)
                        ):
                            if w.text in {"-S", "--split-string"}:
                                s_val = toks[idx + 1].text if idx + 1 < len(toks) else None
                                consume = 2
                            elif w.text.startswith("--split-string="):
                                s_val = w.text.split("=", 1)[1]
                                consume = 1
                            else:
                                s_val = w.text[2:]
                                consume = 1
                            if s_val is not None and s_expansions < 2 and depth < MAX_SUBST_DEPTH:
                                s_expansions += 1
                                s_toks = _split_env_s(s_val)
                                toks[idx : idx + consume] = s_toks
                                continue
                            idx += consume
                            continue
                        if w.text == "--chdir":
                            idx += 2
                            continue
                        if w.text.startswith("--chdir="):
                            idx += 1
                            continue
                        if w.text in val_flags:
                            idx += 2
                            continue
                        if w.text.startswith("-") and len(w.text) > 1:
                            if not w.text.startswith("--"):
                                if "i" in w.text[1:]:
                                    cmd_migrate_vars.clear()
                                    cmd_exported_funcs.clear()
                                if w.text.endswith("u"):
                                    if idx + 1 < len(toks):
                                        _unset_env_name(toks[idx + 1].text)
                                    idx += 2
                                    continue
                                if w.text.endswith("C"):
                                    idx += 2
                                    continue
                            idx += 1
                            continue
                    # POSIX `env` treats any operand containing `=` (even after `--`) as NAME=VALUE,
                    # with no shell `+=` append semantics.
                    if "=" in w.text and not w.text.startswith("="):
                        name, val = w.text.split("=", 1)
                        if name in MIGRATE_CONSENT_ENV_VARS:
                            if val != "":
                                cmd_migrate_vars.add(name)
                            else:
                                cmd_migrate_vars.discard(name)
                        idx += 1
                        continue
                    break
                if base == "sudo":
                    if not options_done and w.text in val_flags:
                        idx += 2
                        continue
                    if not options_done and w.text.startswith("-") and len(w.text) > 1:
                        idx += 1
                        continue
                    if "=" in w.text and not w.text.startswith("="):
                        name, val = w.text.split("=", 1)
                        if name in MIGRATE_CONSENT_ENV_VARS:
                            if val != "":
                                cmd_migrate_vars.add(name)
                            else:
                                cmd_migrate_vars.discard(name)
                        idx += 1
                        continue
                    break
                if w.text in val_flags:
                    idx += 2
                    continue
                if w.text.startswith("-") and len(w.text) > 1:
                    idx += 1
                    continue
                break
            if cmd_query_only:
                return None, False
            continue

        if not saw_external_wrapper and tok.text == "return" and in_function:
            if not saw_wrapper and leading_assigns:
                for name, is_append, val in leading_assigns:
                    _apply_var_assignment(state, name, val, append=is_append)
            return None, True

        if not saw_external_wrapper and tok.text in {
            "export",
            "readonly",
            "declare",
            "typeset",
            "local",
            "unset",
            "set",
        }:
            if (
                not saw_wrapper
                and tok.text in {"export", "readonly", "unset", "set"}
                and leading_assigns
            ):
                for name, is_append, val in leading_assigns:
                    _apply_var_assignment(state, name, val, append=is_append)
                _update_env_builtin(tok.text, toks[idx + 1 :], state, in_function=in_function)
            else:
                _update_env_builtin(
                    tok.text,
                    toks[idx + 1 :],
                    state,
                    prefix_assigns=prefix_assigns,
                    in_function=in_function,
                )
            return None, False

        if base in SHELL_COMMANDS and depth < MAX_SUBST_DEPTH:
            # Check for `bash -c "bd ..."` (including combined flags like `-lc`, `-ac`,
            # or options after `-c` like `bash -c -a "..."`).
            saw_c = False
            shell_allexport = False
            j = idx + 1
            while j < len(toks):
                arg = toks[j]
                if arg.is_redir:
                    j += 2
                    continue
                if arg.text == "--":
                    j += 1
                    break
                if arg.text in {"-o", "+o"}:
                    if (
                        j + 1 < len(toks)
                        and toks[j + 1].text.lower().replace("_", "") == "allexport"
                    ):
                        shell_allexport = arg.text == "-o"
                    j += 2
                    continue
                if arg.text in {"-O", "+O", "--rcfile", "--init-file"}:
                    j += 2
                    continue
                if (
                    arg.text.startswith(("-", "+"))
                    and not arg.text.startswith(("--", "++"))
                    and len(arg.text) > 1
                ):
                    enabling = arg.text.startswith("-")
                    if enabling and "c" in arg.text[1:]:
                        saw_c = True
                    if "a" in arg.text[1:]:
                        shell_allexport = enabling
                    if arg.text.endswith(("o", "O")):
                        if (
                            arg.text.endswith("o")
                            and j + 1 < len(toks)
                            and toks[j + 1].text.lower().replace("_", "") == "allexport"
                        ):
                            shell_allexport = enabling
                        j += 2
                        continue
                    j += 1
                    continue
                if arg.text.startswith("-") or arg.text.startswith("+"):
                    j += 1
                    continue
                break
            if saw_c:
                while j < len(toks) and toks[j].is_redir:
                    j += 2
                if j < len(toks):
                    child_funcs = cmd_exported_funcs if base in {"bash", "sh"} else None
                    return (
                        guard_block_reason(
                            toks[j].text,
                            depth=depth + 1,
                            inherited_migrate_vars=frozenset(cmd_migrate_vars),
                            initial_allexport=shell_allexport,
                            inherited_functions=child_funcs,
                        ),
                        False,
                    )
            return None, False

        break

    if idx >= len(toks):
        if not saw_wrapper and leading_assigns:
            for name, is_append, val in leading_assigns:
                _apply_var_assignment(state, name, val, append=is_append)
        return None, False

    if os.path.basename(toks[idx].text) != "bd":
        return None, False

    if cmd_migrate_vars:
        return BD_MIGRATE_BLOCK_MESSAGE, False

    # Walk past `bd` global flags (and interspersed redirections) to find the subcommand.
    idx += 1
    while idx < len(toks):
        tok = toks[idx]
        if tok.is_redir:
            idx += 2
            continue
        if tok.text in {"-h", "--help"}:
            return None, False
        if tok.text == "--":
            idx += 1
            break
        if tok.text in BD_VALUE_FLAGS:
            idx += 2
            continue
        if tok.text in BD_BOOL_FLAGS:
            idx += 1
            continue
        if tok.text.startswith("--") and "=" in tok.text:
            idx += 1
            continue
        if tok.text.startswith("-"):
            idx += 1
            continue
        break

    if idx >= len(toks):
        return None, False

    subcmd = toks[idx].text
    rest = toks[idx + 1 :]

    if subcmd == "edit":
        # Allow `bd edit --help` / `bd edit -h`.
        k = 0
        while k < len(rest):
            tok = rest[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                break
            if tok.text in {"-h", "--help"}:
                return None, False
            if tok.text in BD_VALUE_FLAGS:
                k += 2
                continue
            k += 1
        return BD_EDIT_BLOCK_MESSAGE, False

    if subcmd == "migrate":
        saw_help = False
        saw_force = False
        first_pos: str | None = None
        k = 0
        while k < len(rest):
            tok = rest[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                break
            if tok.text in {"-h", "--help"}:
                saw_help = True
                k += 1
                continue
            if tok.text == "--force":
                saw_force = True
                k += 1
                continue
            if tok.text.startswith("--force="):
                val = tok.text.split("=", 1)[1].strip().lower()
                if val not in {"false", "0", "f"}:
                    saw_force = True
                k += 1
                continue
            if tok.text in BD_VALUE_FLAGS:
                k += 2
                continue
            if tok.text.startswith("-"):
                k += 1
                continue
            if first_pos is None:
                first_pos = tok.text
            k += 1
        if saw_help:
            return None, False
        if first_pos == "schema" or saw_force:
            return BD_MIGRATE_BLOCK_MESSAGE, False
        return None, False

    return None, False


def _normalize_shell_items(items: list[ShellItem]) -> list[ShellItem]:
    """Peel leading unquoted compound keywords from segments into `ShellOp` markers."""
    out: list[ShellItem] = []
    for item in items:
        if isinstance(item, ShellOp):
            out.append(item)
            continue
        toks = list(item.tokens)
        subs = item.substitutions
        hd_subs = item.heredoc_substitutions
        while toks and not toks[0].quoted:
            kw = toks[0].text
            if kw == "function" and len(toks) >= 2:
                out.append(ShellSegment((toks[0], toks[1])))
                toks = toks[2:]
                continue
            if kw == "time":
                out.append(ShellOp("time"))
                toks = toks[1:]
                if toks and not toks[0].quoted and toks[0].text == "-p":
                    toks = toks[1:]
                if toks and not toks[0].quoted and toks[0].text == "--":
                    toks = toks[1:]
                continue
            if kw in PREFIX_COMPOUND_KEYWORDS:
                out.append(ShellOp(kw))
                toks = toks[1:]
                continue
            if kw in CLOSING_COMPOUND_KEYWORDS:
                out.append(ShellOp(kw))
                toks = toks[1:]
                break
            if kw in HEADER_COMPOUND_KEYWORDS:
                out.append(ShellOp(kw))
                toks = toks[1:]
                if toks or subs or hd_subs:
                    out.append(ShellSegment(tuple(toks), subs, hd_subs))
                toks = []
                subs = ()
                hd_subs = ()
                break
            break
        if toks or subs or hd_subs:
            out.append(ShellSegment(tuple(toks), subs, hd_subs))
    return out


def _is_redirect_only_segment(seg: ShellSegment) -> bool:
    """Return True if `seg` contains only redirections (e.g. after `)`, `fi`, `}`)."""
    if not seg.tokens:
        return True
    k = 0
    while k < len(seg.tokens):
        if seg.tokens[k].is_redir:
            k += 2
            continue
        return False
    return True


def _is_assignment_only_segment(tokens: tuple[Token, ...]) -> bool:
    """Return True if `tokens` has >=1 unquoted assignment and no command word."""
    saw_assign = False
    k = 0
    while k < len(tokens):
        tok = tokens[k]
        if tok.is_redir:
            k += 2
            continue
        if tok.assign_prefix_unquoted:
            saw_assign = True
            k += 1
            continue
        return False
    return saw_assign


class _GuardFlowEvaluator:
    """Flow-sensitive guard evaluator over normalized `ShellItem` streams.

    Preserves subshell (`(...)`), pipeline (`|`), background (`&`), AND/OR
    (`&&`/`||`), compound-branch (`if`/`while`/`until`/`for`/`case`/`{...}`),
    function-definition, and lexical command-substitution boundaries so
    clearing operations never discard parent-shell state unless they definitely
    execute in the parent.
    """

    def __init__(
        self,
        items: list[ShellItem],
        depth: int,
        call_stack: frozenset[str] = frozenset(),
        in_function: bool = False,
    ) -> None:
        self.items = items
        self.depth = depth
        self.call_stack = call_stack
        self.in_function = in_function
        self.returned_states: list[_GuardEnvState] = []
        self.pos = 0

    def _peek(self) -> ShellItem | None:
        if self.pos < len(self.items):
            return self.items[self.pos]
        return None

    def _peek_op(self) -> str | None:
        item = self._peek()
        return item.op if isinstance(item, ShellOp) else None

    def _skip_newlines(self) -> None:
        while self._peek_op() == "\n":
            self.pos += 1

    def _eval_subs(self, subs: tuple[str, ...], state: _GuardEnvState) -> str | None:
        if self.depth >= MAX_SUBST_DEPTH:
            return None
        for sub in subs:
            if sub.strip():
                reason = _eval_command_string(
                    sub, state.copy(), depth=self.depth + 1, call_stack=self.call_stack
                )
                if reason is not None:
                    return reason
        return None

    def _consume_trailing_redirs(self, state: _GuardEnvState) -> str | None:
        while self.pos < len(self.items):
            item = self.items[self.pos]
            if isinstance(item, ShellSegment) and _is_redirect_only_segment(item):
                self.pos += 1
                reason = self._eval_subs(item.substitutions, state)
                if reason is not None:
                    return reason
                continue
            break
        return None

    def _capture_compound_body(self) -> tuple[ShellItem, ...]:
        """Capture one compound or simple command body without executing it."""
        self._skip_newlines()
        start = self.pos
        if self.pos >= len(self.items):
            return ()
        closers = {
            "(": ")",
            "{": "}",
            "if": "fi",
            "while": "done",
            "until": "done",
            "for": "done",
            "case": "esac",
        }
        first_op = self._peek_op()
        if first_op in closers:
            stack: list[str] = [closers[first_op]]
            self.pos += 1
            while self.pos < len(self.items) and stack:
                op = self._peek_op()
                self.pos += 1
                if op is None:
                    continue
                if op == stack[-1]:
                    stack.pop()
                    continue
                if op == ")" and stack[-1] == "esac":
                    continue
                if op in closers:
                    stack.append(closers[op])
            while self.pos < len(self.items):
                nxt = self.items[self.pos]
                if isinstance(nxt, ShellSegment) and _is_redirect_only_segment(nxt):
                    self.pos += 1
                    continue
                break
            return tuple(self.items[start : self.pos])
        self.pos += 1
        return tuple(self.items[start : self.pos])

    def _skip_to_stop(self, stop_ops: frozenset[str]) -> None:
        """Advance `self.pos` past unreachable statements until a matching stop op."""
        compound_openers = {"(", "{", "if", "while", "until", "for", "case"}
        while self.pos < len(self.items):
            op = self._peek_op()
            if op in stop_ops:
                break
            if op in compound_openers:
                self._capture_compound_body()
            else:
                self.pos += 1

    def _skip_pipeline(self) -> None:
        """Skip one unreachable pipeline in an AND/OR chain."""
        self._skip_newlines()
        while self._peek_op() in {"!", "coproc", "time"}:
            self.pos += 1
            self._skip_newlines()
        self._capture_compound_body()
        while self._peek_op() == "|":
            self.pos += 1
            self._skip_newlines()
            self._capture_compound_body()

    def eval_list(
        self, state: _GuardEnvState, stop_ops: frozenset[str] = frozenset()
    ) -> tuple[str | None, _GuardEnvState | None]:
        cur: _GuardEnvState | None = state
        while self.pos < len(self.items):
            while self._peek_op() in {";", "\n"}:
                self.pos += 1
            if self.pos >= len(self.items):
                break
            op = self._peek_op()
            if op in stop_ops:
                break
            if cur is None:
                self._skip_to_stop(stop_ops)
                break
            start_pos = self.pos
            ret_mark = len(self.returned_states)
            reason, out_state = self._eval_and_or(cur)
            if reason is not None:
                return reason, cur
            if self._peek_op() == "&":
                # Background job runs in a subshell; discard its state mutations and returns.
                del self.returned_states[ret_mark:]
                self.pos += 1
            else:
                cur = out_state
                if self._peek_op() in {";", "\n"}:
                    self.pos += 1
            if self.pos == start_pos:
                # Defensive progress guard on unexpected/unmatched operators.
                self.pos += 1
        return None, cur

    def _eval_and_or(self, state: _GuardEnvState) -> tuple[str | None, _GuardEnvState | None]:
        reason, s0 = self._eval_pipeline(state.copy())
        if reason is not None:
            return reason, state
        on_success = s0.copy() if s0 is not None else None
        on_failure = s0.copy() if s0 is not None else None
        while self._peek_op() in {"&&", "||"}:
            op = self._peek_op()
            self.pos += 1
            self._skip_newlines()
            if op == "&&":
                if on_success is None:
                    self._skip_pipeline()
                    continue
                reason, sp = self._eval_pipeline(on_success.copy())
                if reason is not None:
                    return reason, state
                on_success = sp
                on_failure = _join_opt(on_failure, sp)
            else:
                if on_failure is None:
                    self._skip_pipeline()
                    continue
                reason, sp = self._eval_pipeline(on_failure.copy())
                if reason is not None:
                    return reason, state
                on_success = _join_opt(on_success, sp)
                on_failure = sp
        return None, _join_opt(on_success, on_failure)

    def _eval_pipeline(self, state: _GuardEnvState) -> tuple[str | None, _GuardEnvState | None]:
        self._skip_newlines()
        is_coproc = False
        while self._peek_op() in {"!", "coproc", "time"}:
            if self._peek_op() == "coproc":
                is_coproc = True
            self.pos += 1
            self._skip_newlines()

        if is_coproc:
            saved_in_fn = self.in_function
            self.in_function = False
            try:
                reason, _ = self._eval_command(state.copy())
                if reason is not None:
                    return reason, state
                while self._peek_op() == "|":
                    self.pos += 1
                    self._skip_newlines()
                    reason, _ = self._eval_command(state.copy())
                    if reason is not None:
                        return reason, state
            finally:
                self.in_function = saved_in_fn
            return None, state

        ret_mark = len(self.returned_states)
        reason, first_state = self._eval_command(state.copy())
        if reason is not None:
            return reason, state
        if self._peek_op() != "|":
            return None, first_state

        # Multi-stage pipeline: stages run in subshells on bash/sh, so a `return`
        # inside a stage does not return from the enclosing function.
        del self.returned_states[ret_mark:]
        saved_in_fn = self.in_function
        self.in_function = False
        last_state: _GuardEnvState | None = first_state
        try:
            while self._peek_op() == "|":
                self.pos += 1
                self._skip_newlines()
                reason, stage_state = self._eval_command(state.copy())
                if reason is not None:
                    return reason, state
                last_state = stage_state
        finally:
            self.in_function = saved_in_fn
        # Never clear parent state, but keep additions from last stage (zsh / lastpipe).
        return None, (state.join(last_state) if last_state is not None else state)

    def _eval_command(self, state: _GuardEnvState) -> tuple[str | None, _GuardEnvState | None]:
        self._skip_newlines()
        item = self._peek()
        if item is None:
            return None, state

        if isinstance(item, ShellOp):
            op = item.op
            if op == "(":
                self.pos += 1
                entry = state.copy()
                saved_in_fn = self.in_function
                self.in_function = False
                try:
                    reason, _ = self.eval_list(entry.copy(), stop_ops=frozenset({")"}))
                finally:
                    self.in_function = saved_in_fn
                if reason is not None:
                    return reason, state
                if self._peek_op() == ")":
                    self.pos += 1
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, entry

            if op == "{":
                self.pos += 1
                entry = state.copy()
                reason, out = self.eval_list(entry.copy(), stop_ops=frozenset({"}"}))
                if reason is not None:
                    return reason, state
                if self._peek_op() == "}":
                    self.pos += 1
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, out

            if op == "if":
                self.pos += 1
                entry = state.copy()
                cond_state: _GuardEnvState | None = entry.copy()
                branch_exits: list[_GuardEnvState] = []
                saw_else = False
                while self.pos < len(self.items) and cond_state is not None:
                    reason, after_cond = self.eval_list(
                        cond_state, stop_ops=frozenset({"then", "fi"})
                    )
                    if reason is not None:
                        return reason, state
                    if after_cond is None:
                        self._skip_to_stop(frozenset({"fi"}))
                        saw_else = True
                        break
                    if self._peek_op() == "then":
                        self.pos += 1
                        reason, branch_out = self.eval_list(
                            after_cond.copy(), stop_ops=frozenset({"elif", "else", "fi"})
                        )
                        if reason is not None:
                            return reason, state
                        if branch_out is not None:
                            branch_exits.append(branch_out)
                    if self._peek_op() == "elif":
                        self.pos += 1
                        cond_state = after_cond.copy()
                        continue
                    if self._peek_op() == "else":
                        self.pos += 1
                        saw_else = True
                        reason, else_out = self.eval_list(
                            after_cond.copy(), stop_ops=frozenset({"fi"})
                        )
                        if reason is not None:
                            return reason, state
                        if else_out is not None:
                            branch_exits.append(else_out)
                        break
                    if not saw_else:
                        branch_exits.append(after_cond)
                    break
                if self._peek_op() == "fi":
                    self.pos += 1
                out: _GuardEnvState | None = None
                for b in branch_exits:
                    out = b if out is None else out.join(b)
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, out

            if op in {"while", "until"}:
                self.pos += 1
                entry = state.copy()
                cond_start = self.pos
                reason, after_cond = self.eval_list(
                    entry.copy(), stop_ops=frozenset({"do", "done"})
                )
                if reason is not None:
                    return reason, state
                if after_cond is None:
                    self._skip_to_stop(frozenset({"done"}))
                    if self._peek_op() == "done":
                        self.pos += 1
                    redir_reason = self._consume_trailing_redirs(entry)
                    return redir_reason, None
                loop_state = after_cond.copy()
                if self._peek_op() == "do":
                    self.pos += 1
                    body_start = self.pos
                    loop_end = body_start
                    for _ in range(16):
                        self.pos = body_start
                        reason, body_out = self.eval_list(
                            loop_state.copy(), stop_ops=frozenset({"done"})
                        )
                        if reason is not None:
                            return reason, state
                        loop_end = self.pos
                        if body_out is None:
                            break
                        after_body = loop_state.join(body_out)
                        self.pos = cond_start
                        reason, cond_out = self.eval_list(
                            after_body.copy(), stop_ops=frozenset({"do", "done"})
                        )
                        if reason is not None:
                            return reason, state
                        next_state = (
                            after_body.join(cond_out) if cond_out is not None else after_body
                        )
                        if next_state == loop_state:
                            break
                        loop_state = next_state
                    self.pos = loop_end
                if self._peek_op() == "done":
                    self.pos += 1
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, loop_state

            if op == "for":
                self.pos += 1
                entry = state.copy()
                hdr_tokens: list[Token] = []
                while self.pos < len(self.items) and self._peek_op() not in {"do", "done"}:
                    hdr = self.items[self.pos]
                    self.pos += 1
                    if isinstance(hdr, ShellSegment):
                        reason = self._eval_subs(hdr.substitutions, entry)
                        if reason is not None:
                            return reason, state
                        hdr_tokens.extend(t for t in hdr.tokens if not t.is_redir)
                loop_var = hdr_tokens[0].text if hdr_tokens else ""
                has_in = len(hdr_tokens) >= 2 and hdr_tokens[1].text == "in"
                word_tokens = hdr_tokens[2:] if has_in else []

                def apply_for_var(base_state: _GuardEnvState) -> _GuardEnvState:
                    if loop_var not in MIGRATE_CONSENT_ENV_VARS:
                        return base_state.copy()
                    if not has_in:
                        s = base_state.copy()
                        _apply_var_assignment(s, loop_var, "1")
                        return s
                    if not word_tokens:
                        return base_state.copy()
                    acc: _GuardEnvState | None = None
                    for wt in word_tokens:
                        s = base_state.copy()
                        _apply_var_assignment(s, loop_var, wt.text)
                        acc = s if acc is None else acc.join(s)
                    return acc if acc is not None else base_state.copy()

                out = entry.copy()
                if self._peek_op() == "do":
                    self.pos += 1
                    body_start = self.pos
                    body_end = body_start
                    if has_in and not word_tokens:
                        ret_mark = len(self.returned_states)
                        reason, _ = self.eval_list(
                            entry.copy(), stop_ops=frozenset({"done"})
                        )
                        del self.returned_states[ret_mark:]
                        if reason is not None:
                            return reason, state
                        body_end = self.pos
                    else:
                        loop_state = apply_for_var(entry)
                        fell_through = False
                        for _ in range(16):
                            self.pos = body_start
                            reason, body_out = self.eval_list(
                                loop_state.copy(), stop_ops=frozenset({"done"})
                            )
                            if reason is not None:
                                return reason, state
                            body_end = self.pos
                            if body_out is None:
                                break
                            fell_through = True
                            next_iter = apply_for_var(body_out)
                            next_state = loop_state.join(body_out).join(next_iter)
                            if next_state == loop_state:
                                break
                            loop_state = next_state
                        out = entry.join(loop_state) if fell_through else entry.copy()
                    self.pos = body_end
                if self._peek_op() == "done":
                    self.pos += 1
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, out

            if op == "case":
                self.pos += 1
                entry = state.copy()
                out = entry.copy()
                if self.pos < len(self.items) and isinstance(self.items[self.pos], ShellSegment):
                    hdr_seg = self.items[self.pos]
                    self.pos += 1
                    reason = self._eval_subs(hdr_seg.substitutions, entry)
                    if reason is not None:
                        return reason, state
                while self.pos < len(self.items) and self._peek_op() != "esac":
                    while self.pos < len(self.items) and self._peek_op() not in {")", "esac"}:
                        pat = self.items[self.pos]
                        self.pos += 1
                        if isinstance(pat, ShellSegment):
                            reason = self._eval_subs(pat.substitutions, entry)
                            if reason is not None:
                                return reason, state
                    if self._peek_op() == ")":
                        self.pos += 1
                        reason, arm_out = self.eval_list(
                            entry.copy(), stop_ops=frozenset({";;", "esac"})
                        )
                        if reason is not None:
                            return reason, state
                        if arm_out is not None:
                            out = out.join(arm_out)
                        if self._peek_op() == ";;":
                            self.pos += 1
                    else:
                        break
                if self._peek_op() == "esac":
                    self.pos += 1
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, out

            # Unexpected/unmatched operator in command position: do not stall.
            return None, state

        # Simple command segment (or POSIX/Bash function definition).
        seg = item
        self.pos += 1
        if (
            len(seg.tokens) == 1
            and not seg.substitutions
            and not seg.tokens[0].is_redir
            and self.pos + 1 < len(self.items)
            and self.items[self.pos] == ShellOp("(")
            and self.items[self.pos + 1] == ShellOp(")")
        ):
            fn_name = seg.tokens[0].text
            self.pos += 2
            body = self._capture_compound_body()
            state.functions[fn_name] = frozenset({body})
            return None, state

        if (
            len(seg.tokens) == 2
            and not seg.tokens[0].quoted
            and seg.tokens[0].text == "function"
            and not seg.substitutions
        ):
            fn_name = seg.tokens[1].text
            if (
                self.pos + 1 < len(self.items)
                and self.items[self.pos] == ShellOp("(")
                and self.items[self.pos + 1] == ShellOp(")")
            ):
                self.pos += 2
            body = self._capture_compound_body()
            state.functions[fn_name] = frozenset({body})
            return None, state

        # Assignment-only command: apply assignments left-to-right, evaluating each
        # assignment's substitutions against the state produced by earlier ones.
        if seg.tokens and _is_assignment_only_segment(seg.tokens):
            redir_subs: list[str] = []
            k = 0
            while k < len(seg.tokens):
                tok = seg.tokens[k]
                if tok.is_redir:
                    if k + 1 < len(seg.tokens):
                        redir_subs.extend(seg.tokens[k + 1].substitutions)
                    k += 2
                    continue
                reason = self._eval_subs(tok.substitutions, state)
                if reason is not None:
                    return reason, state
                m = SHELL_ASSIGN_RE.match(tok.text)
                if m:
                    _apply_var_assignment(
                        state, m.group(1), m.group(3), append=(m.group(2) == "+=")
                    )
                k += 1
            all_redir_subs = tuple(redir_subs) + seg.heredoc_substitutions
            reason = self._eval_subs(all_redir_subs, state)
            if reason is not None:
                return reason, state
            return None, state

        reason = self._eval_subs(seg.substitutions, state)
        if reason is not None:
            return reason, state

        if seg.tokens:
            reason, did_return = _segment_guard_reason(
                list(seg.tokens),
                state,
                depth=self.depth,
                call_stack=self.call_stack,
                in_function=self.in_function,
            )
            if reason is not None:
                return reason, state
            if did_return:
                self.returned_states.append(state.copy())
                return None, None
        return None, state


def _eval_command_string(
    command: str,
    initial_state: _GuardEnvState,
    depth: int = 0,
    call_stack: frozenset[str] = frozenset(),
) -> str | None:
    if not command or not command.strip():
        return None
    items = _normalize_shell_items(tokenize_shell_units(command))
    evaluator = _GuardFlowEvaluator(items, depth=depth, call_stack=call_stack)
    reason, _ = evaluator.eval_list(initial_state)
    return reason


def guard_block_reason(
    command: str,
    depth: int = 0,
    inherited_migrate_vars: frozenset[str] = frozenset(),
    initial_allexport: bool = False,
    inherited_functions: dict[str, frozenset[tuple[ShellItem, ...]]] | None = None,
) -> str | None:
    if not command or not command.strip():
        return None
    funcs = dict(inherited_functions) if inherited_functions else {}
    state = _GuardEnvState(
        exported_migrate_vars=set(inherited_migrate_vars),
        shell_migrate_vars=set(inherited_migrate_vars),
        marked_for_export=set(inherited_migrate_vars),
        allexport=initial_allexport,
        functions=funcs,
        exported_functions=set(funcs.keys()),
    )
    return _eval_command_string(command, state, depth=depth)


def contains_interactive_bd_edit(command: str, depth: int = 0) -> bool:
    return guard_block_reason(command, depth=depth) == BD_EDIT_BLOCK_MESSAGE


def _extract_tool_and_command(event: dict[str, Any], agent: str) -> tuple[str, str]:
    if agent == "antigravity":
        tool_call = event.get("toolCall")
        if isinstance(tool_call, dict):
            tool_name = str(tool_call.get("name") or "")
            args = tool_call.get("args")
            if isinstance(args, dict):
                cmd = args.get("CommandLine") or args.get("command") or ""
                return tool_name, str(cmd) if isinstance(cmd, str) else ""
            return tool_name, ""
    tool_name = str(event.get("tool_name") or "")
    tool_input = event.get("tool_input")
    if isinstance(tool_input, dict):
        cmd = tool_input.get("command") or tool_input.get("CommandLine") or ""
        return tool_name, str(cmd) if isinstance(cmd, str) else ""
    return tool_name, ""


def cmd_guard(agent: str) -> int:
    event = read_event_json()
    tool_name, command = _extract_tool_and_command(event, agent)

    if tool_name and tool_name not in SHELL_TOOL_NAMES:
        return 0

    reason = guard_block_reason(command)
    if reason is not None:
        if agent == "antigravity":
            _emit_json({"decision": "deny", "reason": reason})
            return 0
        sys.stderr.write(reason + "\n")
        sys.stderr.flush()
        return 2

    # Emit nothing on allow: Antigravity treats `{"decision": "allow"}` as an
    # explicit auto-approval override, whereas empty stdout preserves normal
    # permission checks.
    return 0


# ---------------------------------------------------------------------------
# Subcommand: sync (Stop / SessionEnd)
# ---------------------------------------------------------------------------


def _sync_one_store(
    bd_path: str,
    store: StoreTarget,
    agent: str,
    event_name: str,
    env: dict[str, str],
    deadline: float,
    lock_cap: float,
    commit_cap: float,
    push_cap: float,
) -> list[str]:
    warnings: list[str] = []
    lock_timeout = _bounded_timeout(lock_cap, deadline)
    if lock_timeout <= 0.05:
        return [
            f"beads: sync time budget exhausted before locking {store.beads_dir}; "
            "run 'bd dolt commit' (and 'bd dolt push' if configured) manually."
        ]

    try:
        with lock_store(store.beads_dir, timeout_s=lock_timeout) as lock_fd:
            commit_timeout = _bounded_timeout(commit_cap, deadline)
            if commit_timeout <= 0.05:
                warnings.append(
                    f"beads: sync time budget exhausted before 'bd dolt commit' in {store.run_dir}; "
                    "run 'bd dolt commit' manually."
                )
                return warnings

            commit_msg = f"bd: sync via {agent} {event_name}"
            try:
                commit_res = subprocess.run(
                    [bd_path, "dolt", "commit", "--sandbox", "-m", commit_msg],
                    cwd=str(store.run_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=commit_timeout,
                    pass_fds=(lock_fd,),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                warnings.append(
                    f"beads: 'bd dolt commit' timed out after {commit_timeout:g}s in {store.run_dir}; "
                    "run 'bd dolt commit' manually."
                )
                return warnings
            except OSError as exc:
                warnings.append(f"beads: 'bd dolt commit' failed to start in {store.run_dir}: {exc}")
                return warnings

            combined_commit = (commit_res.stdout + "\n" + commit_res.stderr).strip()
            if commit_res.returncode != 0 and "nothing to commit" not in combined_commit.lower():
                warnings.append(
                    f"beads: 'bd dolt commit' failed in {store.run_dir} (exit {commit_res.returncode}): "
                    f"{combined_commit}"
                )
                return warnings

            remote, push_probe_err = resolve_push_remote(
                bd_path, store.run_dir, env, deadline, pass_fds=(lock_fd,)
            )
            if push_probe_err:
                warnings.append(push_probe_err)
                return warnings
            if not remote:
                return warnings

            push_timeout = _bounded_timeout(push_cap, deadline)
            if push_timeout <= 0.05:
                warnings.append(
                    f"beads: sync time budget exhausted before 'bd dolt push --remote {remote}' "
                    f"in {store.run_dir}; commits are local and NOT on the remote."
                )
                return warnings

            push_env = dict(env)
            push_env["BD_NO_REMOTE_ADOPT"] = "1"
            try:
                push_res = subprocess.run(
                    [bd_path, "dolt", "push", "--remote", remote, "--no-adopt"],
                    cwd=str(store.run_dir),
                    env=push_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=push_timeout,
                    pass_fds=(lock_fd,),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                warnings.append(
                    f"beads: 'bd dolt push --remote {remote}' timed out after {push_timeout:g}s "
                    f"in {store.run_dir}; commits are local and NOT on the remote."
                )
                return warnings
            except OSError as exc:
                warnings.append(f"beads: 'bd dolt push' failed to start in {store.run_dir}: {exc}")
                return warnings

            if push_res.returncode != 0:
                detail = (push_res.stdout + "\n" + push_res.stderr).strip()
                warnings.append(
                    f"beads: 'bd dolt push --remote {remote}' failed in {store.run_dir} "
                    f"(exit {push_res.returncode}); commits are local and NOT on the remote: {detail}"
                )
    except LockTimeoutError as exc:
        warnings.append(
            f"beads: {exc}; run 'bd dolt commit' (and 'bd dolt push' if configured) manually."
        )
    except OSError as exc:
        warnings.append(f"beads: could not lock {store.beads_dir}: {exc}")

    return warnings


def cmd_sync(agent: str) -> int:
    event = read_event_json()
    bd_path = resolve_bd()
    warnings: list[str] = []

    event_name = str(
        event.get("hookEventName") or event.get("hook_event_name") or "Stop"
    ).strip() or "Stop"

    # Defense-in-depth: if legacy PostToolUse wiring invokes this script, do not
    # run full commits/pushes on every tool call.
    if event_name == "PostToolUse":
        sys.stderr.write(
            "beads: beads-sync.sh was invoked on legacy PostToolUse; "
            "run 'install.sh --wire' to migrate to Stop/SessionEnd.\n"
        )
        sys.stderr.flush()
        if agent == "antigravity":
            _emit_json({})
        return 0

    if bd_path:
        total_budget = _env_float("BEADS_HOOK_TOTAL_TIMEOUT", DEFAULT_SYNC_TOTAL_TIMEOUT_S)
        deadline = time.monotonic() + total_budget
        env = clean_subprocess_env()
        dirs = extract_workspace_dirs(event, agent)
        stores, discovery_warnings = discover_unique_stores(bd_path, dirs, env, deadline)
        warnings.extend(discovery_warnings)

        lock_cap = _env_float("BEADS_HOOK_LOCK_TIMEOUT", DEFAULT_LOCK_TIMEOUT_S)
        commit_cap = _env_float("BEADS_HOOK_COMMIT_TIMEOUT", DEFAULT_COMMIT_TIMEOUT_S)
        push_cap = _env_float("BEADS_HOOK_PUSH_TIMEOUT", DEFAULT_PUSH_TIMEOUT_S)

        for idx, store in enumerate(stores):
            if _remaining(deadline) <= 0.1:
                skipped = ", ".join(str(s.run_dir) for s in stores[idx:])
                warnings.append(
                    f"beads: sync time budget exhausted before remaining store(s): {skipped}"
                )
                break
            warnings.extend(
                _sync_one_store(
                    bd_path=bd_path,
                    store=store,
                    agent=agent,
                    event_name=event_name,
                    env=env,
                    deadline=deadline,
                    lock_cap=lock_cap,
                    commit_cap=commit_cap,
                    push_cap=push_cap,
                )
            )

    if warnings:
        sys.stderr.write("\n".join(warnings) + "\n")
        sys.stderr.flush()

    if agent == "antigravity":
        _emit_json({"decision": ""})
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="beads_hook.py")
    parser.add_argument("action", choices=("prime", "guard", "sync"))
    parser.add_argument(
        "--agent",
        choices=("auggie", "antigravity"),
        default="auggie",
        help="Target host agent contract (default: auggie)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.action == "prime":
        return cmd_prime(args.agent)
    if args.action == "guard":
        return cmd_guard(args.agent)
    if args.action == "sync":
        return cmd_sync(args.agent)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # Defensive: hooks must not wedge the session.
        sys.stderr.write(f"beads: unexpected hook error: {exc}\n")
        sys.stderr.flush()
        raise SystemExit(0)
