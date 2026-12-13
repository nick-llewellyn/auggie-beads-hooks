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
    "--format",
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
    "env": {"-u", "-C", "-S", "-P", "-a"},
    "exec": {"-a"},
    "nice": {"-n"},
    "sudo": {"-u", "-g", "-C", "-D", "-R", "-a", "-c", "-h", "-p", "-r", "-t", "-T", "-U"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
}
SUDO_SHORT_VAL_FLAGS = frozenset(
    {"C", "D", "R", "T", "U", "a", "c", "g", "h", "p", "r", "t", "u"}
)
SUDO_LONG_VAL_FLAGS = frozenset(
    {
        "--chdir",
        "--chroot",
        "--close-from",
        "--command-timeout",
        "--group",
        "--host",
        "--login-class",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
        "--user",
    }
)
READ_SHORT_VAL_FLAGS = frozenset({"N", "a", "d", "i", "n", "p", "t", "u"})
WRAPPER_COMMANDS = {"env", "command", "exec", "nohup", "time", "nice", "sudo", "timeout"}
SHELL_COMMANDS = {"sh", "bash", "zsh", "dash"}
CONTROL_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "coproc"}

SHELL_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$", re.DOTALL)
SHELL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
POS_PARAM_RE = re.compile(r"\$(?:\{([0-9]+|[@*])\}|([0-9]|[@*]))")
VAR_REF_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
PARAM_OR_VAR_RE = re.compile(
    r"\$(?:\{([0-9]+|[@*]|[A-Za-z_][A-Za-z0-9_]*)\}|([0-9]|[@*]|[A-Za-z_][A-Za-z0-9_]*))"
)

MAX_GUARD_DEPTH = 16
MAX_RECURSIVE_CALLS = 32
MAX_GUARD_STEPS = 2000
MAX_GUARD_ARGS_COUNT = 256
MAX_GUARD_ARGS_CHARS = 16384
MAX_GUARD_TEXT_CHARS = 65536
MAX_VAR_VARIANTS = 8
MAX_POS_VARIANTS = 16
MAX_TRACKED_VARS = 64
MAX_EXPAND_COMBINATIONS = 16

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

BD_GUARD_LIMIT_BLOCK_MESSAGE = (
    "beads: command nesting exceeded guard analysis limits and could not be verified safe "
    "against 'bd edit' or unconsented schema migrations. Simplify the command or ask the "
    "operator to run it manually."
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


class _GuardLimitExceeded(Exception):
    """Raised when guard analysis exceeds step, depth, or size limits."""


@dataclass
class _GuardBudget:
    remaining_steps: int = MAX_GUARD_STEPS

    def step(self, cost: int = 1) -> None:
        self.remaining_steps -= cost
        if self.remaining_steps < 0:
            raise _GuardLimitExceeded()


def _check_pos_args_bounds(args: tuple[str, ...]) -> None:
    if len(args) > MAX_GUARD_ARGS_COUNT:
        raise _GuardLimitExceeded()
    total = 0
    for a in args:
        if len(a) > MAX_GUARD_ARGS_CHARS:
            raise _GuardLimitExceeded()
        total += len(a)
        if total > MAX_GUARD_ARGS_CHARS:
            raise _GuardLimitExceeded()


def _join_var_value_sets(
    a: frozenset[str | None], b: frozenset[str | None]
) -> frozenset[str | None]:
    merged = a | b
    if len(merged) > MAX_VAR_VARIANTS:
        return frozenset({None})
    return merged


def _merge_var_maps(
    a: dict[str, frozenset[str | None]],
    b: dict[str, frozenset[str | None]],
    default_missing: frozenset[str | None] | None = frozenset({None}),
) -> dict[str, frozenset[str | None]]:
    merged: dict[str, frozenset[str | None]] = {}
    for vname in a.keys() | b.keys():
        if vname in a and vname in b:
            merged[vname] = _join_var_value_sets(a[vname], b[vname])
        elif default_missing is not None:
            present = a[vname] if vname in a else b[vname]
            merged[vname] = _join_var_value_sets(present, default_missing)
        else:
            merged[vname] = a[vname] if vname in a else b[vname]
    if len(merged) > MAX_TRACKED_VARS:
        kept: dict[str, frozenset[str | None]] = {}
        for k in sorted(merged):
            if k in MIGRATE_CONSENT_ENV_VARS or len(kept) < MAX_TRACKED_VARS:
                kept[k] = merged[k]
        merged = kept
    return merged


@dataclass
class _GuardEnvState:
    exported_migrate_vars: set[str]
    shell_migrate_vars: set[str]
    marked_for_export: set[str]
    may_readonly_vars: set[str] = field(default_factory=set)
    must_readonly_vars: set[str] = field(default_factory=set)
    allexport: bool = False
    functions: dict[str, frozenset[tuple[ShellItem, ...]]] = field(default_factory=dict)
    exported_functions: set[str] = field(default_factory=set)
    may_readonly_funcs: set[str] = field(default_factory=set)
    must_readonly_funcs: set[str] = field(default_factory=set)
    may_local_vars: set[str] = field(default_factory=set)
    must_local_vars: set[str] = field(default_factory=set)
    # Snapshot of enclosing frame bindings on function entry (for Bash 5.x local-unset).
    frame_entry_exported_vars: set[str] = field(default_factory=set)
    frame_entry_shell_vars: set[str] = field(default_factory=set)
    frame_entry_marked_vars: set[str] = field(default_factory=set)
    frame_entry_var_values: dict[str, frozenset[str | None]] = field(default_factory=dict)
    # Explicit `declare -g` / `typeset -g` global updates inside a function frame.
    global_exported_vars: set[str] = field(default_factory=set)
    global_shell_vars: set[str] = field(default_factory=set)
    global_marked_vars: set[str] = field(default_factory=set)
    global_may_readonly_vars: set[str] = field(default_factory=set)
    global_var_values: dict[str, frozenset[str | None]] = field(default_factory=dict)
    # Positional parameters (`$1`..`$N`, `$@`, `$*`) and `$0` in the current frame.
    positional_arg_sets: frozenset[tuple[str, ...]] = field(
        default_factory=lambda: frozenset({()})
    )
    arg0: str | None = None
    # Statically known scalar variable values (`None` denotes an unknown/dynamic value).
    var_values: dict[str, frozenset[str | None]] = field(default_factory=dict)

    def copy(self) -> _GuardEnvState:
        return _GuardEnvState(
            exported_migrate_vars=set(self.exported_migrate_vars),
            shell_migrate_vars=set(self.shell_migrate_vars),
            marked_for_export=set(self.marked_for_export),
            may_readonly_vars=set(self.may_readonly_vars),
            must_readonly_vars=set(self.must_readonly_vars),
            allexport=self.allexport,
            functions=dict(self.functions),
            exported_functions=set(self.exported_functions),
            may_readonly_funcs=set(self.may_readonly_funcs),
            must_readonly_funcs=set(self.must_readonly_funcs),
            may_local_vars=set(self.may_local_vars),
            must_local_vars=set(self.must_local_vars),
            frame_entry_exported_vars=set(self.frame_entry_exported_vars),
            frame_entry_shell_vars=set(self.frame_entry_shell_vars),
            frame_entry_marked_vars=set(self.frame_entry_marked_vars),
            frame_entry_var_values=dict(self.frame_entry_var_values),
            global_exported_vars=set(self.global_exported_vars),
            global_shell_vars=set(self.global_shell_vars),
            global_marked_vars=set(self.global_marked_vars),
            global_may_readonly_vars=set(self.global_may_readonly_vars),
            global_var_values=dict(self.global_var_values),
            positional_arg_sets=self.positional_arg_sets,
            arg0=self.arg0,
            var_values=dict(self.var_values),
        )

    def copy_from(self, other: _GuardEnvState) -> None:
        self.exported_migrate_vars = set(other.exported_migrate_vars)
        self.shell_migrate_vars = set(other.shell_migrate_vars)
        self.marked_for_export = set(other.marked_for_export)
        self.may_readonly_vars = set(other.may_readonly_vars)
        self.must_readonly_vars = set(other.must_readonly_vars)
        self.allexport = other.allexport
        self.functions = dict(other.functions)
        self.exported_functions = set(other.exported_functions)
        self.may_readonly_funcs = set(other.may_readonly_funcs)
        self.must_readonly_funcs = set(other.must_readonly_funcs)
        self.may_local_vars = set(other.may_local_vars)
        self.must_local_vars = set(other.must_local_vars)
        self.frame_entry_exported_vars = set(other.frame_entry_exported_vars)
        self.frame_entry_shell_vars = set(other.frame_entry_shell_vars)
        self.frame_entry_marked_vars = set(other.frame_entry_marked_vars)
        self.frame_entry_var_values = dict(other.frame_entry_var_values)
        self.global_exported_vars = set(other.global_exported_vars)
        self.global_shell_vars = set(other.global_shell_vars)
        self.global_marked_vars = set(other.global_marked_vars)
        self.global_may_readonly_vars = set(other.global_may_readonly_vars)
        self.global_var_values = dict(other.global_var_values)
        self.positional_arg_sets = other.positional_arg_sets
        self.arg0 = other.arg0
        self.var_values = dict(other.var_values)

    def join(self, other: _GuardEnvState) -> _GuardEnvState:
        merged_funcs: dict[str, frozenset[tuple[ShellItem, ...]]] = {}
        for fname in self.functions.keys() | other.functions.keys():
            a = self.functions.get(fname, frozenset({()}))
            b = other.functions.get(fname, frozenset({()}))
            merged_funcs[fname] = a | b
        merged_pos = self.positional_arg_sets | other.positional_arg_sets
        if len(merged_pos) > MAX_POS_VARIANTS:
            raise _GuardLimitExceeded()
        return _GuardEnvState(
            exported_migrate_vars=self.exported_migrate_vars | other.exported_migrate_vars,
            shell_migrate_vars=self.shell_migrate_vars | other.shell_migrate_vars,
            marked_for_export=self.marked_for_export | other.marked_for_export,
            may_readonly_vars=self.may_readonly_vars | other.may_readonly_vars,
            must_readonly_vars=self.must_readonly_vars & other.must_readonly_vars,
            allexport=self.allexport or other.allexport,
            functions=merged_funcs,
            exported_functions=self.exported_functions | other.exported_functions,
            may_readonly_funcs=self.may_readonly_funcs | other.may_readonly_funcs,
            must_readonly_funcs=self.must_readonly_funcs & other.must_readonly_funcs,
            may_local_vars=self.may_local_vars | other.may_local_vars,
            must_local_vars=self.must_local_vars & other.must_local_vars,
            frame_entry_exported_vars=(
                self.frame_entry_exported_vars | other.frame_entry_exported_vars
            ),
            frame_entry_shell_vars=self.frame_entry_shell_vars | other.frame_entry_shell_vars,
            frame_entry_marked_vars=self.frame_entry_marked_vars | other.frame_entry_marked_vars,
            frame_entry_var_values=_merge_var_maps(
                self.frame_entry_var_values, other.frame_entry_var_values
            ),
            global_exported_vars=self.global_exported_vars | other.global_exported_vars,
            global_shell_vars=self.global_shell_vars | other.global_shell_vars,
            global_marked_vars=self.global_marked_vars | other.global_marked_vars,
            global_may_readonly_vars=(
                self.global_may_readonly_vars | other.global_may_readonly_vars
            ),
            global_var_values=_merge_var_maps(
                self.global_var_values, other.global_var_values, default_missing=None
            ),
            positional_arg_sets=merged_pos,
            arg0=self.arg0 if self.arg0 is not None else other.arg0,
            var_values=_merge_var_maps(self.var_values, other.var_values),
        )

    def signature(self) -> tuple[Any, ...]:
        return (
            frozenset(self.exported_migrate_vars),
            frozenset(self.shell_migrate_vars),
            frozenset(self.marked_for_export),
            frozenset(self.may_readonly_vars),
            frozenset(self.must_readonly_vars),
            self.allexport,
            frozenset(self.functions.items()),
            frozenset(self.exported_functions),
            frozenset(self.may_readonly_funcs),
            frozenset(self.must_readonly_funcs),
            frozenset(self.frame_entry_exported_vars),
            self.positional_arg_sets,
            self.arg0,
            frozenset(self.var_values.items()),
        )


def _expand_tokens_concrete(
    tokens: list[Token],
    pos_args: tuple[str, ...],
    arg0: str | None,
    var_env: dict[str, str | None],
) -> list[Token]:
    """Expand positional params (`$0`, `$1`..`$N`, `$@`, `$*`) and known scalar vars."""
    if not tokens:
        return tokens
    expanded: list[Token] = []
    total_chars = 0
    prev_is_redir = False

    def _emit(t: Token) -> None:
        nonlocal total_chars
        if len(t.text) > MAX_GUARD_ARGS_CHARS:
            raise _GuardLimitExceeded()
        total_chars += len(t.text)
        if len(expanded) >= MAX_GUARD_ARGS_COUNT or total_chars > MAX_GUARD_TEXT_CHARS:
            raise _GuardLimitExceeded()
        expanded.append(t)

    for tok in tokens:
        if tok.is_redir:
            expanded.append(tok)
            prev_is_redir = True
            continue
        is_redir_target = prev_is_redir
        prev_is_redir = False
        if tok.single_quoted_dollar or "$" not in tok.text:
            _emit(tok)
            continue
        no_split = tok.quoted or tok.assign_prefix_unquoted or is_redir_target
        if tok.text in {"$@", "${@}"}:
            if tok.assign_prefix_unquoted or is_redir_target:
                _emit(
                    Token(
                        " ".join(pos_args),
                        quoted=tok.quoted,
                        assign_prefix_unquoted=tok.assign_prefix_unquoted,
                        substitutions=tok.substitutions,
                    )
                )
            elif tok.quoted:
                for arg in pos_args:
                    _emit(Token(arg, quoted=True))
            else:
                for arg in pos_args:
                    for part in arg.split():
                        _emit(Token(part, quoted=False))
            continue
        if tok.text in {"$*", "${*}"}:
            if no_split:
                _emit(
                    Token(
                        " ".join(pos_args),
                        quoted=tok.quoted,
                        assign_prefix_unquoted=tok.assign_prefix_unquoted,
                        substitutions=tok.substitutions,
                    )
                )
            else:
                for arg in pos_args:
                    for part in arg.split():
                        _emit(Token(part, quoted=False))
            continue

        if PARAM_OR_VAR_RE.search(tok.text):
            changed = False

            def _sub(match: re.Match[str]) -> str:
                nonlocal changed
                key = match.group(1) or match.group(2)
                if key in {"@", "*"}:
                    changed = True
                    return " ".join(pos_args)
                if key.isdigit():
                    num = int(key)
                    if num == 0:
                        if arg0 is not None:
                            changed = True
                            return arg0
                        return match.group(0)
                    changed = True
                    return pos_args[num - 1] if 1 <= num <= len(pos_args) else ""
                if key in var_env:
                    val = var_env[key]
                    if val is not None:
                        changed = True
                        return val
                return match.group(0)

            new_text = PARAM_OR_VAR_RE.sub(_sub, tok.text)
            if len(new_text) > MAX_GUARD_ARGS_CHARS:
                raise _GuardLimitExceeded()
            if changed and not no_split:
                parts = new_text.split()
                for pi, part in enumerate(parts):
                    _emit(
                        Token(
                            part,
                            quoted=False,
                            substitutions=tok.substitutions if pi == 0 else (),
                        )
                    )
                continue
            _emit(
                Token(
                    new_text,
                    quoted=tok.quoted,
                    is_redir=tok.is_redir,
                    assign_prefix_unquoted=tok.assign_prefix_unquoted,
                    single_quoted_dollar=tok.single_quoted_dollar,
                    substitutions=tok.substitutions,
                )
            )
            continue
        _emit(tok)
    return expanded


def _expand_token_variants(
    tokens: list[Token], state: _GuardEnvState, budget: _GuardBudget
) -> list[list[Token]]:
    """Expand positional parameters and tracked scalar variables across branch variants."""
    if not tokens:
        return [[]]
    needs_pos = False
    ref_vars: list[str] = []
    seen_vars: set[str] = set()
    has_dollar = False
    for tok in tokens:
        if tok.is_redir or tok.single_quoted_dollar or "$" not in tok.text:
            continue
        has_dollar = True
        if not needs_pos and POS_PARAM_RE.search(tok.text):
            needs_pos = True
        for m in VAR_REF_RE.finditer(tok.text):
            vname = m.group(1) or m.group(2)
            if vname in state.var_values and vname not in seen_vars:
                seen_vars.add(vname)
                ref_vars.append(vname)
    if not has_dollar:
        return [list(tokens)]

    pos_choices: list[tuple[str, ...]] = (
        sorted(state.positional_arg_sets) if needs_pos else [()]
    )
    var_envs: list[dict[str, str | None]] = [{}]
    for vname in ref_vars:
        vals = sorted(
            state.var_values[vname], key=lambda v: (v is None, v or "")
        )
        next_envs: list[dict[str, str | None]] = []
        for env in var_envs:
            for val in vals:
                if len(next_envs) >= MAX_EXPAND_COMBINATIONS:
                    raise _GuardLimitExceeded()
                copy_env = dict(env)
                copy_env[vname] = val
                next_envs.append(copy_env)
        var_envs = next_envs

    if len(pos_choices) * len(var_envs) > MAX_EXPAND_COMBINATIONS:
        raise _GuardLimitExceeded()

    variants: list[list[Token]] = []
    seen_tuples: set[tuple[Token, ...]] = set()
    for pargs in pos_choices:
        for venv in var_envs:
            budget.step()
            exp = _expand_tokens_concrete(tokens, pargs, state.arg0, venv)
            key = tuple(exp)
            if key not in seen_tuples:
                seen_tuples.add(key)
                variants.append(exp)
    return variants


def _parse_redir_op(redir_text: str) -> tuple[int | None, str]:
    i = 0
    while i < len(redir_text) and redir_text[i].isdigit():
        i += 1
    fd = int(redir_text[:i]) if i > 0 else None
    return fd, redir_text[i:]


def _resolve_effective_stdin(
    tokens: list[Token],
    heredoc_bodies: tuple[str, ...],
    piped_stdin: str | None,
    target_fd: int = 0,
) -> tuple[str | None, bool]:
    """Resolve effective stdin text for `target_fd` in redirection order.

    Returns `(content_or_None, is_known_empty_devnull)` so callers can
    distinguish `< /dev/null` (known empty) from `< somefile` (unknown).
    """
    eff_stdin: str | None = piped_stdin if target_fd == 0 else None
    is_devnull = False
    hd_idx = 0
    k = 0
    while k < len(tokens):
        tok = tokens[k]
        if not tok.is_redir:
            k += 1
            continue
        fd, op = _parse_redir_op(tok.text)
        target = tokens[k + 1].text if k + 1 < len(tokens) else ""
        if op in {"<<", "<<-"}:
            body = heredoc_bodies[hd_idx] if hd_idx < len(heredoc_bodies) else ""
            hd_idx += 1
            if (0 if fd is None else fd) == target_fd:
                eff_stdin = body
                is_devnull = False
        elif op == "<<<":
            if (0 if fd is None else fd) == target_fd:
                eff_stdin = target
                is_devnull = False
        elif op in {"<", "<&", "<>"}:
            if (0 if fd is None else fd) == target_fd:
                if op == "<&" and target == str(target_fd):
                    pass
                else:
                    eff_stdin = None
                    is_devnull = op == "<" and target == "/dev/null"
        k += 2
    return eff_stdin, is_devnull


def _stdout_reaches_pipe(tokens: list[Token], include_stderr: bool = False) -> bool:
    """Return True if fd 1 still reaches the downstream pipe after redirections."""
    fd1_to_pipe = True
    fd2_to_pipe = include_stderr
    k = 0
    while k < len(tokens):
        tok = tokens[k]
        if not tok.is_redir:
            k += 1
            continue
        fd, op = _parse_redir_op(tok.text)
        target = tokens[k + 1].text if k + 1 < len(tokens) else ""
        if op in {">", ">>", ">|"}:
            tfd = 1 if fd is None else fd
            if tfd == 1:
                fd1_to_pipe = False
            elif tfd == 2:
                fd2_to_pipe = False
        elif op in {"&>", "&>>"}:
            fd1_to_pipe = False
            fd2_to_pipe = False
        elif op == ">&":
            tfd = 1 if fd is None else fd
            if tfd == 1:
                if target == "1":
                    pass
                elif target == "2":
                    fd1_to_pipe = fd2_to_pipe
                else:
                    fd1_to_pipe = False
            elif tfd == 2:
                if target == "2":
                    pass
                elif target == "1":
                    fd2_to_pipe = fd1_to_pipe
                else:
                    fd2_to_pipe = False
        k += 2
    return fd1_to_pipe


def _unescape_printf_text(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    escapes = {"n": "\n", "t": "\t", "r": "\r", "f": "\f", "v": "\v", "\\": "\\"}
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in escapes:
            out.append(escapes[text[i + 1]])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _format_printf(fmt: str, rest: list[str]) -> str | None:
    """Evaluate a simple static `printf` format string (`%s`, `%b`, `%%`, escapes)."""
    # Validate format specifiers and count consumed operands per pass.
    pieces: list[tuple[str, str]] = []  # ("lit", text) | ("s", "") | ("b", "")
    buf: list[str] = []
    i = 0
    n = len(fmt)
    consumes = 0
    escapes = {"n": "\n", "t": "\t", "r": "\r", "f": "\f", "v": "\v", "\\": "\\"}
    while i < n:
        ch = fmt[i]
        if ch == "\\" and i + 1 < n and fmt[i + 1] in escapes:
            buf.append(escapes[fmt[i + 1]])
            i += 2
            continue
        if ch == "%":
            if i + 1 >= n:
                return None
            nxt = fmt[i + 1]
            if nxt == "%":
                buf.append("%")
                i += 2
                continue
            if nxt in {"s", "b"}:
                if buf:
                    pieces.append(("lit", "".join(buf)))
                    buf.clear()
                pieces.append((nxt, ""))
                consumes += 1
                i += 2
                continue
            return None
        buf.append(ch)
        i += 1
    if buf:
        pieces.append(("lit", "".join(buf)))

    out: list[str] = []
    total_len = 0
    ri = 0
    while True:
        for kind, lit in pieces:
            if kind == "lit":
                chunk = lit
            else:
                raw_arg = rest[ri] if ri < len(rest) else ""
                ri += 1
                chunk = _unescape_printf_text(raw_arg) if kind == "b" else raw_arg
            total_len += len(chunk)
            if total_len > MAX_GUARD_TEXT_CHARS:
                raise _GuardLimitExceeded()
            out.append(chunk)
        if consumes == 0 or ri >= len(rest):
            break
    return "".join(out)


def _extract_static_stdout(
    item: ShellItem,
    state: _GuardEnvState,
    budget: _GuardBudget,
    piped_stdin: str | None = None,
    include_stderr: bool = False,
) -> tuple[str, ...]:
    """Extract statically known stdout strings from `echo`, `printf`, or `cat`."""
    if not isinstance(item, ShellSegment) or not item.tokens:
        return ()
    results: list[str] = []
    seen: set[str] = set()
    for toks in _expand_token_variants(list(item.tokens), state, budget):
        if not _stdout_reaches_pipe(toks, include_stderr=include_stderr):
            continue
        idx = 0
        while idx < len(toks):
            if toks[idx].is_redir:
                idx += 2
                continue
            if toks[idx].assign_prefix_unquoted:
                idx += 1
                continue
            break
        if idx >= len(toks):
            continue
        # Skip leading `command` / `builtin` wrappers if present.
        while idx < len(toks) and toks[idx].text in {"command", "builtin"}:
            idx += 1
            while idx < len(toks) and (toks[idx].is_redir or toks[idx].text == "--"):
                if toks[idx].is_redir:
                    idx += 2
                else:
                    idx += 1
                    break
        if idx >= len(toks):
            continue
        cmd = os.path.basename(toks[idx].text)
        args: list[Token] = []
        ak = idx + 1
        while ak < len(toks):
            if toks[ak].is_redir:
                ak += 2
                continue
            args.append(toks[ak])
            ak += 1

        out_str: str | None = None
        if cmd == "echo":
            j = 0
            while j < len(args) and args[j].text in {"-n", "-e", "-E", "-ne", "-en"}:
                j += 1
            out_str = " ".join(t.text for t in args[j:])
        elif cmd == "printf":
            j = 0
            if j < len(args) and (args[j].text == "-v" or args[j].text.startswith("-v")):
                continue
            if j < len(args) and args[j].text == "--":
                j += 1
            if j < len(args):
                fmt = args[j].text
                rest = [t.text for t in args[j + 1 :]]
                out_str = _format_printf(fmt, rest)
        elif cmd == "cat":
            j = 0
            while j < len(args):
                if args[j].text == "--":
                    j += 1
                    break
                if args[j].text == "-u":
                    j += 1
                    continue
                break
            operands = [t.text for t in args[j:]]
            if not operands or all(op == "-" for op in operands):
                eff_stdin, _ = _resolve_effective_stdin(
                    toks, item.heredoc_bodies, piped_stdin, target_fd=0
                )
                if eff_stdin is not None:
                    out_str = eff_stdin
        if out_str is not None and out_str not in seen:
            seen.add(out_str)
            results.append(out_str)
    return tuple(results)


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


def _non_redir_tokens(tokens: list[Token]) -> list[Token]:
    out: list[Token] = []
    k = 0
    while k < len(tokens):
        if tokens[k].is_redir:
            k += 2
            continue
        out.append(tokens[k])
        k += 1
    return out


def _restore_frame_locals(
    caller: _GuardEnvState,
    exit_state: _GuardEnvState,
    prefix_shadowed: set[str],
    caller_in_function: bool = False,
) -> _GuardEnvState:
    """Restore function-local, positional, and prefix-shadowed state while keeping `declare -g` writes."""
    out = exit_state.copy()
    may_restore = exit_state.may_local_vars | prefix_shadowed
    must_restore = exit_state.must_local_vars | prefix_shadowed
    tracked_names = MIGRATE_CONSENT_ENV_VARS | may_restore
    for name in tracked_names:
        if name in must_restore:
            for attr in (
                "exported_migrate_vars",
                "shell_migrate_vars",
                "marked_for_export",
                "may_readonly_vars",
                "must_readonly_vars",
            ):
                dst: set[str] = getattr(out, attr)
                if name in getattr(caller, attr):
                    dst.add(name)
                else:
                    dst.discard(name)
            if name in caller.var_values:
                out.var_values[name] = caller.var_values[name]
            else:
                out.var_values.pop(name, None)
        elif name in may_restore:
            for attr in (
                "exported_migrate_vars",
                "shell_migrate_vars",
                "marked_for_export",
                "may_readonly_vars",
            ):
                if name in getattr(caller, attr):
                    getattr(out, attr).add(name)
            if name not in caller.must_readonly_vars:
                out.must_readonly_vars.discard(name)
            caller_vals = caller.var_values.get(name, frozenset({None}))
            cur_vals = out.var_values.get(name, frozenset({None}))
            out.var_values[name] = _join_var_value_sets(cur_vals, caller_vals)

    # Apply explicit `declare -g` / `typeset -g` global mutations on top of restored state.
    out.exported_migrate_vars |= exit_state.global_exported_vars
    out.shell_migrate_vars |= exit_state.global_shell_vars
    out.marked_for_export |= exit_state.global_marked_vars
    out.may_readonly_vars |= exit_state.global_may_readonly_vars
    for gname, gvals in exit_state.global_var_values.items():
        if gname in out.var_values or gname in MIGRATE_CONSENT_ENV_VARS or len(out.var_values) < MAX_TRACKED_VARS:
            out.var_values[gname] = gvals

    # Function `set --` / `shift` never mutates the caller's positional parameters.
    out.positional_arg_sets = caller.positional_arg_sets
    out.arg0 = caller.arg0
    out.may_local_vars = set(caller.may_local_vars)
    out.must_local_vars = set(caller.must_local_vars)
    out.frame_entry_exported_vars = set(caller.frame_entry_exported_vars)
    out.frame_entry_shell_vars = set(caller.frame_entry_shell_vars)
    out.frame_entry_marked_vars = set(caller.frame_entry_marked_vars)
    out.frame_entry_var_values = dict(caller.frame_entry_var_values)
    if caller_in_function:
        out.global_exported_vars = caller.global_exported_vars | exit_state.global_exported_vars
        out.global_shell_vars = caller.global_shell_vars | exit_state.global_shell_vars
        out.global_marked_vars = caller.global_marked_vars | exit_state.global_marked_vars
        out.global_may_readonly_vars = (
            caller.global_may_readonly_vars | exit_state.global_may_readonly_vars
        )
        out.global_var_values = _merge_var_maps(
            caller.global_var_values, exit_state.global_var_values, default_missing=None
        )
    else:
        out.global_exported_vars = set()
        out.global_shell_vars = set()
        out.global_marked_vars = set()
        out.global_may_readonly_vars = set()
        out.global_var_values = {}
    return out


def _restore_prefix_vars(
    caller: _GuardEnvState,
    exit_state: _GuardEnvState,
    prefix_names: set[str],
) -> _GuardEnvState:
    """Restore temporary command-local prefix bindings (e.g. around `eval`) without losing other mutations."""
    if not prefix_names:
        return exit_state
    out = exit_state.copy()
    for name in prefix_names:
        for attr in (
            "exported_migrate_vars",
            "shell_migrate_vars",
            "marked_for_export",
            "may_readonly_vars",
            "must_readonly_vars",
        ):
            dst: set[str] = getattr(out, attr)
            if name in getattr(caller, attr):
                dst.add(name)
            else:
                dst.discard(name)
        if name in caller.var_values:
            out.var_values[name] = caller.var_values[name]
        else:
            out.var_values.pop(name, None)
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
    is_global_in_func: bool = False,
    value_unknown: bool = False,
) -> None:
    if name in state.must_readonly_vars:
        return
    if len(val) > MAX_GUARD_ARGS_CHARS:
        raise _GuardLimitExceeded()

    # Track statically known scalar variable values for argument expansion.
    if value_unknown:
        new_vals: frozenset[str | None] = frozenset({None})
    elif append:
        prev = state.var_values.get(name, frozenset({""}))
        if None in prev:
            new_vals = frozenset({None})
        else:
            built: set[str | None] = set()
            for pv in prev:
                assert pv is not None
                cand = pv + val
                if len(cand) > MAX_GUARD_ARGS_CHARS:
                    raise _GuardLimitExceeded()
                built.add(cand)
            new_vals = frozenset(built)
    else:
        new_vals = frozenset({val})

    if name in state.may_readonly_vars:
        prev_vals = state.var_values.get(name, frozenset({None}))
        new_vals = _join_var_value_sets(prev_vals, new_vals)
    if (
        name in state.var_values
        or name in MIGRATE_CONSENT_ENV_VARS
        or len(state.var_values) < MAX_TRACKED_VARS
    ):
        state.var_values[name] = new_vals
    if is_global_in_func:
        state.global_var_values[name] = new_vals

    if name not in MIGRATE_CONSENT_ENV_VARS:
        if unexport:
            if name not in state.may_readonly_vars:
                state.marked_for_export.discard(name)
        elif force_export or state.allexport:
            if name in state.marked_for_export or len(state.marked_for_export) < MAX_TRACKED_VARS:
                state.marked_for_export.add(name)
            if is_global_in_func:
                state.global_marked_vars.add(name)
        if mark_readonly:
            state.may_readonly_vars.add(name)
            state.must_readonly_vars.add(name)
            if is_global_in_func:
                state.global_may_readonly_vars.add(name)
        return

    has_value = value_unknown or (val != "") or (append and name in state.shell_migrate_vars)
    if has_value:
        state.shell_migrate_vars.add(name)
        if unexport:
            if name not in state.may_readonly_vars:
                state.marked_for_export.discard(name)
                state.exported_migrate_vars.discard(name)
        elif force_export or state.allexport or name in state.marked_for_export:
            state.marked_for_export.add(name)
            state.exported_migrate_vars.add(name)
        if is_global_in_func:
            state.global_shell_vars.add(name)
            if not unexport and (
                force_export or state.allexport or name in state.marked_for_export
            ):
                state.global_marked_vars.add(name)
                state.global_exported_vars.add(name)
    else:
        if name not in state.may_readonly_vars:
            state.shell_migrate_vars.discard(name)
            state.exported_migrate_vars.discard(name)
            if unexport:
                state.marked_for_export.discard(name)
            elif force_export or state.allexport:
                state.marked_for_export.add(name)
        elif force_export or state.allexport:
            state.marked_for_export.add(name)
        if is_global_in_func and not unexport and (force_export or state.allexport):
            state.global_marked_vars.add(name)
    if mark_readonly:
        state.may_readonly_vars.add(name)
        state.must_readonly_vars.add(name)
        if is_global_in_func:
            state.global_may_readonly_vars.add(name)


def _token_value_is_unknown(tok: Token, val: str) -> bool:
    return bool(tok.substitutions) or (not tok.single_quoted_dollar and "$" in val)


def _update_env_builtin(
    cmd_name: str,
    args: list[Token],
    state: _GuardEnvState,
    prefix_assigns: dict[str, bool] | None = None,
    prefix_scalar_vals: dict[str, tuple[str, bool]] | None = None,
    allow_local_decl: bool = False,
) -> None:
    """Update tracked shell/export/readonly/positional/scalar state for env builtins."""
    k = 0
    n = len(args)

    if cmd_name == "shift":
        while k < n and args[k].is_redir:
            k += 2
        if k < n and args[k].text == "--":
            k += 1
        while k < n and args[k].is_redir:
            k += 2
        shift_n = 1
        if k < n:
            try:
                parsed = int(args[k].text)
            except ValueError:
                return
            if parsed < 0:
                return
            shift_n = parsed
        if shift_n == 0:
            return
        shifted: set[tuple[str, ...]] = set()
        for pargs in state.positional_arg_sets:
            if shift_n <= len(pargs):
                shifted.add(pargs[shift_n:])
            else:
                shifted.add(pargs)
        state.positional_arg_sets = frozenset(shifted)
        return

    if cmd_name == "set":
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            if tok.text == "--":
                new_args = tuple(t.text for t in _non_redir_tokens(args[k + 1 :]))
                _check_pos_args_bounds(new_args)
                state.positional_arg_sets = frozenset({new_args})
                return
            if tok.text == "-":
                rem = tuple(t.text for t in _non_redir_tokens(args[k + 1 :]))
                if rem:
                    _check_pos_args_bounds(rem)
                    state.positional_arg_sets = frozenset({rem})
                return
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
            if tok.text == "+":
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
            new_args = tuple(t.text for t in _non_redir_tokens(args[k:]))
            _check_pos_args_bounds(new_args)
            state.positional_arg_sets = frozenset({new_args})
            return
        return

    if cmd_name == "unset":
        is_func = False
        is_var = False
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
                if "v" in tok.text[1:]:
                    is_var = True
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
                if tok.text in state.must_readonly_funcs:
                    pass
                elif tok.text in state.may_readonly_funcs:
                    if tok.text in state.functions:
                        state.functions[tok.text] = state.functions[tok.text] | frozenset({()})
                else:
                    state.functions.pop(tok.text, None)
                    state.exported_functions.discard(tok.text)
            else:
                if tok.text not in state.may_readonly_vars and SHELL_IDENT_RE.fullmatch(tok.text):
                    if tok.text in state.may_local_vars:
                        # On Bash 5.x, unsetting a local variable can expose the
                        # caller's enclosing exported value instead of clearing it.
                        state.must_local_vars.discard(tok.text)
                        if tok.text in MIGRATE_CONSENT_ENV_VARS:
                            state.shell_migrate_vars.discard(tok.text)
                            state.exported_migrate_vars.discard(tok.text)
                            state.marked_for_export.discard(tok.text)
                            if tok.text in state.frame_entry_shell_vars:
                                state.shell_migrate_vars.add(tok.text)
                            if tok.text in state.frame_entry_exported_vars:
                                state.exported_migrate_vars.add(tok.text)
                            if tok.text in state.frame_entry_marked_vars:
                                state.marked_for_export.add(tok.text)
                        else:
                            state.marked_for_export.discard(tok.text)
                            if tok.text in state.frame_entry_marked_vars:
                                state.marked_for_export.add(tok.text)
                        if tok.text in state.frame_entry_var_values:
                            state.var_values[tok.text] = state.frame_entry_var_values[tok.text]
                        elif (
                            tok.text in state.var_values
                            or len(state.var_values) < MAX_TRACKED_VARS
                        ):
                            state.var_values[tok.text] = frozenset({""})
                    else:
                        if tok.text in MIGRATE_CONSENT_ENV_VARS:
                            state.shell_migrate_vars.discard(tok.text)
                            state.exported_migrate_vars.discard(tok.text)
                            state.marked_for_export.discard(tok.text)
                        else:
                            state.marked_for_export.discard(tok.text)
                        if (
                            tok.text in state.var_values
                            or len(state.var_values) < MAX_TRACKED_VARS
                        ):
                            state.var_values[tok.text] = frozenset({""})
                if not is_var and tok.text in state.functions:
                    # Plain `unset name` removes a function when no variable exists;
                    # retain the absent-function path unless definitely readonly.
                    if tok.text not in state.must_readonly_funcs:
                        state.functions[tok.text] = state.functions[tok.text] | frozenset({()})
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
            while k < n:
                tok = args[k]
                if tok.is_redir:
                    k += 2
                    continue
                state.may_readonly_funcs.add(tok.text)
                state.must_readonly_funcs.add(tok.text)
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
                    mark_readonly=True,
                    value_unknown=_token_value_is_unknown(tok, val),
                )
            elif SHELL_IDENT_RE.fullmatch(tok.text):
                if tok.text in MIGRATE_CONSENT_ENV_VARS:
                    if (
                        prefix_assigns
                        and tok.text in prefix_assigns
                        and tok.text not in state.must_readonly_vars
                    ):
                        _apply_var_assignment(
                            state, tok.text, "1" if prefix_assigns[tok.text] else ""
                        )
                elif (
                    prefix_scalar_vals
                    and tok.text in prefix_scalar_vals
                    and tok.text not in state.must_readonly_vars
                ):
                    pval, punk = prefix_scalar_vals[tok.text]
                    _apply_var_assignment(state, tok.text, pval, value_unknown=punk)
                state.may_readonly_vars.add(tok.text)
                state.must_readonly_vars.add(tok.text)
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
                    if tok.text not in state.may_readonly_funcs:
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
                    value_unknown=_token_value_is_unknown(tok, val),
                )
            elif tok.text in MIGRATE_CONSENT_ENV_VARS:
                if unexport:
                    if tok.text not in state.may_readonly_vars:
                        state.marked_for_export.discard(tok.text)
                        state.exported_migrate_vars.discard(tok.text)
                else:
                    state.marked_for_export.add(tok.text)
                    if (
                        prefix_assigns
                        and tok.text in prefix_assigns
                        and tok.text not in state.must_readonly_vars
                    ):
                        if prefix_assigns[tok.text]:
                            state.shell_migrate_vars.add(tok.text)
                            state.exported_migrate_vars.add(tok.text)
                        elif tok.text not in state.may_readonly_vars:
                            state.shell_migrate_vars.discard(tok.text)
                            state.exported_migrate_vars.discard(tok.text)
                    elif tok.text in state.shell_migrate_vars:
                        state.exported_migrate_vars.add(tok.text)
            elif SHELL_IDENT_RE.fullmatch(tok.text):
                if unexport:
                    if tok.text not in state.may_readonly_vars:
                        state.marked_for_export.discard(tok.text)
                else:
                    if (
                        tok.text in state.marked_for_export
                        or len(state.marked_for_export) < MAX_TRACKED_VARS
                    ):
                        state.marked_for_export.add(tok.text)
                    if (
                        prefix_scalar_vals
                        and tok.text in prefix_scalar_vals
                        and tok.text not in state.must_readonly_vars
                    ):
                        pval, punk = prefix_scalar_vals[tok.text]
                        _apply_var_assignment(
                            state, tok.text, pval, force_export=True, value_unknown=punk
                        )
            k += 1
        return

    if cmd_name in {"declare", "typeset", "local"}:
        if cmd_name == "local" and not allow_local_decl:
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
                    if tok.text not in state.may_readonly_funcs:
                        state.exported_functions.discard(tok.text)
                elif exporting:
                    state.exported_functions.add(tok.text)
                if mark_readonly:
                    state.may_readonly_funcs.add(tok.text)
                    state.must_readonly_funcs.add(tok.text)
                k += 1
            return
        is_local_decl = (cmd_name == "local") or (allow_local_decl and not is_global)
        is_global_in_func = allow_local_decl and is_global
        while k < n:
            tok = args[k]
            if tok.is_redir:
                k += 2
                continue
            m = SHELL_ASSIGN_RE.match(tok.text)
            if m:
                name, op, val = m.group(1), m.group(2), m.group(3)
                is_append = op == "+="
                if is_local_decl and name not in state.may_readonly_vars:
                    # Bash local bindings inherit `marked_for_export` from the
                    # enclosing scope; only an explicit unexport clears it.
                    if name not in state.may_local_vars and not is_append:
                        state.shell_migrate_vars.discard(name)
                        state.exported_migrate_vars.discard(name)
                        state.var_values.pop(name, None)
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
                    is_global_in_func=is_global_in_func,
                    value_unknown=_token_value_is_unknown(tok, val),
                )
            elif SHELL_IDENT_RE.fullmatch(tok.text):
                name = tok.text
                if is_local_decl and name not in state.may_readonly_vars:
                    # Bare `local VAR` / `declare VAR` leaves the shell variable
                    # unset, but Bash preserves the inherited export attribute and
                    # child-environment value until overwritten or explicitly unset.
                    if name not in state.may_local_vars:
                        state.shell_migrate_vars.discard(name)
                        if name not in MIGRATE_CONSENT_ENV_VARS:
                            state.var_values[name] = frozenset({""})
                    state.may_local_vars.add(name)
                    state.must_local_vars.add(name)
                if name in MIGRATE_CONSENT_ENV_VARS:
                    if unexport:
                        if name not in state.may_readonly_vars:
                            state.marked_for_export.discard(name)
                            state.exported_migrate_vars.discard(name)
                    elif exporting:
                        state.marked_for_export.add(name)
                        if is_global_in_func:
                            state.global_marked_vars.add(name)
                        if (
                            prefix_assigns
                            and name in prefix_assigns
                            and name not in state.must_readonly_vars
                        ):
                            if prefix_assigns[name]:
                                state.shell_migrate_vars.add(name)
                                state.exported_migrate_vars.add(name)
                                if is_global_in_func:
                                    state.global_shell_vars.add(name)
                                    state.global_exported_vars.add(name)
                            elif name not in state.may_readonly_vars:
                                state.shell_migrate_vars.discard(name)
                                state.exported_migrate_vars.discard(name)
                        elif name in state.shell_migrate_vars:
                            state.exported_migrate_vars.add(name)
                            if is_global_in_func:
                                state.global_exported_vars.add(name)
                else:
                    if unexport:
                        if name not in state.may_readonly_vars:
                            state.marked_for_export.discard(name)
                    elif exporting:
                        if (
                            name in state.marked_for_export
                            or len(state.marked_for_export) < MAX_TRACKED_VARS
                        ):
                            state.marked_for_export.add(name)
                        if is_global_in_func:
                            state.global_marked_vars.add(name)
                if mark_readonly:
                    state.may_readonly_vars.add(name)
                    state.must_readonly_vars.add(name)
                    if is_global_in_func:
                        state.global_may_readonly_vars.add(name)
            k += 1


def _handle_read_builtin(
    toks: list[Token],
    cmd_idx: int,
    state: _GuardEnvState,
    heredoc_bodies: tuple[str, ...],
    piped_stdin: str | None,
    leading_assigns: list[tuple[str, bool, str, bool]],
) -> None:
    """Update tracked variable state for a `read` builtin invocation."""
    read_fd = 0
    read_delim: str | None = None
    is_array = False
    k = cmd_idx + 1
    while k < len(toks):
        w = toks[k]
        if w.is_redir:
            k += 2
            continue
        if w.text == "--":
            k += 1
            break
        if w.text.startswith("-") and not w.text.startswith("--") and len(w.text) > 1:
            flags = w.text[1:]
            fi = 0
            consumed = 1
            while fi < len(flags):
                ch = flags[fi]
                if ch in READ_SHORT_VAL_FLAGS:
                    if fi + 1 < len(flags):
                        val = flags[fi + 1 :]
                    elif k + 1 < len(toks):
                        val = toks[k + 1].text
                        consumed = 2
                    else:
                        val = ""
                    if ch == "u":
                        try:
                            read_fd = int(val)
                        except ValueError:
                            read_fd = -1
                    elif ch == "d":
                        read_delim = val
                    elif ch == "a":
                        is_array = True
                    break
                fi += 1
            k += consumed
            continue
        break

    var_names = [t.text for t in _non_redir_tokens(toks[k:]) if SHELL_IDENT_RE.fullmatch(t.text)]
    if not var_names:
        if is_array:
            return
        var_names = ["REPLY"]

    ifs_empty = False
    for aname, _, aval, _ in leading_assigns:
        if aname == "IFS":
            ifs_empty = aval == ""

    eff_stdin: str | None = None
    is_devnull = False
    if read_fd >= 0:
        eff_stdin, is_devnull = _resolve_effective_stdin(
            toks, heredoc_bodies, piped_stdin, target_fd=read_fd
        )
    if eff_stdin is None and is_devnull:
        eff_stdin = ""

    if eff_stdin is not None:
        if read_delim == "":
            line = eff_stdin
        else:
            sep = read_delim if read_delim is not None else "\n"
            line = eff_stdin.split(sep, 1)[0]
        if len(var_names) == 1:
            val = line if ifs_empty else line.strip()
            _apply_var_assignment(state, var_names[0], val)
        else:
            if ifs_empty:
                parts = [line] + [""] * (len(var_names) - 1)
            else:
                stripped = line.strip()
                parts = stripped.split(None, len(var_names) - 1) if stripped else []
                while len(parts) < len(var_names):
                    parts.append("")
            for vname, vval in zip(var_names, parts):
                _apply_var_assignment(state, vname, vval)
    else:
        for vname in var_names:
            _apply_var_assignment(state, vname, "1", value_unknown=True)


def _handle_printf_builtin(toks: list[Token], cmd_idx: int, state: _GuardEnvState) -> None:
    """Update tracked variable state for `printf -v VAR ...`."""
    args = _non_redir_tokens(toks[cmd_idx + 1 :])
    j = 0
    target_var: str | None = None
    while j < len(args):
        w = args[j].text
        if w == "--":
            j += 1
            break
        if w == "-v":
            if j + 1 < len(args):
                target_var = args[j + 1].text
                j += 2
            else:
                return
            continue
        if w.startswith("-v") and len(w) > 2:
            target_var = w[2:]
            j += 1
            continue
        break
    if not target_var or j >= len(args):
        return
    var_base = target_var.split("[", 1)[0]
    if not SHELL_IDENT_RE.fullmatch(var_base):
        return
    fmt = args[j].text
    rest = [t.text for t in args[j + 1 :]]
    formatted = _format_printf(fmt, rest)
    if formatted is not None:
        _apply_var_assignment(state, var_base, formatted)
    else:
        _apply_var_assignment(state, var_base, "1", value_unknown=True)


def _segment_guard_reason(
    tokens: list[Token],
    state: _GuardEnvState,
    depth: int = 0,
    call_stack: frozenset[tuple[str, Any]] = frozenset(),
    allow_local_decl: bool = False,
    allow_return: bool = False,
    loop_depth: int = 0,
    heredoc_bodies: tuple[str, ...] = (),
    piped_stdin: str | None = None,
    skip_function_name: str | None = None,
    eval_sink: _GuardFlowEvaluator | None = None,
    budget: _GuardBudget | None = None,
) -> tuple[str | None, tuple[str, int] | None]:
    """Evaluate a simple command segment across positional/variable expansion variants."""
    active_budget = budget if budget is not None else _GuardBudget()
    active_budget.step()
    variants = _expand_token_variants(list(tokens), state, active_budget)
    if len(variants) == 1:
        return _segment_guard_reason_expanded(
            variants[0],
            state,
            depth=depth,
            call_stack=call_stack,
            allow_local_decl=allow_local_decl,
            allow_return=allow_return,
            loop_depth=loop_depth,
            heredoc_bodies=heredoc_bodies,
            piped_stdin=piped_stdin,
            skip_function_name=skip_function_name,
            eval_sink=eval_sink,
            budget=active_budget,
        )

    exit_states: list[_GuardEnvState] = []
    last_cf: tuple[str, int] | None = None
    all_transferred = True
    for var_toks in variants:
        branch_state = state.copy()
        reason, cf = _segment_guard_reason_expanded(
            var_toks,
            branch_state,
            depth=depth,
            call_stack=call_stack,
            allow_local_decl=allow_local_decl,
            allow_return=allow_return,
            loop_depth=loop_depth,
            heredoc_bodies=heredoc_bodies,
            piped_stdin=piped_stdin,
            skip_function_name=skip_function_name,
            eval_sink=eval_sink,
            budget=active_budget,
        )
        if reason is not None:
            return reason, None
        if cf is not None:
            last_cf = cf
            if eval_sink is not None:
                if cf[0] == "return":
                    eval_sink.returned_states.append(branch_state.copy())
                elif cf[0] == "break":
                    eval_sink.break_events.append((cf[1], branch_state.copy()))
                elif cf[0] == "continue":
                    eval_sink.continue_events.append((cf[1], branch_state.copy()))
        else:
            all_transferred = False
            exit_states.append(branch_state)
    if exit_states:
        merged = exit_states[0]
        for b in exit_states[1:]:
            merged = merged.join(b)
        state.copy_from(merged)
    if all_transferred and last_cf is not None:
        return None, last_cf
    return None, None


def _segment_guard_reason_expanded(
    toks: list[Token],
    state: _GuardEnvState,
    depth: int = 0,
    call_stack: frozenset[tuple[str, Any]] = frozenset(),
    allow_local_decl: bool = False,
    allow_return: bool = False,
    loop_depth: int = 0,
    heredoc_bodies: tuple[str, ...] = (),
    piped_stdin: str | None = None,
    skip_function_name: str | None = None,
    eval_sink: _GuardFlowEvaluator | None = None,
    budget: _GuardBudget | None = None,
) -> tuple[str | None, tuple[str, int] | None]:
    """Evaluate an already-expanded simple command segment; return `(block_reason, control_flow)`."""
    active_budget = budget if budget is not None else _GuardBudget()
    active_budget.step()
    toks = list(toks)
    idx = 0
    leading_assigns: list[tuple[str, bool, str, bool]] = []
    prefix_assigns: dict[str, bool] = {}
    prefix_scalar_vals: dict[str, tuple[str, bool]] = {}
    cmd_migrate_vars = set(state.exported_migrate_vars)
    cmd_exported_funcs: dict[str, frozenset[tuple[ShellItem, ...]]] = {
        fname: state.functions[fname]
        for fname in state.exported_functions
        if fname in state.functions
    }
    cmd_exported_var_values: dict[str, frozenset[str | None]] = {
        vname: state.var_values[vname]
        for vname in state.marked_for_export
        if vname in state.var_values
    }
    saw_wrapper = False
    saw_external_wrapper = False
    s_expansions = 0

    def _unset_env_name(env_name: str) -> None:
        cmd_migrate_vars.discard(env_name)
        cmd_exported_var_values.pop(env_name, None)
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
                val_unknown = _token_value_is_unknown(tok, val)
                leading_assigns.append((name, is_append, val, val_unknown))
                if name not in state.must_readonly_vars:
                    if val_unknown:
                        prefix_scalar_vals[name] = (val, True)
                        cmd_exported_var_values[name] = frozenset({None})
                    elif is_append:
                        prev_v = prefix_scalar_vals.get(name)
                        if prev_v is not None:
                            if prev_v[1]:
                                prefix_scalar_vals[name] = (val, True)
                                cmd_exported_var_values[name] = frozenset({None})
                            else:
                                joined_v = prev_v[0] + val
                                if len(joined_v) > MAX_GUARD_ARGS_CHARS:
                                    raise _GuardLimitExceeded()
                                prefix_scalar_vals[name] = (joined_v, False)
                                cmd_exported_var_values[name] = frozenset({joined_v})
                        else:
                            base_vals = state.var_values.get(name, frozenset({""}))
                            if None in base_vals:
                                prefix_scalar_vals[name] = (val, True)
                                cmd_exported_var_values[name] = frozenset({None})
                            else:
                                built_v: set[str | None] = set()
                                for bv in base_vals:
                                    assert bv is not None
                                    cand = bv + val
                                    if len(cand) > MAX_GUARD_ARGS_CHARS:
                                        raise _GuardLimitExceeded()
                                    built_v.add(cand)
                                cmd_exported_var_values[name] = frozenset(built_v)
                                if len(built_v) == 1:
                                    only_v = next(iter(built_v))
                                    assert only_v is not None
                                    prefix_scalar_vals[name] = (only_v, False)
                                else:
                                    prefix_scalar_vals[name] = (val, True)
                    else:
                        prefix_scalar_vals[name] = (val, False)
                        cmd_exported_var_values[name] = frozenset({val})
                if name in MIGRATE_CONSENT_ENV_VARS:
                    if name not in state.must_readonly_vars:
                        has_val = (
                            val_unknown
                            or val != ""
                            or (
                                is_append
                                and (
                                    prefix_assigns.get(name, False)
                                    or name in cmd_migrate_vars
                                    or name in state.shell_migrate_vars
                                )
                            )
                        )
                        prefix_assigns[name] = has_val
                        if has_val:
                            cmd_migrate_vars.add(name)
                        elif name not in state.may_readonly_vars:
                            cmd_migrate_vars.discard(name)
            idx += 1
            continue

        # Resolve known shell functions BEFORE builtins and wrappers (unless bypassed
        # by `command`, `builtin`, `env`, etc., or on the absent-function fallback path).
        if (
            not saw_wrapper
            and tok.text != skip_function_name
            and tok.text in state.functions
        ):
            fn_name = tok.text
            fn_args: list[str] = []
            ak = idx + 1
            while ak < len(toks):
                if toks[ak].is_redir:
                    ak += 2
                    continue
                fn_args.append(toks[ak].text)
                ak += 1
            fn_pos_args = tuple(fn_args)
            _check_pos_args_bounds(fn_pos_args)

            caller_snapshot = state.copy()
            call_state = state.copy()
            call_state.may_local_vars = set()
            call_state.must_local_vars = set()
            call_state.global_exported_vars = set()
            call_state.global_shell_vars = set()
            call_state.global_marked_vars = set()
            call_state.global_may_readonly_vars = set()
            call_state.global_var_values = {}
            prefix_shadowed = {name for name, _, _, _ in leading_assigns}
            for name, is_append, val, val_unknown in leading_assigns:
                _apply_var_assignment(
                    call_state,
                    name,
                    val,
                    append=is_append,
                    force_export=True,
                    value_unknown=val_unknown,
                )
            # Snapshot frame-entry state for Bash 5.x local-unset semantics.
            call_state.frame_entry_exported_vars = set(call_state.exported_migrate_vars)
            call_state.frame_entry_shell_vars = set(call_state.shell_migrate_vars)
            call_state.frame_entry_marked_vars = set(call_state.marked_for_export)
            call_state.frame_entry_var_values = dict(call_state.var_values)
            call_state.positional_arg_sets = frozenset({fn_pos_args})

            call_key = (fn_name, call_state.signature())
            if call_key in call_stack:
                return None, None
            if len(call_stack) >= MAX_RECURSIVE_CALLS:
                return BD_GUARD_LIMIT_BLOCK_MESSAGE, None

            bodies = state.functions[fn_name]
            exit_states: list[_GuardEnvState] = []
            fallback_cf: tuple[str, int] | None = None
            all_paths_transferred = True
            next_stack = call_stack | {call_key}
            for body in bodies:
                active_budget.step()
                if not body:
                    # Absent-function branch: evaluate normal builtin/wrapper/executable lookup.
                    fb_state = caller_snapshot.copy()
                    fb_reason, fb_cf = _segment_guard_reason_expanded(
                        toks,
                        fb_state,
                        depth=depth,
                        call_stack=call_stack,
                        allow_local_decl=allow_local_decl,
                        allow_return=allow_return,
                        loop_depth=loop_depth,
                        heredoc_bodies=heredoc_bodies,
                        piped_stdin=piped_stdin,
                        skip_function_name=fn_name,
                        eval_sink=eval_sink,
                        budget=active_budget,
                    )
                    if fb_reason is not None:
                        return fb_reason, None
                    if fb_cf is not None:
                        fallback_cf = fb_cf
                        if eval_sink is not None:
                            if fb_cf[0] == "return":
                                eval_sink.returned_states.append(fb_state.copy())
                            elif fb_cf[0] == "break":
                                eval_sink.break_events.append((fb_cf[1], fb_state.copy()))
                            elif fb_cf[0] == "continue":
                                eval_sink.continue_events.append((fb_cf[1], fb_state.copy()))
                    else:
                        all_paths_transferred = False
                        exit_states.append(fb_state)
                    continue
                all_paths_transferred = False
                sub_eval = _GuardFlowEvaluator(
                    list(body),
                    depth=depth,
                    call_stack=next_stack,
                    allow_local_decl=True,
                    allow_return=True,
                    loop_depth=0,
                    budget=active_budget,
                )
                reason, fallthrough = sub_eval.eval_list(call_state.copy())
                if reason is not None:
                    return reason, None
                body_exits = list(sub_eval.returned_states)
                if fallthrough is not None:
                    body_exits.append(fallthrough)
                for ex in body_exits:
                    exit_states.append(
                        _restore_frame_locals(
                            caller_snapshot,
                            ex,
                            prefix_shadowed,
                            caller_in_function=allow_local_decl,
                        )
                    )

            if exit_states:
                merged = exit_states[0]
                for b in exit_states[1:]:
                    merged = merged.join(b)
                state.copy_from(merged)
            if all_paths_transferred and fallback_cf is not None:
                return None, fallback_cf
            return None, None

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
                    if base in {"env", "sudo"}:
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
                if base == "timeout":
                    if w.text in {"--help", "--version"}:
                        cmd_query_only = True
                        idx += 1
                        continue
                    if w.text in val_flags:
                        idx += 2
                        continue
                    if (
                        w.text.startswith("--kill-after=")
                        or w.text.startswith("--signal=")
                        or (w.text.startswith("-") and len(w.text) > 1)
                    ):
                        idx += 1
                        continue
                    break
                if base == "env":
                    if not options_done:
                        if w.text in {"--ignore-environment", "-"}:
                            cmd_migrate_vars.clear()
                            cmd_exported_funcs.clear()
                            cmd_exported_var_values.clear()
                            idx += 1
                            continue
                        if w.text == "--unset":
                            if idx + 1 < len(toks):
                                _unset_env_name(toks[idx + 1].text)
                            idx += 2
                            continue
                        if w.text.startswith("--unset="):
                            _unset_env_name(w.text.split("=", 1)[1])
                            idx += 1
                            continue
                        if w.text == "--split-string" or w.text.startswith("--split-string="):
                            if w.text == "--split-string":
                                s_val = toks[idx + 1].text if idx + 1 < len(toks) else None
                                consume = 2
                            else:
                                s_val = w.text.split("=", 1)[1]
                                consume = 1
                            if s_val is not None:
                                if s_expansions >= 4 or depth >= MAX_GUARD_DEPTH:
                                    return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
                                s_expansions += 1
                                s_toks = _split_env_s(s_val)
                                toks[idx : idx + consume] = s_toks
                                continue
                            idx += consume
                            continue
                        if w.text in {"--chdir", "--argv0"}:
                            idx += 2
                            continue
                        if w.text.startswith("--"):
                            idx += 1
                            continue
                        if w.text.startswith("-") and len(w.text) > 1:
                            flags = w.text[1:]
                            fi = 0
                            consumed = 1
                            handled_splice = False
                            while fi < len(flags):
                                ch = flags[fi]
                                if ch == "i":
                                    cmd_migrate_vars.clear()
                                    cmd_exported_funcs.clear()
                                    cmd_exported_var_values.clear()
                                    fi += 1
                                elif ch == "u":
                                    if fi + 1 < len(flags):
                                        _unset_env_name(flags[fi + 1 :])
                                    elif idx + 1 < len(toks):
                                        _unset_env_name(toks[idx + 1].text)
                                        consumed = 2
                                    break
                                elif ch == "S":
                                    if fi + 1 < len(flags):
                                        s_val = flags[fi + 1 :]
                                        s_consume = 1
                                    elif idx + 1 < len(toks):
                                        s_val = toks[idx + 1].text
                                        s_consume = 2
                                    else:
                                        s_val = None
                                        s_consume = 1
                                    if s_val is not None:
                                        if s_expansions >= 4 or depth >= MAX_GUARD_DEPTH:
                                            return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
                                        s_expansions += 1
                                        s_toks = _split_env_s(s_val)
                                        toks[idx : idx + s_consume] = s_toks
                                        handled_splice = True
                                    else:
                                        consumed = s_consume
                                    break
                                elif ch in {"C", "P", "a"}:
                                    if fi + 1 >= len(flags) and idx + 1 < len(toks):
                                        consumed = 2
                                    break
                                else:
                                    fi += 1
                            if not handled_splice:
                                idx += consumed
                            continue
                    # POSIX `env` treats any operand containing `=` (even after `--`) as NAME=VALUE,
                    # with no shell `+=` append semantics.
                    if "=" in w.text and not w.text.startswith("="):
                        name, val = w.text.split("=", 1)
                        if SHELL_IDENT_RE.fullmatch(name):
                            cmd_exported_var_values[name] = frozenset({val})
                        if name in MIGRATE_CONSENT_ENV_VARS:
                            if val != "":
                                cmd_migrate_vars.add(name)
                            else:
                                cmd_migrate_vars.discard(name)
                        idx += 1
                        continue
                    break
                if base == "sudo":
                    if not options_done:
                        if w.text in SUDO_LONG_VAL_FLAGS:
                            idx += 2
                            continue
                        if w.text.startswith("--"):
                            idx += 1
                            continue
                        if w.text.startswith("-") and len(w.text) > 1:
                            flags = w.text[1:]
                            fi = 0
                            consumed = 1
                            while fi < len(flags):
                                if flags[fi] in SUDO_SHORT_VAL_FLAGS:
                                    if fi + 1 >= len(flags) and idx + 1 < len(toks):
                                        consumed = 2
                                    break
                                fi += 1
                            idx += consumed
                            continue
                    if "=" in w.text and not w.text.startswith("="):
                        name, val = w.text.split("=", 1)
                        if SHELL_IDENT_RE.fullmatch(name):
                            cmd_exported_var_values[name] = frozenset({val})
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
                return None, None
            if base == "timeout":
                # Consume the required DURATION positional operand before the command.
                while idx < len(toks) and toks[idx].is_redir:
                    idx += 2
                if idx < len(toks):
                    idx += 1
            continue

        if not saw_external_wrapper and tok.text == "return" and allow_return:
            if not saw_wrapper and leading_assigns:
                for name, is_append, val, val_unknown in leading_assigns:
                    _apply_var_assignment(
                        state, name, val, append=is_append, value_unknown=val_unknown
                    )
            return None, ("return", 0)

        if not saw_external_wrapper and tok.text in {"break", "continue"} and loop_depth > 0:
            if not saw_wrapper and leading_assigns:
                for name, is_append, val, val_unknown in leading_assigns:
                    _apply_var_assignment(
                        state, name, val, append=is_append, value_unknown=val_unknown
                    )
            level = 1
            bk = idx + 1
            while bk < len(toks) and toks[bk].is_redir:
                bk += 2
            if bk < len(toks) and toks[bk].text == "--":
                bk += 1
            if bk < len(toks):
                try:
                    parsed_lvl = int(toks[bk].text)
                    if parsed_lvl >= 1:
                        level = min(parsed_lvl, loop_depth)
                except ValueError:
                    pass
            return None, (tok.text, level)

        if not saw_external_wrapper and tok.text == "eval":
            eval_args: list[str] = []
            ek = idx + 1
            while ek < len(toks) and toks[ek].is_redir:
                ek += 2
            if ek < len(toks) and toks[ek].text == "--":
                ek += 1
            while ek < len(toks):
                if toks[ek].is_redir:
                    ek += 2
                    continue
                eval_args.append(toks[ek].text)
                ek += 1
            eval_script = " ".join(eval_args)
            if not eval_script.strip():
                return None, None
            if len(eval_script) > MAX_GUARD_TEXT_CHARS or depth >= MAX_GUARD_DEPTH:
                return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
            caller_snapshot = state.copy()
            eval_state = state.copy()
            prefix_names = {name for name, _, _, _ in leading_assigns}
            for name, is_append, val, val_unknown in leading_assigns:
                _apply_var_assignment(
                    eval_state,
                    name,
                    val,
                    append=is_append,
                    force_export=True,
                    value_unknown=val_unknown,
                )
            eval_items = _normalize_shell_items(tokenize_shell_units(eval_script))
            sub_eval = _GuardFlowEvaluator(
                eval_items,
                depth=depth + 1,
                call_stack=call_stack,
                allow_local_decl=allow_local_decl,
                allow_return=allow_return,
                loop_depth=loop_depth,
                budget=active_budget,
            )
            reason, fallthrough = sub_eval.eval_list(eval_state)
            if reason is not None:
                return reason, None
            if eval_sink is not None:
                for rs in sub_eval.returned_states:
                    eval_sink.returned_states.append(
                        _restore_prefix_vars(caller_snapshot, rs, prefix_names)
                    )
                for lvl, bs in sub_eval.break_events:
                    eval_sink.break_events.append(
                        (lvl, _restore_prefix_vars(caller_snapshot, bs, prefix_names))
                    )
                for lvl, cs in sub_eval.continue_events:
                    eval_sink.continue_events.append(
                        (lvl, _restore_prefix_vars(caller_snapshot, cs, prefix_names))
                    )
            if fallthrough is None:
                # `eval` definitely returned/broke/continued — signal unreachable fallthrough.
                return None, ("eval_terminated", 0)
            restored = _restore_prefix_vars(caller_snapshot, fallthrough, prefix_names)
            state.copy_from(restored)
            return None, None

        if not saw_external_wrapper and tok.text == "read":
            _handle_read_builtin(toks, idx, state, heredoc_bodies, piped_stdin, leading_assigns)
            return None, None

        if not saw_external_wrapper and tok.text == "printf":
            _handle_printf_builtin(toks, idx, state)
            return None, None

        if not saw_external_wrapper and tok.text in {
            "export",
            "readonly",
            "declare",
            "typeset",
            "local",
            "unset",
            "set",
            "shift",
        }:
            if (
                not saw_wrapper
                and tok.text in {"export", "readonly", "unset", "set", "shift"}
                and leading_assigns
            ):
                for name, is_append, val, val_unknown in leading_assigns:
                    _apply_var_assignment(
                        state, name, val, append=is_append, value_unknown=val_unknown
                    )
                _update_env_builtin(
                    tok.text, toks[idx + 1 :], state, allow_local_decl=allow_local_decl
                )
            else:
                _update_env_builtin(
                    tok.text,
                    toks[idx + 1 :],
                    state,
                    prefix_assigns=prefix_assigns,
                    prefix_scalar_vals=prefix_scalar_vals,
                    allow_local_decl=allow_local_decl,
                )
            return None, None

        if base in SHELL_COMMANDS:
            # Check for `bash -c "bd ..."` (including combined flags like `-lc`, `-ac`,
            # options after `-c` like `bash -c -a "..."`, `$0` and positional args)
            # as well as statically known stdin scripts (`<<EOF`, `<<<`, piped stdout),
            # honoring all redirections before and after the command word in order.
            saw_c = False
            saw_s = False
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
                    if enabling and "s" in arg.text[1:]:
                        saw_s = True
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

            operands: list[str] = []
            while j < len(toks):
                if toks[j].is_redir:
                    j += 2
                    continue
                operands.append(toks[j].text)
                j += 1

            child_funcs = cmd_exported_funcs if base in {"bash", "sh"} else None

            if saw_c:
                if operands:
                    script = operands[0]
                    if len(script) > MAX_GUARD_TEXT_CHARS or depth >= MAX_GUARD_DEPTH:
                        return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
                    # `bash -c <script> <arg0> <arg1> <arg2> ...`
                    child_arg0 = operands[1] if len(operands) >= 2 else None
                    child_pos = tuple(operands[2:]) if len(operands) >= 3 else ()
                    _check_pos_args_bounds(child_pos)
                    return (
                        guard_block_reason(
                            script,
                            depth=depth + 1,
                            inherited_migrate_vars=frozenset(cmd_migrate_vars),
                            initial_allexport=shell_allexport,
                            inherited_functions=child_funcs,
                            positional_args=child_pos,
                            arg0=child_arg0,
                            inherited_var_values=cmd_exported_var_values,
                            budget=active_budget,
                        ),
                        None,
                    )
                return None, None

            # No `-c`: if reading stdin (`bash`, `bash -s args...`), resolve the
            # effective fd-0 stdin across all redirections (including before `bash`).
            if saw_s or not operands:
                eff_stdin, _ = _resolve_effective_stdin(
                    toks, heredoc_bodies, piped_stdin, target_fd=0
                )
                if eff_stdin and eff_stdin.strip():
                    if len(eff_stdin) > MAX_GUARD_TEXT_CHARS or depth >= MAX_GUARD_DEPTH:
                        return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
                    stdin_pos = tuple(operands) if saw_s else ()
                    _check_pos_args_bounds(stdin_pos)
                    reason = guard_block_reason(
                        eff_stdin,
                        depth=depth + 1,
                        inherited_migrate_vars=frozenset(cmd_migrate_vars),
                        initial_allexport=shell_allexport,
                        inherited_functions=child_funcs,
                        positional_args=stdin_pos,
                        inherited_var_values=cmd_exported_var_values,
                        budget=active_budget,
                    )
                    if reason is not None:
                        return reason, None
            return None, None

        break

    if idx >= len(toks):
        if not saw_wrapper and leading_assigns:
            for name, is_append, val, val_unknown in leading_assigns:
                _apply_var_assignment(
                    state, name, val, append=is_append, value_unknown=val_unknown
                )
        return None, None

    if os.path.basename(toks[idx].text) != "bd":
        return None, None

    if cmd_migrate_vars:
        return BD_MIGRATE_BLOCK_MESSAGE, None

    # Walk past `bd` global flags (and interspersed redirections) to find the subcommand.
    idx += 1
    while idx < len(toks):
        tok = toks[idx]
        if tok.is_redir:
            idx += 2
            continue
        if tok.text in {"-h", "--help"}:
            return None, None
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
        return None, None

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
                return None, None
            if tok.text in BD_VALUE_FLAGS:
                k += 2
                continue
            k += 1
        return BD_EDIT_BLOCK_MESSAGE, None

    if subcmd == "migrate":
        saw_help = False
        saw_force = False
        saw_unresolved = False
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
            if not tok.single_quoted_dollar and ("$" in tok.text or tok.substitutions):
                saw_unresolved = True
            if tok.text.startswith("-"):
                k += 1
                continue
            if first_pos is None:
                first_pos = tok.text
            k += 1
        if saw_help:
            return None, None
        if first_pos == "schema" or saw_force or saw_unresolved:
            return BD_MIGRATE_BLOCK_MESSAGE, None
        return None, None

    return None, None


def _normalize_shell_items(items: list[ShellItem]) -> list[ShellItem]:
    """Peel leading unquoted compound keywords from segments into `ShellOp` markers."""
    out: list[ShellItem] = []
    compound_after_coproc = {"{", "if", "while", "until", "for", "case"}
    for item in items:
        if isinstance(item, ShellOp):
            out.append(item)
            continue
        toks = list(item.tokens)
        subs = item.substitutions
        hd_subs = item.heredoc_substitutions
        hd_bodies = item.heredoc_bodies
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
            if kw == "coproc":
                out.append(ShellOp("coproc"))
                toks = toks[1:]
                # Named coprocess: `coproc NAME { ...; }` / `coproc NAME if ... fi`
                if (
                    len(toks) >= 2
                    and not toks[0].quoted
                    and not toks[1].quoted
                    and toks[1].text in compound_after_coproc
                ):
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
                if toks or subs or hd_subs or hd_bodies:
                    out.append(ShellSegment(tuple(toks), subs, hd_subs, hd_bodies))
                toks = []
                subs = ()
                hd_subs = ()
                hd_bodies = ()
                break
            break
        if toks or subs or hd_subs or hd_bodies:
            out.append(ShellSegment(tuple(toks), subs, hd_subs, hd_bodies))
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
        call_stack: frozenset[tuple[str, Any]] = frozenset(),
        allow_local_decl: bool = False,
        allow_return: bool = False,
        loop_depth: int = 0,
        budget: _GuardBudget | None = None,
    ) -> None:
        self.items = items
        self.depth = depth
        self.call_stack = call_stack
        self.allow_local_decl = allow_local_decl
        self.allow_return = allow_return
        self.loop_depth = loop_depth
        self.budget = budget if budget is not None else _GuardBudget()
        self.returned_states: list[_GuardEnvState] = []
        self.break_events: list[tuple[int, _GuardEnvState]] = []
        self.continue_events: list[tuple[int, _GuardEnvState]] = []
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
        for sub in subs:
            if sub.strip():
                self.budget.step()
                if self.depth >= MAX_GUARD_DEPTH or len(sub) > MAX_GUARD_TEXT_CHARS:
                    return BD_GUARD_LIMIT_BLOCK_MESSAGE
                reason = _eval_command_string(
                    sub,
                    state.copy(),
                    depth=self.depth + 1,
                    call_stack=self.call_stack,
                    allow_local_decl=self.allow_local_decl,
                    budget=self.budget,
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
        while self._peek_op() in {"|", "|&"}:
            self.pos += 1
            self._skip_newlines()
            self._capture_compound_body()

    def _define_function(
        self, state: _GuardEnvState, fn_name: str, body: tuple[ShellItem, ...]
    ) -> None:
        if fn_name in state.must_readonly_funcs:
            return
        if fn_name in state.may_readonly_funcs:
            state.functions[fn_name] = state.functions.get(fn_name, frozenset({()})) | frozenset(
                {body}
            )
            return
        state.functions[fn_name] = frozenset({body})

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
            brk_mark = len(self.break_events)
            cnt_mark = len(self.continue_events)
            reason, out_state = self._eval_and_or(cur)
            if reason is not None:
                return reason, cur
            if self._peek_op() == "&":
                # Background job runs in a subshell; discard its mutations and control transfers.
                del self.returned_states[ret_mark:]
                del self.break_events[brk_mark:]
                del self.continue_events[cnt_mark:]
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
            # Handle `coproc NAME ( ... )` where `(` was split into its own `ShellOp`.
            cur_item = self._peek()
            if (
                isinstance(cur_item, ShellSegment)
                and len(cur_item.tokens) == 1
                and not cur_item.substitutions
                and self.pos + 1 < len(self.items)
                and self.items[self.pos + 1] == ShellOp("(")
            ):
                self.pos += 1
            saved_ret = self.allow_return
            saved_loop = self.loop_depth
            self.allow_return = False
            self.loop_depth = 0
            try:
                reason, _ = self._eval_command(state.copy())
                if reason is not None:
                    return reason, state
                while self._peek_op() in {"|", "|&"}:
                    self.pos += 1
                    self._skip_newlines()
                    reason, _ = self._eval_command(state.copy())
                    if reason is not None:
                        return reason, state
            finally:
                self.allow_return = saved_ret
                self.loop_depth = saved_loop
            return None, state

        ret_mark = len(self.returned_states)
        brk_mark = len(self.break_events)
        cnt_mark = len(self.continue_events)
        stage_item = self._peek()
        reason, first_state = self._eval_command(state.copy())
        if reason is not None:
            return reason, state
        pipe_op = self._peek_op()
        if pipe_op not in {"|", "|&"}:
            return None, first_state

        # Multi-stage pipeline: stages run in subshells on bash/sh, so `return`/
        # `break`/`continue` inside a stage do not transfer control in the parent,
        # while `allow_local_decl` remains preserved.
        del self.returned_states[ret_mark:]
        del self.break_events[brk_mark:]
        del self.continue_events[cnt_mark:]
        saved_ret = self.allow_return
        saved_loop = self.loop_depth
        self.allow_return = False
        self.loop_depth = 0
        last_state: _GuardEnvState | None = first_state
        piped_stdins: tuple[str, ...] = (
            _extract_static_stdout(
                stage_item, state, self.budget, piped_stdin=None, include_stderr=(pipe_op == "|&")
            )
            if stage_item is not None
            else ()
        )
        try:
            while self._peek_op() in {"|", "|&"}:
                self.pos += 1
                self._skip_newlines()
                next_item = self._peek()
                stage_start = self.pos
                stage_end = stage_start
                merged_stage: _GuardEnvState | None = None
                in_stdins: tuple[str | None, ...] = piped_stdins if piped_stdins else (None,)
                for ps in in_stdins:
                    self.pos = stage_start
                    reason, stage_state = self._eval_command(state.copy(), piped_stdin=ps)
                    if reason is not None:
                        return reason, state
                    stage_end = self.pos
                    if stage_state is not None:
                        merged_stage = (
                            stage_state
                            if merged_stage is None
                            else merged_stage.join(stage_state)
                        )
                self.pos = stage_end
                last_state = merged_stage
                next_pipe_op = self._peek_op()
                if next_pipe_op in {"|", "|&"} and next_item is not None:
                    next_stdins: list[str] = []
                    seen_stdins: set[str] = set()
                    for ps in in_stdins:
                        for out_s in _extract_static_stdout(
                            next_item,
                            state,
                            self.budget,
                            piped_stdin=ps,
                            include_stderr=(next_pipe_op == "|&"),
                        ):
                            if out_s not in seen_stdins:
                                seen_stdins.add(out_s)
                                next_stdins.append(out_s)
                    piped_stdins = tuple(next_stdins)
                else:
                    piped_stdins = ()
        finally:
            self.allow_return = saved_ret
            self.loop_depth = saved_loop
        # Never clear parent state, but keep additions from last stage (zsh / lastpipe).
        return None, (state.join(last_state) if last_state is not None else state)

    def _eval_command(
        self, state: _GuardEnvState, piped_stdin: str | None = None
    ) -> tuple[str | None, _GuardEnvState | None]:
        self.budget.step()
        self._skip_newlines()
        item = self._peek()
        if item is None:
            return None, state

        if isinstance(item, ShellOp):
            op = item.op
            if op == "(":
                self.pos += 1
                entry = state.copy()
                saved_ret = self.allow_return
                saved_loop = self.loop_depth
                self.allow_return = False
                self.loop_depth = 0
                try:
                    reason, _ = self.eval_list(entry.copy(), stop_ops=frozenset({")"}))
                finally:
                    self.allow_return = saved_ret
                    self.loop_depth = saved_loop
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
                loop_exits: list[_GuardEnvState] = [after_cond.copy()]
                if self._peek_op() == "do":
                    self.pos += 1
                    body_start = self.pos
                    loop_end = body_start
                    self.loop_depth += 1
                    try:
                        for _ in range(16):
                            self.budget.step()
                            self.pos = body_start
                            brk_mark = len(self.break_events)
                            cnt_mark = len(self.continue_events)
                            reason, body_out = self.eval_list(
                                loop_state.copy(), stop_ops=frozenset({"done"})
                            )
                            if reason is not None:
                                return reason, state
                            loop_end = self.pos
                            new_brks = self.break_events[brk_mark:]
                            del self.break_events[brk_mark:]
                            new_cnts = self.continue_events[cnt_mark:]
                            del self.continue_events[cnt_mark:]
                            iter_next: _GuardEnvState | None = body_out
                            for lvl, st in new_brks:
                                if lvl <= 1:
                                    loop_exits.append(st)
                                else:
                                    self.break_events.append((lvl - 1, st))
                            for lvl, st in new_cnts:
                                if lvl <= 1:
                                    iter_next = _join_opt(iter_next, st)
                                else:
                                    self.continue_events.append((lvl - 1, st))
                            if iter_next is None:
                                break
                            after_body = loop_state.join(iter_next)
                            self.pos = cond_start
                            reason, cond_out = self.eval_list(
                                after_body.copy(), stop_ops=frozenset({"do", "done"})
                            )
                            if reason is not None:
                                return reason, state
                            next_state = (
                                after_body.join(cond_out) if cond_out is not None else after_body
                            )
                            loop_exits.append(next_state)
                            if next_state == loop_state:
                                break
                            loop_state = next_state
                    finally:
                        self.loop_depth -= 1
                    self.pos = loop_end
                if self._peek_op() == "done":
                    self.pos += 1
                final_out = loop_exits[0]
                for ex in loop_exits[1:]:
                    final_out = final_out.join(ex)
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, final_out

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
                    if not loop_var or not SHELL_IDENT_RE.fullmatch(loop_var):
                        return base_state.copy()
                    if not has_in:
                        non_empty_args = [
                            arg
                            for pargs in base_state.positional_arg_sets
                            for arg in pargs
                        ]
                        if non_empty_args:
                            acc: _GuardEnvState | None = None
                            for arg in non_empty_args:
                                s = base_state.copy()
                                _apply_var_assignment(s, loop_var, arg)
                                acc = s if acc is None else acc.join(s)
                            return acc if acc is not None else base_state.copy()
                        s = base_state.copy()
                        _apply_var_assignment(s, loop_var, "1", value_unknown=True)
                        return s
                    if not word_tokens:
                        return base_state.copy()
                    acc_in: _GuardEnvState | None = None
                    for wt_variant in _expand_token_variants(
                        word_tokens, base_state, self.budget
                    ):
                        for wt in wt_variant:
                            s = base_state.copy()
                            _apply_var_assignment(
                                s,
                                loop_var,
                                wt.text,
                                value_unknown=_token_value_is_unknown(wt, wt.text),
                            )
                            acc_in = s if acc_in is None else acc_in.join(s)
                    return acc_in if acc_in is not None else base_state.copy()

                out = entry.copy()
                if self._peek_op() == "do":
                    self.pos += 1
                    body_start = self.pos
                    body_end = body_start
                    if has_in and not word_tokens:
                        # Explicit empty `in` list guarantees zero iterations.
                        self._skip_to_stop(frozenset({"done"}))
                        body_end = self.pos
                    else:
                        loop_state = apply_for_var(entry)
                        loop_exits_for: list[_GuardEnvState] = [entry.copy()]
                        self.loop_depth += 1
                        try:
                            for _ in range(16):
                                self.budget.step()
                                self.pos = body_start
                                brk_mark = len(self.break_events)
                                cnt_mark = len(self.continue_events)
                                reason, body_out = self.eval_list(
                                    loop_state.copy(), stop_ops=frozenset({"done"})
                                )
                                if reason is not None:
                                    return reason, state
                                body_end = self.pos
                                new_brks = self.break_events[brk_mark:]
                                del self.break_events[brk_mark:]
                                new_cnts = self.continue_events[cnt_mark:]
                                del self.continue_events[cnt_mark:]
                                iter_next = body_out
                                for lvl, st in new_brks:
                                    if lvl <= 1:
                                        loop_exits_for.append(st)
                                    else:
                                        self.break_events.append((lvl - 1, st))
                                for lvl, st in new_cnts:
                                    if lvl <= 1:
                                        iter_next = _join_opt(iter_next, st)
                                    else:
                                        self.continue_events.append((lvl - 1, st))
                                if iter_next is None:
                                    break
                                loop_exits_for.append(iter_next)
                                next_iter = apply_for_var(iter_next)
                                next_state = loop_state.join(iter_next).join(next_iter)
                                if next_state == loop_state:
                                    break
                                loop_state = next_state
                        finally:
                            self.loop_depth -= 1
                        out = loop_exits_for[0]
                        for ex in loop_exits_for[1:]:
                            out = out.join(ex)
                    self.pos = body_end
                if self._peek_op() == "done":
                    self.pos += 1
                redir_reason = self._consume_trailing_redirs(entry)
                return redir_reason, out

            if op == "case":
                self.pos += 1
                entry = state.copy()
                out = entry.copy()
                arm_in = entry.copy()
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
                            reason = self._eval_subs(pat.substitutions, arm_in)
                            if reason is not None:
                                return reason, state
                    if self._peek_op() == ")":
                        self.pos += 1
                        reason, arm_out = self.eval_list(
                            arm_in.copy(), stop_ops=frozenset({";;", ";&", ";;&", "esac"})
                        )
                        if reason is not None:
                            return reason, state
                        if arm_out is not None:
                            out = out.join(arm_out)
                        term = self._peek_op()
                        if term == ";;":
                            self.pos += 1
                            arm_in = entry.copy()
                        elif term in {";&", ";;&"}:
                            self.pos += 1
                            arm_in = arm_in.join(arm_out) if arm_out is not None else entry.copy()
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
            self._define_function(state, fn_name, body)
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
            self._define_function(state, fn_name, body)
            return None, state

        # Assignment-only command: apply assignments left-to-right, evaluating each
        # assignment's substitutions and expansions against the state produced by earlier ones.
        if seg.tokens and _is_assignment_only_segment(seg.tokens):
            redir_subs: list[str] = []
            k = 0
            while k < len(seg.tokens):
                raw_tok = seg.tokens[k]
                if raw_tok.is_redir:
                    if k + 1 < len(seg.tokens):
                        redir_subs.extend(seg.tokens[k + 1].substitutions)
                    k += 2
                    continue
                reason = self._eval_subs(raw_tok.substitutions, state)
                if reason is not None:
                    return reason, state
                exp_variants = _expand_token_variants([raw_tok], state, self.budget)
                if len(exp_variants) == 1 and exp_variants[0]:
                    etok = exp_variants[0][0]
                    m = SHELL_ASSIGN_RE.match(etok.text)
                    if m:
                        _apply_var_assignment(
                            state,
                            m.group(1),
                            m.group(3),
                            append=(m.group(2) == "+="),
                            value_unknown=_token_value_is_unknown(etok, m.group(3)),
                        )
                elif exp_variants:
                    merged_assign: _GuardEnvState | None = None
                    for ev in exp_variants:
                        s_branch = state.copy()
                        if ev:
                            etok = ev[0]
                            m = SHELL_ASSIGN_RE.match(etok.text)
                            if m:
                                _apply_var_assignment(
                                    s_branch,
                                    m.group(1),
                                    m.group(3),
                                    append=(m.group(2) == "+="),
                                    value_unknown=_token_value_is_unknown(etok, m.group(3)),
                                )
                        merged_assign = (
                            s_branch
                            if merged_assign is None
                            else merged_assign.join(s_branch)
                        )
                    if merged_assign is not None:
                        state.copy_from(merged_assign)
                k += 1
            all_redir_subs = tuple(redir_subs) + seg.heredoc_substitutions
            reason = self._eval_subs(all_redir_subs, state)
            if reason is not None:
                return reason, state
            return None, state

        # Command with a command word: ordinary argument & redirection substitutions
        # expand BEFORE prefix assignments; prefix-assignment substitutions then
        # expand left-to-right in a temporary command environment.
        prefix_tokens: list[Token] = []
        other_subs: list[str] = []
        k = 0
        in_prefix = True
        while k < len(seg.tokens):
            tok = seg.tokens[k]
            if tok.is_redir:
                if k + 1 < len(seg.tokens):
                    other_subs.extend(seg.tokens[k + 1].substitutions)
                k += 2
                continue
            if in_prefix and tok.assign_prefix_unquoted:
                prefix_tokens.append(tok)
                k += 1
                continue
            in_prefix = False
            other_subs.extend(tok.substitutions)
            k += 1
        other_subs.extend(seg.heredoc_substitutions)

        reason = self._eval_subs(tuple(other_subs), state)
        if reason is not None:
            return reason, state

        if prefix_tokens:
            prefix_env = state.copy()
            for ptok in prefix_tokens:
                reason = self._eval_subs(ptok.substitutions, prefix_env)
                if reason is not None:
                    return reason, state
                exp_p = _expand_token_variants([ptok], prefix_env, self.budget)
                if exp_p and exp_p[0]:
                    etok = exp_p[0][0]
                    m = SHELL_ASSIGN_RE.match(etok.text)
                    if m:
                        name, op, val = m.group(1), m.group(2), m.group(3)
                        _apply_var_assignment(
                            prefix_env,
                            name,
                            val,
                            append=(op == "+="),
                            force_export=True,
                            value_unknown=_token_value_is_unknown(etok, val),
                        )

        if seg.tokens:
            reason, control_flow = _segment_guard_reason(
                list(seg.tokens),
                state,
                depth=self.depth,
                call_stack=self.call_stack,
                allow_local_decl=self.allow_local_decl,
                allow_return=self.allow_return,
                loop_depth=self.loop_depth,
                heredoc_bodies=seg.heredoc_bodies,
                piped_stdin=piped_stdin,
                eval_sink=self,
                budget=self.budget,
            )
            if reason is not None:
                return reason, state
            if control_flow is not None:
                cf_kind, cf_level = control_flow
                if cf_kind == "return":
                    self.returned_states.append(state.copy())
                    return None, None
                if cf_kind == "break":
                    self.break_events.append((cf_level, state.copy()))
                    return None, None
                if cf_kind == "continue":
                    self.continue_events.append((cf_level, state.copy()))
                    return None, None
                if cf_kind == "eval_terminated":
                    return None, None
        return None, state


def _eval_command_string(
    command: str,
    initial_state: _GuardEnvState,
    depth: int = 0,
    call_stack: frozenset[tuple[str, Any]] = frozenset(),
    allow_local_decl: bool = False,
    budget: _GuardBudget | None = None,
) -> str | None:
    if not command or not command.strip():
        return None
    active_budget = budget if budget is not None else _GuardBudget()
    active_budget.step()
    items = _normalize_shell_items(tokenize_shell_units(command))
    evaluator = _GuardFlowEvaluator(
        items,
        depth=depth,
        call_stack=call_stack,
        allow_local_decl=allow_local_decl,
        allow_return=False,
        loop_depth=0,
        budget=active_budget,
    )
    reason, _ = evaluator.eval_list(initial_state)
    return reason


def guard_block_reason(
    command: str,
    depth: int = 0,
    inherited_migrate_vars: frozenset[str] = frozenset(),
    initial_allexport: bool = False,
    inherited_functions: dict[str, frozenset[tuple[ShellItem, ...]]] | None = None,
    positional_args: tuple[str, ...] = (),
    arg0: str | None = None,
    inherited_var_values: dict[str, frozenset[str | None]] | None = None,
    budget: _GuardBudget | None = None,
) -> str | None:
    if not command or not command.strip():
        return None
    active_budget = budget if budget is not None else _GuardBudget()
    funcs = dict(inherited_functions) if inherited_functions else {}
    var_vals = dict(inherited_var_values) if inherited_var_values else {}
    marked = set(inherited_migrate_vars) | set(var_vals.keys())
    try:
        _check_pos_args_bounds(positional_args)
        state = _GuardEnvState(
            exported_migrate_vars=set(inherited_migrate_vars),
            shell_migrate_vars=set(inherited_migrate_vars),
            marked_for_export=marked,
            allexport=initial_allexport,
            functions=funcs,
            exported_functions=set(funcs.keys()),
            positional_arg_sets=frozenset({positional_args}),
            arg0=arg0,
            var_values=var_vals,
        )
        return _eval_command_string(command, state, depth=depth, budget=active_budget)
    except (RecursionError, _GuardLimitExceeded):
        return BD_GUARD_LIMIT_BLOCK_MESSAGE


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
