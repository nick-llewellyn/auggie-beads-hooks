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
import fnmatch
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
    "doas": {"-C", "-a", "-u"},
    "env": {"-u", "-C", "-S", "-P", "-a"},
    "exec": {"-a"},
    "nice": {"-n"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "sudo": {"-u", "-g", "-C", "-D", "-R", "-a", "-c", "-h", "-p", "-r", "-t", "-T", "-U"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
}
DOAS_SHORT_VAL_FLAGS = frozenset({"C", "a", "u"})
STDBUF_SHORT_VAL_FLAGS = frozenset({"i", "o", "e"})
STDBUF_LONG_VAL_FLAGS = frozenset({"--input", "--output", "--error"})
XARGS_SHORT_VAL_FLAGS = frozenset({"a", "d", "E", "I", "J", "L", "n", "P", "R", "S", "s"})
XARGS_LONG_VAL_FLAGS = frozenset(
    {
        "--arg-file",
        "--delimiter",
        "--eof",
        "--max-args",
        "--max-chars",
        "--max-procs",
        "--replace",
    }
)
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
WRAPPER_COMMANDS = {
    "env",
    "command",
    "doas",
    "exec",
    "nohup",
    "stdbuf",
    "time",
    "nice",
    "sudo",
    "timeout",
}
TRACKED_BUILTINS = frozenset(
    {
        "export",
        "readonly",
        "declare",
        "typeset",
        "local",
        "unset",
        "set",
        "shift",
        "eval",
        "read",
        "printf",
        "let",
        "return",
        "break",
        "continue",
        "builtin",
        "time",
    }
)
SHELL_COMMANDS = {"sh", "bash", "zsh", "dash"}
CONTROL_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "coproc"}

SHELL_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$", re.DOTALL)
SHELL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
POS_PARAM_RE = re.compile(r"\$(?:\{([0-9]+|[@*])\}|([0-9]|[@*]))")
VAR_REF_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
PARAM_OR_VAR_RE = re.compile(
    r"\$(?:\{([0-9]+|[@*]|[A-Za-z_][A-Za-z0-9_]*)\}|([0-9]|[@*]|[A-Za-z_][A-Za-z0-9_]*))"
)
ARITH_ASSIGN_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*(?:<<=|>>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|=(?!=))"
    r"|([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[[^\]]*\])?\s*(?:\+\+|--)"
    r"|(?:\+\+|--)\s*([A-Za-z_][A-Za-z0-9_]*)"
)

MAX_GUARD_DEPTH = 16
MAX_RECURSIVE_CALLS = 32
MAX_GUARD_STEPS = 5000
MAX_GUARD_ARGS_COUNT = 256
MAX_GUARD_ARGS_CHARS = 16384
MAX_GUARD_TEXT_CHARS = 65536
MAX_VAR_VARIANTS = 8
MAX_POS_VARIANTS = 16
MAX_TRACKED_VARS = 64
MAX_EXPAND_COMBINATIONS = 16
_UNMODELED_STDOUT = "\x00__UNMODELED_STDOUT__"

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


def _token_parts(tok: Token) -> tuple[tuple[str, str], ...]:
    if tok.parts:
        return tok.parts
    if tok.single_quoted_dollar:
        return ((tok.text, "s"),)
    return ((tok.text, "d" if tok.quoted else "u"),)


def _token_has_expandable_dollar(tok: Token) -> bool:
    for frag, kind in _token_parts(tok):
        if kind in {"u", "d"} and "$" in frag:
            return True
    return False


def _token_has_unquoted_glob(tok: Token) -> bool:
    for frag, kind in _token_parts(tok):
        if kind == "u":
            if "*" in frag or "?" in frag or ("[" in frag and "]" in frag):
                return True
    return False


def _token_has_unquoted_brace(tok: Token) -> bool:
    if tok.is_redir or tok.assign_prefix_unquoted:
        return False
    has_open = False
    has_close = False
    for frag, kind in _token_parts(tok):
        if kind == "u":
            if "{" in frag:
                has_open = True
            if "}" in frag:
                has_close = True
    return has_open and has_close


def _token_is_unresolved(tok: Token) -> bool:
    return bool(tok.substitutions) or _token_has_expandable_dollar(tok)


def _token_is_dynamic_or_glob(tok: Token) -> bool:
    return _token_is_unresolved(tok) or _token_has_unquoted_glob(tok)


_BRACE_SEQ_RE = re.compile(r"^(-?\d+|[A-Za-z])\.\.(-?\d+|[A-Za-z])(?:\.\.(-?\d+))?$")


def _expand_brace_sequence(body: str) -> list[str] | None:
    m = _BRACE_SEQ_RE.fullmatch(body)
    if not m:
        return None
    s_raw, e_raw, step_raw = m.group(1), m.group(2), m.group(3)
    if s_raw.lstrip("-").isdigit() and e_raw.lstrip("-").isdigit():
        start_i, end_i = int(s_raw), int(e_raw)
        step = abs(int(step_raw)) if step_raw else 1
        if step == 0:
            step = 1
        direction = 1 if start_i <= end_i else -1
        count = abs(end_i - start_i) // step + 1
        if count > MAX_GUARD_ARGS_COUNT:
            raise _GuardLimitExceeded()
        return [str(v) for v in range(start_i, end_i + direction, direction * step)]
    if len(s_raw) == 1 and len(e_raw) == 1 and s_raw.isalpha() and e_raw.isalpha():
        start_c, end_c = ord(s_raw), ord(e_raw)
        step = abs(int(step_raw)) if step_raw else 1
        if step == 0:
            step = 1
        direction = 1 if start_c <= end_c else -1
        count = abs(end_c - start_c) // step + 1
        if count > MAX_GUARD_ARGS_COUNT:
            raise _GuardLimitExceeded()
        return [chr(v) for v in range(start_c, end_c + direction, direction * step)]
    return None


def _expand_braces_parts(
    parts: tuple[tuple[str, str], ...], budget: _GuardBudget
) -> list[tuple[tuple[str, str], ...]]:
    """Expand unquoted Bash brace expressions `{a,b}` / `{1..5}` preserving fragment kinds."""
    # Flatten to char-level (ch, kind) ONLY when unquoted `{` and `}` both exist.
    chars: list[tuple[str, str]] = []
    for frag, kind in parts:
        if frag == "":
            chars.append(("", kind))
        else:
            for ch in frag:
                chars.append((ch, kind))

    def _pack(seq: list[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
        out: list[tuple[str, str]] = []
        for ch, k in seq:
            if out and out[-1][1] == k:
                out[-1] = (out[-1][0] + ch, k)
            else:
                out.append((ch, k))
        return tuple(out)

    def _find_first_brace(seq: list[tuple[str, str]]) -> tuple[int, int, list[list[tuple[str, str]]]] | None:
        n = len(seq)
        for i in range(n):
            ch, k = seq[i]
            if k != "u" or ch != "{":
                continue
            # Do not treat `${...}` as brace expansion!
            if i > 0 and seq[i - 1][0] == "$" and seq[i - 1][1] == "u":
                continue
            depth = 1
            alts: list[list[tuple[str, str]]] = [[]]
            found_close = -1
            for j in range(i + 1, n):
                c2, k2 = seq[j]
                if k2 == "u" and c2 == "{" and not (j > 0 and seq[j - 1][0] == "$" and seq[j - 1][1] == "u"):
                    depth += 1
                    alts[-1].append((c2, k2))
                elif k2 == "u" and c2 == "}":
                    depth -= 1
                    if depth == 0:
                        found_close = j
                        break
                    alts[-1].append((c2, k2))
                elif k2 == "u" and c2 == "," and depth == 1:
                    alts.append([])
                else:
                    alts[-1].append((c2, k2))
            if found_close == -1:
                continue
            if len(alts) >= 2:
                return i, found_close, alts
            # Single alt: check Bash sequence `{start..end[..step]}` when all unquoted.
            if all(ck == "u" for _, ck in alts[0]):
                body_str = "".join(cc for cc, _ in alts[0])
                seq_vals = _expand_brace_sequence(body_str)
                if seq_vals is not None:
                    return i, found_close, [[(c, "u") for c in sv] for sv in seq_vals]
        return None

    def _rec(seq: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
        budget.step()
        found = _find_first_brace(seq)
        if found is None:
            return [seq]
        open_i, close_i, alts = found
        prefix = seq[:open_i]
        suffix = seq[close_i + 1 :]
        expanded_suffixes = _rec(suffix)
        out_seqs: list[list[tuple[str, str]]] = []
        for alt in alts:
            for exp_alt in _rec(alt):
                for exp_suf in expanded_suffixes:
                    combined = prefix + exp_alt + exp_suf
                    if len(combined) > MAX_GUARD_ARGS_CHARS:
                        raise _GuardLimitExceeded()
                    out_seqs.append(combined)
                    if len(out_seqs) > MAX_GUARD_ARGS_COUNT:
                        raise _GuardLimitExceeded()
        return out_seqs

    return [_pack(s) for s in _rec(chars)]


def _expand_braces_in_tokens(tokens: list[Token], budget: _GuardBudget) -> list[Token]:
    """Perform Bash unquoted brace expansion on eligible tokens before parameter expansion."""
    if not any(_token_has_unquoted_brace(t) for t in tokens):
        return tokens
    out: list[Token] = []
    prev_is_redir = False
    for tok in tokens:
        if tok.is_redir:
            out.append(tok)
            prev_is_redir = True
            continue
        is_redir_target = prev_is_redir
        prev_is_redir = False
        if is_redir_target or not _token_has_unquoted_brace(tok):
            out.append(tok)
            continue
        expanded_parts_list = _expand_braces_parts(_token_parts(tok), budget)
        if len(expanded_parts_list) == 1 and expanded_parts_list[0] == _token_parts(tok):
            out.append(tok)
            continue
        for pi, wparts in enumerate(expanded_parts_list):
            wtext = "".join(ft for ft, _ in wparts)
            wquoted = any(fk in {"d", "s"} for _, fk in wparts)
            sq_dollar = all(
                not (fk in {"u", "d"} and "$" in ft) for ft, fk in wparts
            ) and ("$" in wtext)
            out.append(
                Token(
                    wtext,
                    quoted=wquoted,
                    is_redir=False,
                    assign_prefix_unquoted=False,
                    single_quoted_dollar=sq_dollar,
                    substitutions=(tok.substitutions if pi == 0 else ()),
                    parts=wparts,
                    arith_exprs=(tok.arith_exprs if pi == 0 else ()),
                )
            )
            if len(out) > MAX_GUARD_ARGS_COUNT:
                raise _GuardLimitExceeded()
    return out


def _split_by_ifs(val: str, ifs: str | None) -> tuple[list[str], bool, bool]:
    """Split `val` according to POSIX/Bash `IFS` rules.

    `ifs=None` means default/unset IFS (`" \\t\\n"`).
    `ifs=""` disables word splitting.
    Returns `(words, had_leading_delim, had_trailing_delim)`.
    """
    if not val:
        return [], False, False
    if ifs is None:
        return val.split(), val[0] in " \t\n", val[-1] in " \t\n"
    if ifs == "":
        return [val], False, False
    ifs_ws = {c for c in ifs if c in " \t\n"}
    ifs_nonws = {c for c in ifs if c not in " \t\n"}
    ifs_all = ifs_ws | ifs_nonws
    had_lead = val[0] in ifs_all
    had_trail = val[-1] in ifs_all

    n = len(val)
    i = 0
    # Strip leading IFS whitespace.
    while i < n and val[i] in ifs_ws:
        i += 1
    words: list[str] = []
    while i < n:
        if val[i] in ifs_nonws:
            # An unquoted IFS non-whitespace delimiter starts a new (possibly empty) field.
            i += 1
            while i < n and val[i] in ifs_ws:
                i += 1
            continue
        start = i
        while i < n and val[i] not in ifs_all:
            i += 1
        words.append(val[start:i])
        while i < n and val[i] in ifs_ws:
            i += 1
        if i < n and val[i] in ifs_nonws:
            i += 1
            while i < n and val[i] in ifs_ws:
                i += 1
    return words, had_lead, had_trail


def _resolve_static_subst(
    sub_cmd: str,
    state: _GuardEnvState,
    budget: _GuardBudget,
    depth: int,
) -> str | None:
    """Resolve a simple literal command substitution (e.g. `$(printf bd)`) to its stdout."""
    if depth >= MAX_GUARD_DEPTH or not sub_cmd.strip():
        return None
    budget.step()
    raw_items = tokenize_shell_units(sub_cmd)
    segs: list[ShellSegment] = []
    for it in raw_items:
        if isinstance(it, ShellOp):
            if it.op in {";", "\n"}:
                continue
            return None
        if it.tokens or it.substitutions or it.arith_exprs:
            segs.append(it)
    if len(segs) != 1:
        return None
    outs = _extract_static_stdout(segs[0], state, budget, depth=depth + 1)
    if len(outs) == 1 and outs[0] != _UNMODELED_STDOUT:
        return outs[0].rstrip("\n")
    return None


def _replace_static_substs_in_fragment(
    frag: str,
    state: _GuardEnvState,
    budget: _GuardBudget,
    depth: int,
) -> tuple[str, bool, bool]:
    """Replace statically resolvable `$(...)` / backticks in `frag`.

    Returns `(new_frag, any_replaced, all_substs_resolved)`.
    """
    if "$(" not in frag and "`" not in frag:
        return frag, False, True
    out: list[str] = []
    i = 0
    n = len(frag)
    any_replaced = False
    all_resolved = True
    while i < n:
        ch = frag[i]
        if ch == "$" and i + 1 < n and frag[i + 1] == "(":
            if frag.startswith("$((", i):
                # Arithmetic expansion — not statically resolved here.
                depth_p = 2
                j = i + 3
                while j < n and depth_p > 0:
                    if frag[j] == "(":
                        depth_p += 1
                    elif frag[j] == ")":
                        depth_p -= 1
                    j += 1
                out.append(frag[i:j])
                i = j
                continue
            # Scan matching `)` for `$(...)`
            j = i + 2
            d = 1
            q: str | None = None
            while j < n and d > 0:
                c = frag[j]
                if q == "'":
                    if c == "'":
                        q = None
                    j += 1
                    continue
                if q == '"':
                    if c == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c == '"':
                        q = None
                    j += 1
                    continue
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c in {"'", '"'}:
                    q = c
                    j += 1
                    continue
                if c == "(":
                    d += 1
                elif c == ")":
                    d -= 1
                j += 1
            inner = frag[i + 2 : j - 1] if d == 0 else frag[i + 2 : j]
            resolved = _resolve_static_subst(inner, state, budget, depth)
            if resolved is not None:
                out.append(resolved)
                any_replaced = True
            else:
                out.append(frag[i:j])
                all_resolved = False
            i = j
            continue
        if ch == "`":
            j = i + 1
            inner_chars: list[str] = []
            while j < n:
                if frag[j] == "\\" and j + 1 < n and frag[j + 1] in {"$", "`", "\\"}:
                    inner_chars.append(frag[j + 1])
                    j += 2
                    continue
                if frag[j] == "`":
                    j += 1
                    break
                inner_chars.append(frag[j])
                j += 1
            resolved = _resolve_static_subst("".join(inner_chars), state, budget, depth)
            if resolved is not None:
                out.append(resolved)
                any_replaced = True
            else:
                out.append(frag[i:j])
                all_resolved = False
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out), any_replaced, all_resolved


def _expand_tokens_concrete(
    tokens: list[Token],
    pos_args: tuple[str, ...],
    arg0: str | None,
    var_env: dict[str, str | None],
    state: _GuardEnvState | None = None,
    budget: _GuardBudget | None = None,
    depth: int = 0,
) -> list[Token]:
    """Expand positional params, known scalar vars, and static `$(echo/printf)` per fragment."""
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

    has_ifs_key = "IFS" in var_env
    ifs_val = var_env.get("IFS") if has_ifs_key else None
    ifs_unknown = has_ifs_key and ifs_val is None
    ifs_join_sep = (
        " "
        if not has_ifs_key
        else ("" if not ifs_val else ifs_val[0])
    )

    def _expand_param_match(match: re.Match[str]) -> tuple[str, bool]:
        key = match.group(1) or match.group(2)
        if key == "@":
            return " ".join(pos_args), True
        if key == "*":
            if ifs_unknown:
                raise _GuardLimitExceeded()
            return ifs_join_sep.join(pos_args), True
        if key.isdigit():
            num = int(key)
            if num == 0:
                if arg0 is not None:
                    return arg0, True
                return match.group(0), False
            return (pos_args[num - 1] if 1 <= num <= len(pos_args) else ""), True
        if key in var_env:
            val = var_env[key]
            if val is not None:
                return val, True
        return match.group(0), False

    for tok in tokens:
        if tok.is_redir:
            expanded.append(tok)
            prev_is_redir = True
            continue
        is_redir_target = prev_is_redir
        prev_is_redir = False
        parts = _token_parts(tok)
        has_expandable = any(
            kind in {"u", "d"} and ("$" in frag or "`" in frag) for frag, kind in parts
        )
        if not has_expandable:
            _emit(tok)
            continue

        no_split_whole = tok.assign_prefix_unquoted or is_redir_target
        words: list[tuple[list[tuple[str, str]], bool]] = []
        cur_parts_buf: list[tuple[str, str]] = []
        cur_has_quoted = False
        cur_has_content = False
        all_subs_resolved = True

        def _append_frag(text_f: str, kind_f: str) -> None:
            if cur_parts_buf and cur_parts_buf[-1][1] == kind_f:
                prev_t, _ = cur_parts_buf[-1]
                cur_parts_buf[-1] = (prev_t + text_f, kind_f)
            else:
                cur_parts_buf.append((text_f, kind_f))

        def _flush_word(force: bool = False) -> None:
            nonlocal cur_parts_buf, cur_has_quoted, cur_has_content
            if force or cur_parts_buf or cur_has_quoted or cur_has_content:
                words.append((cur_parts_buf, cur_has_quoted))
                cur_parts_buf = []
                cur_has_quoted = False
                cur_has_content = False

        def _append_split_val(val: str) -> None:
            nonlocal cur_has_content
            if not val:
                return
            if ifs_unknown:
                raise _GuardLimitExceeded()
            pieces, had_lead, had_trail = _split_by_ifs(val, ifs_val if has_ifs_key else None)
            if had_lead and (cur_parts_buf or cur_has_quoted or cur_has_content):
                _flush_word()
            if pieces:
                _append_frag(pieces[0], "u")
                cur_has_content = True
                for p in pieces[1:]:
                    _flush_word()
                    _append_frag(p, "u")
                    cur_has_content = True
            if had_trail and (cur_parts_buf or cur_has_quoted or cur_has_content):
                _flush_word()

        for frag, kind in parts:
            if kind == "s":
                _append_frag(frag, "s")
                cur_has_quoted = True
                continue

            if kind == "d":
                cur_has_quoted = True
                if not no_split_whole and ("$@" in frag or "${@}" in frag):
                    # Handle double-quoted `"$@"` splitting into separate words.
                    at_re = re.compile(r"\$(?:\{@\}|@)")
                    sub_chunks = at_re.split(frag)
                    # Check if the entire token is solely `"$@"` with zero args.
                    is_sole_quoted_at = (
                        len(parts) == 1
                        and len(sub_chunks) == 2
                        and sub_chunks[0] == ""
                        and sub_chunks[1] == ""
                    )
                    if is_sole_quoted_at and not pos_args:
                        cur_has_quoted = False
                        continue
                    for ci, chunk in enumerate(sub_chunks):
                        if chunk:
                            if state is not None and budget is not None and ("$(" in chunk or "`" in chunk):
                                chunk, _, ok_sub = _replace_static_substs_in_fragment(
                                    chunk, state, budget, depth
                                )
                                if not ok_sub:
                                    all_subs_resolved = False
                            chunk = PARAM_OR_VAR_RE.sub(
                                lambda m: _expand_param_match(m)[0], chunk
                            )
                            _append_frag(chunk, "d")
                        if ci + 1 < len(sub_chunks):
                            if not pos_args:
                                pass
                            else:
                                _append_frag(pos_args[0], "d")
                                for extra_arg in pos_args[1:]:
                                    _flush_word(force=True)
                                    cur_has_quoted = True
                                    _append_frag(extra_arg, "d")
                    continue

                expanded_d = frag
                if state is not None and budget is not None and ("$(" in expanded_d or "`" in expanded_d):
                    expanded_d, _, ok_sub = _replace_static_substs_in_fragment(
                        expanded_d, state, budget, depth
                    )
                    if not ok_sub:
                        all_subs_resolved = False
                expanded_d = PARAM_OR_VAR_RE.sub(
                    lambda m: _expand_param_match(m)[0], expanded_d
                )
                if len(expanded_d) > MAX_GUARD_ARGS_CHARS:
                    raise _GuardLimitExceeded()
                _append_frag(expanded_d, "d")
                continue

            # Unquoted fragment (`kind == "u"`):
            if no_split_whole:
                expanded_u = frag
                if state is not None and budget is not None and ("$(" in expanded_u or "`" in expanded_u):
                    expanded_u, _, ok_sub = _replace_static_substs_in_fragment(
                        expanded_u, state, budget, depth
                    )
                    if not ok_sub:
                        all_subs_resolved = False
                expanded_u = PARAM_OR_VAR_RE.sub(
                    lambda m: _expand_param_match(m)[0], expanded_u
                )
                if len(expanded_u) > MAX_GUARD_ARGS_CHARS:
                    raise _GuardLimitExceeded()
                _append_frag(expanded_u, "u")
                cur_has_content = True
                continue

            # Unquoted fragment subject to IFS word splitting on expanded results only.
            # First resolve static `$(...)`/backticks while keeping unexpanded text distinct.
            work_pieces: list[tuple[str, bool]] = []  # (text, from_expansion)
            if state is not None and budget is not None and ("$(" in frag or "`" in frag):
                pos_s = 0
                # Split around `$(...)` / backticks so resolved substs get word-split.
                rep_frag, any_rep, ok_sub = _replace_static_substs_in_fragment(
                    frag, state, budget, depth
                )
                if not ok_sub:
                    all_subs_resolved = False
                if any_rep:
                    work_pieces.append((rep_frag, True))
                else:
                    work_pieces.append((frag, False))
            else:
                work_pieces.append((frag, False))

            for wp_text, wp_was_subst in work_pieces:
                if wp_was_subst:
                    # Expand any remaining `$var` inside, then word-split the whole subst result.
                    final_sub = PARAM_OR_VAR_RE.sub(
                        lambda m: _expand_param_match(m)[0], wp_text
                    )
                    if len(final_sub) > MAX_GUARD_ARGS_CHARS:
                        raise _GuardLimitExceeded()
                    _append_split_val(final_sub)
                    continue

                last_end = 0
                for m in PARAM_OR_VAR_RE.finditer(wp_text):
                    if m.start() > last_end:
                        lit = wp_text[last_end : m.start()]
                        _append_frag(lit, "u")
                        cur_has_content = True
                    key = m.group(1) or m.group(2)
                    if key in {"@", "*"}:
                        for arg in pos_args:
                            _append_split_val(arg)
                            if cur_parts_buf or cur_has_quoted or cur_has_content:
                                _flush_word()
                    else:
                        rep, did_expand = _expand_param_match(m)
                        if len(rep) > MAX_GUARD_ARGS_CHARS:
                            raise _GuardLimitExceeded()
                        if did_expand:
                            _append_split_val(rep)
                        else:
                            _append_frag(rep, "u")
                            cur_has_content = True
                    last_end = m.end()
                if last_end < len(wp_text):
                    _append_frag(wp_text[last_end:], "u")
                    cur_has_content = True

        _flush_word()

        rem_subs = () if (all_subs_resolved and tok.substitutions and state is not None) else tok.substitutions
        for wi, (wparts, wquoted) in enumerate(words):
            wtext = "".join(ft for ft, _ in wparts)
            sq_dollar = all(
                not (fk in {"u", "d"} and "$" in ft) for ft, fk in wparts
            ) and ("$" in wtext)
            _emit(
                Token(
                    wtext,
                    quoted=wquoted,
                    is_redir=False,
                    assign_prefix_unquoted=(tok.assign_prefix_unquoted if wi == 0 and len(words) == 1 else False),
                    single_quoted_dollar=sq_dollar,
                    substitutions=(rem_subs if wi == 0 else ()),
                    parts=tuple(wparts),
                    arith_exprs=(tok.arith_exprs if wi == 0 else ()),
                )
            )
    return expanded


def _expand_token_variants(
    tokens: list[Token],
    state: _GuardEnvState,
    budget: _GuardBudget,
    depth: int = 0,
) -> list[list[Token]]:
    """Expand unquoted braces, positional params, tracked scalar vars, and static substs."""
    if not tokens:
        return [[]]
    tokens = _expand_braces_in_tokens(tokens, budget)
    needs_pos = False
    needs_ifs = False
    ref_vars: list[str] = []
    seen_vars: set[str] = set()
    has_expandable = False
    for tok in tokens:
        if tok.is_redir:
            continue
        for frag, kind in _token_parts(tok):
            if kind == "s":
                continue
            if "$" in frag or "`" in frag:
                has_expandable = True
                if kind == "u" or "$*" in frag or "${*}" in frag:
                    needs_ifs = True
                if not needs_pos and POS_PARAM_RE.search(frag):
                    needs_pos = True
                for m in VAR_REF_RE.finditer(frag):
                    vname = m.group(1) or m.group(2)
                    if vname in state.var_values and vname not in seen_vars:
                        seen_vars.add(vname)
                        ref_vars.append(vname)
    if needs_ifs and "IFS" in state.var_values and "IFS" not in seen_vars:
        seen_vars.add("IFS")
        ref_vars.append("IFS")
    if not has_expandable:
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
            exp = _expand_tokens_concrete(
                tokens, pargs, state.arg0, venv, state=state, budget=budget, depth=depth
            )
            key = tuple(exp)
            if key not in seen_tuples:
                seen_tuples.add(key)
                variants.append(exp)
    return variants


def _expand_heredoc_body(
    body: str,
    state: _GuardEnvState,
    budget: _GuardBudget,
    depth: int = 0,
) -> tuple[str, ...]:
    """Expand an unquoted heredoc body using the parent shell's positional/scalar state."""
    if not body or ("$" not in body and "`" not in body and "\\" not in body):
        return (body,)
    # Parse heredoc body into literal ("s") and expandable ("d") fragments respecting `\$`/`\\`/`\``/`\n`.
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n and body[i + 1] in {"$", "`", "\\", "\n"}:
            if buf:
                parts.append(("".join(buf), "d"))
                buf.clear()
            if body[i + 1] != "\n":
                parts.append((body[i + 1], "s"))
            i += 2
            continue
        buf.append(ch)
        i += 1
    if buf:
        parts.append(("".join(buf), "d"))
    synth = Token(body, quoted=True, parts=tuple(parts))
    # Wrap as a redirection target so `"$@"` does not word-split inside a heredoc.
    variants = _expand_token_variants(
        [Token("<<<", is_redir=True), synth], state, budget, depth=depth
    )
    out: list[str] = []
    seen: set[str] = set()
    for v in variants:
        text = v[1].text if len(v) >= 2 else body
        if text not in seen:
            seen.add(text)
            out.append(text)
    return tuple(out)


def _parse_redir_op(redir_text: str) -> tuple[int | None, str]:
    i = 0
    while i < len(redir_text) and redir_text[i].isdigit():
        i += 1
    fd = int(redir_text[:i]) if i > 0 else None
    return fd, redir_text[i:]


def _has_fallible_redir(tokens: list[Token]) -> bool:
    """Return True if `tokens` contains any redirection that could fail at runtime."""
    k = 0
    while k < len(tokens):
        tok = tokens[k]
        if not tok.is_redir:
            k += 1
            continue
        fd, op = _parse_redir_op(tok.text)
        target = tokens[k + 1].text if k + 1 < len(tokens) else ""
        if op in {"<<", "<<-", "<<<"}:
            k += 2
            continue
        if op in {"<", ">", ">>", ">|"} and target == "/dev/null":
            k += 2
            continue
        if op == ">&" and target in {"1", "2"} and (fd is None or fd in {1, 2}):
            k += 2
            continue
        if op == "<&" and target == "0" and (fd is None or fd == 0):
            k += 2
            continue
        return True
    return False


def _resolve_effective_stdin(
    tokens: list[Token],
    heredoc_bodies: tuple[str, ...],
    piped_stdin: str | None,
    target_fd: int = 0,
    heredoc_quoted: tuple[bool, ...] = (),
    state: _GuardEnvState | None = None,
    budget: _GuardBudget | None = None,
    depth: int = 0,
) -> tuple[tuple[str, ...], bool]:
    """Resolve effective stdin text variants for `target_fd` in redirection order.

    Returns `(stdin_variants, is_known_empty_devnull)` so callers can distinguish
    `< /dev/null` (known empty) from `< somefile` (unknown) and expand unquoted
    heredocs using the parent shell state.
    """
    eff_stdins: tuple[str, ...] = (piped_stdin,) if (target_fd == 0 and piped_stdin is not None) else ()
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
            is_quoted = heredoc_quoted[hd_idx] if hd_idx < len(heredoc_quoted) else True
            hd_idx += 1
            if (0 if fd is None else fd) == target_fd:
                if not is_quoted and state is not None and budget is not None:
                    eff_stdins = _expand_heredoc_body(body, state, budget, depth=depth)
                else:
                    eff_stdins = (body,)
                is_devnull = False
        elif op == "<<<":
            if (0 if fd is None else fd) == target_fd:
                eff_stdins = (target,)
                is_devnull = False
        elif op in {"<", "<&", "<>"}:
            if (0 if fd is None else fd) == target_fd:
                if op == "<&" and target == str(target_fd):
                    pass
                else:
                    eff_stdins = ()
                    is_devnull = op == "<" and target == "/dev/null"
        k += 2
    return eff_stdins, is_devnull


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


def _decode_shell_escapes(text: str, *, mode: str) -> tuple[str | None, bool]:
    """Decode `printf` format/``%b`` or `echo -e` backslash escapes accurately.

    `mode` is one of `"printf_fmt"`, `"printf_b"`, or `"echo_e"`.
    Returns `(decoded_or_None, stopped_by_backslash_c)`.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    simple = {
        "a": "\a",
        "b": "\b",
        "e": "\x1b",
        "E": "\x1b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
        "\\": "\\",
    }
    if mode == "printf_fmt":
        simple['"'] = '"'
        simple["'"] = "'"
    oct_digits = "01234567"
    hex_digits = "0123456789abcdefABCDEF"

    while i < n:
        ch = text[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append("\\")
            break
        nxt = text[i + 1]
        if nxt == "c" and mode in {"printf_b", "echo_e"}:
            return "".join(out), True
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
            continue
        if nxt == "x":
            j = i + 2
            while j < n and j < i + 4 and text[j] in hex_digits:
                j += 1
            if j > i + 2:
                out.append(chr(int(text[i + 2 : j], 16)))
                i = j
                continue
            if mode == "echo_e":
                out.append("\\x")
                i += 2
                continue
            return None, False
        if nxt in {"u", "U"}:
            max_len = 4 if nxt == "u" else 8
            j = i + 2
            while j < n and j < i + 2 + max_len and text[j] in hex_digits:
                j += 1
            if j > i + 2:
                cp = int(text[i + 2 : j], 16)
                if cp > 0x10FFFF:
                    return None, False
                out.append(chr(cp))
                i = j
                continue
            if mode == "echo_e":
                out.append("\\" + nxt)
                i += 2
                continue
            return None, False
        if nxt in oct_digits:
            if mode == "printf_fmt":
                # Up to 3 octal digits: `\NNN`
                j = i + 1
                while j < n and j < i + 4 and text[j] in oct_digits:
                    j += 1
                out.append(chr(int(text[i + 1 : j], 8) & 0xFF))
                i = j
                continue
            if nxt == "0":
                # `\0` followed by 0..3 octal digits in both `echo -e` and `printf %b`
                j = i + 2
                while j < n and j < i + 5 and text[j] in oct_digits:
                    j += 1
                val = int(text[i + 2 : j], 8) if j > i + 2 else 0
                out.append(chr(val & 0xFF))
                i = j
                continue
            if mode == "printf_b":
                # Bash `printf '%b'` also accepts 1..3 octal digits without leading `0`
                j = i + 1
                while j < n and j < i + 4 and text[j] in oct_digits:
                    j += 1
                out.append(chr(int(text[i + 1 : j], 8) & 0xFF))
                i = j
                continue
        # Literal unrecognized escape (`echo -e` / `printf` preserve backslash + char)
        out.append("\\" + nxt)
        i += 2
    return "".join(out), False


def _format_printf(fmt: str, rest: list[str]) -> str | None:
    """Evaluate a static `printf` format string (`%s`, `%b`, `%%`, and full escapes)."""
    pieces: list[tuple[str, str]] = []  # ("lit", text) | ("s", "") | ("b", "")
    buf: list[str] = []
    i = 0
    n = len(fmt)
    consumes = 0
    while i < n:
        ch = fmt[i]
        if ch == "\\":
            # Flush escape sequence via `_decode_shell_escapes`
            # Grab the backslash and up to 9 following chars so `\UHHHHHHHH` decodes cleanly.
            sub_end = i + 1
            if sub_end < n:
                if fmt[sub_end] in "01234567":
                    sub_end = min(n, i + 4)
                    while sub_end > i + 2 and fmt[sub_end - 1] not in "01234567":
                        sub_end -= 1
                elif fmt[sub_end] == "x":
                    sub_end = i + 2
                    while sub_end < n and sub_end < i + 4 and fmt[sub_end] in "0123456789abcdefABCDEF":
                        sub_end += 1
                elif fmt[sub_end] == "u":
                    sub_end = i + 2
                    while sub_end < n and sub_end < i + 6 and fmt[sub_end] in "0123456789abcdefABCDEF":
                        sub_end += 1
                elif fmt[sub_end] == "U":
                    sub_end = i + 2
                    while sub_end < n and sub_end < i + 10 and fmt[sub_end] in "0123456789abcdefABCDEF":
                        sub_end += 1
                else:
                    sub_end = i + 2
            dec, _ = _decode_shell_escapes(fmt[i:sub_end], mode="printf_fmt")
            if dec is None:
                return None
            buf.append(dec)
            i = sub_end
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
    stopped = False
    while not stopped:
        for kind, lit in pieces:
            if kind == "lit":
                chunk = lit
            else:
                raw_arg = rest[ri] if ri < len(rest) else ""
                ri += 1
                if kind == "b":
                    dec_b, stop_c = _decode_shell_escapes(raw_arg, mode="printf_b")
                    if dec_b is None:
                        return None
                    chunk = dec_b
                    if stop_c:
                        total_len += len(chunk)
                        if total_len > MAX_GUARD_TEXT_CHARS:
                            raise _GuardLimitExceeded()
                        out.append(chunk)
                        stopped = True
                        break
                else:
                    chunk = raw_arg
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
    depth: int = 0,
) -> tuple[str, ...]:
    """Extract statically known stdout strings from `echo`, `printf`, or `cat`."""
    if not isinstance(item, ShellSegment) or not item.tokens:
        return ()
    results: list[str] = []
    seen: set[str] = set()
    for toks in _expand_token_variants(list(item.tokens), state, budget, depth=depth):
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
        bypassed_func = False
        while idx < len(toks) and toks[idx].text in {"command", "builtin"}:
            bypassed_func = True
            idx += 1
            while idx < len(toks) and (toks[idx].is_redir or toks[idx].text == "--"):
                if toks[idx].is_redir:
                    idx += 2
                else:
                    idx += 1
                    break
        if idx >= len(toks):
            continue
        raw_cmd = toks[idx].text
        if "/" in raw_cmd:
            bypassed_func = True
        if not bypassed_func and raw_cmd in state.functions:
            out_candidates = [_UNMODELED_STDOUT]
            for out_str in out_candidates:
                if out_str not in seen:
                    seen.add(out_str)
                    results.append(out_str)
            continue
        cmd = os.path.basename(raw_cmd)
        args: list[Token] = []
        ak = idx + 1
        while ak < len(toks):
            if toks[ak].is_redir:
                ak += 2
                continue
            args.append(toks[ak])
            ak += 1

        out_candidates = []
        if cmd == "echo":
            j = 0
            interpret_escapes = False
            while j < len(args):
                atxt = args[j].text
                if (
                    atxt.startswith("-")
                    and len(atxt) > 1
                    and set(atxt[1:]) <= {"e", "E", "n"}
                ):
                    for ch_f in atxt[1:]:
                        if ch_f == "e":
                            interpret_escapes = True
                        elif ch_f == "E":
                            interpret_escapes = False
                    j += 1
                    continue
                break
            raw_echo = " ".join(t.text for t in args[j:])
            if interpret_escapes:
                dec_e, _ = _decode_shell_escapes(raw_echo, mode="echo_e")
                out_candidates.append(dec_e if dec_e is not None else _UNMODELED_STDOUT)
            else:
                out_candidates.append(raw_echo)
        elif cmd == "printf":
            j = 0
            if j < len(args) and (args[j].text == "-v" or args[j].text.startswith("-v")):
                continue
            if j < len(args) and args[j].text == "--":
                j += 1
            if j < len(args):
                fmt = args[j].text
                rest = [t.text for t in args[j + 1 :]]
                formatted = _format_printf(fmt, rest)
                out_candidates.append(formatted if formatted is not None else _UNMODELED_STDOUT)
        elif cmd == "cat":
            j = 0
            unmodeled_cat_flag = False
            while j < len(args):
                if args[j].text == "--":
                    j += 1
                    break
                if args[j].text == "-u":
                    j += 1
                    continue
                if args[j].text.startswith("-") and len(args[j].text) > 1:
                    unmodeled_cat_flag = True
                    j += 1
                    continue
                break
            operands = [t.text for t in args[j:]]
            if unmodeled_cat_flag:
                out_candidates.append(_UNMODELED_STDOUT)
            elif not operands or all(op == "-" for op in operands):
                eff_stdins, _ = _resolve_effective_stdin(
                    toks,
                    item.heredoc_bodies,
                    piped_stdin,
                    target_fd=0,
                    heredoc_quoted=item.heredoc_quoted,
                    state=state,
                    budget=budget,
                    depth=depth,
                )
                out_candidates.extend(eff_stdins)
            elif all(op == "/dev/null" for op in operands):
                out_candidates.append("")
            else:
                out_candidates.append(_UNMODELED_STDOUT)
        else:
            # Unsupported stdout producer (e.g. `tr`, `tee`, `sed`, `awk`):
            # mark stdout as unknown so downstream shell consumers fail closed.
            out_candidates.append(_UNMODELED_STDOUT)
        for out_str in out_candidates:
            if out_str not in seen:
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
    return bool(tok.substitutions) or _token_has_expandable_dollar(tok)


def _apply_arith_side_effects(arith_exprs: tuple[str, ...], state: _GuardEnvState) -> None:
    """Apply conservative side effects for arithmetic assignments (`$((...))`, `((...))`, `let`)."""
    for expr in arith_exprs:
        if not expr:
            continue
        for m in ARITH_ASSIGN_RE.finditer(expr):
            vname = m.group(1) or m.group(2) or m.group(3)
            if vname:
                _apply_var_assignment(state, vname, "1", value_unknown=True)


def _extract_param_assigns_from_text(text: str) -> list[tuple[str, str, bool]]:
    """Extract `(var_name, rhs_text, is_colon_eq)` from `${NAME:=word}` / `${NAME=word}`."""
    if "${" not in text:
        return []
    out: list[tuple[str, str, bool]] = []
    i = 0
    n = len(text)
    while i < n:
        idx = text.find("${", i)
        if idx == -1:
            break
        j = idx + 2
        name_start = j
        while j < n and (text[j].isalnum() or text[j] == "_"):
            j += 1
        vname = text[name_start:j]
        if not vname or not SHELL_IDENT_RE.fullmatch(vname):
            i = idx + 2
            continue
        is_colon_eq = False
        if j + 1 < n and text[j : j + 2] == ":=":
            is_colon_eq = True
            rhs_start = j + 2
        elif j < n and text[j] == "=":
            rhs_start = j + 1
        else:
            i = j
            continue
        # Scan matching `}` respecting nested `${...}`, escapes, and quotes.
        depth = 1
        k = rhs_start
        q: str | None = None
        while k < n and depth > 0:
            c = text[k]
            if q == "'":
                if c == "'":
                    q = None
                k += 1
                continue
            if q == '"':
                if c == "\\" and k + 1 < n:
                    k += 2
                    continue
                if c == '"':
                    q = None
                k += 1
                continue
            if c == "\\" and k + 1 < n:
                k += 2
                continue
            if c in {"'", '"'}:
                q = c
                k += 1
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        rhs = text[rhs_start:k]
        # Recursively check nested `${...}` inside RHS before outer assignment.
        if "${" in rhs:
            out.extend(_extract_param_assigns_from_text(rhs))
        out.append((vname, rhs, is_colon_eq))
        i = k + 1
    return out


def _extract_param_assigns_from_tokens(tokens: list[Token]) -> list[tuple[str, str, bool]]:
    """Extract parameter-expansion assignments from expandable (`'u'`/`'d'`) token fragments."""
    out: list[tuple[str, str, bool]] = []
    for tok in tokens:
        if tok.is_redir:
            continue
        for frag, kind in _token_parts(tok):
            if kind in {"u", "d"} and "${" in frag:
                out.extend(_extract_param_assigns_from_text(frag))
    return out


def _apply_param_assign_side_effects(
    assigns: list[tuple[str, str, bool]], state: _GuardEnvState
) -> None:
    """Apply side effects of `${NAME:=word}` / `${NAME=word}` assignments to `state`."""
    for vname, rhs, is_colon_eq in assigns:
        if vname in state.must_readonly_vars:
            continue
        # Determine whether the assignment can take effect.
        if vname in MIGRATE_CONSENT_ENV_VARS:
            # If already definitely non-empty, neither `=` nor `:=` overwrites it.
            if vname in state.shell_migrate_vars:
                continue
            if rhs == "":
                continue
            val_unknown = "$" in rhs or "`" in rhs
            _apply_var_assignment(state, vname, rhs, value_unknown=val_unknown)
            continue

        existing = state.var_values.get(vname)
        if existing is not None:
            # Known non-empty values prevent overwrite; empty value allows `:=` but not `=`.
            if None not in existing:
                if all(v != "" for v in existing):
                    continue
                if not is_colon_eq and all(v == "" for v in existing):
                    continue
        if rhs == "":
            continue
        val_unknown = "$" in rhs or "`" in rhs
        # Strip simple surrounding quotes on literal RHS (e.g. `${x:="schema"}`).
        clean_rhs = rhs
        if len(clean_rhs) >= 2 and clean_rhs[0] == clean_rhs[-1] and clean_rhs[0] in {"'", '"'}:
            clean_rhs = clean_rhs[1:-1]
        if existing is None or (None not in existing and all(v == "" for v in existing) and is_colon_eq):
            _apply_var_assignment(state, vname, clean_rhs, value_unknown=val_unknown)
        else:
            branch = state.copy()
            _apply_var_assignment(branch, vname, clean_rhs, value_unknown=val_unknown)
            state.copy_from(state.join(branch))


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
            if tok.text.startswith("--"):
                # `unset` does not accept long options; preserve state on error.
                return
            if tok.text.startswith("-") and len(tok.text) > 1:
                flags = tok.text[1:]
                if not set(flags) <= {"f", "v"}:
                    # Invalid or unsupported option (e.g. `-Z`, `-n`): preserve incoming state.
                    return
                if "f" in flags:
                    is_func = True
                if "v" in flags:
                    is_var = True
                k += 1
                continue
            break
        if is_func and is_var:
            return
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
                        elif tok.text == "IFS":
                            state.var_values.pop("IFS", None)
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
                        if tok.text == "IFS":
                            state.var_values.pop("IFS", None)
                        elif (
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
            if tok.text.startswith("--"):
                return
            if tok.text.startswith("-") and len(tok.text) > 1:
                flags = tok.text[1:]
                if not set(flags) <= {"a", "A", "f", "p"}:
                    return
                if "f" in flags:
                    is_func = True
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
            if tok.text.startswith("--"):
                return
            if tok.text.startswith("-") and len(tok.text) > 1:
                flags = tok.text[1:]
                if not set(flags) <= {"f", "n", "p"}:
                    return
                if "n" in flags:
                    unexport = True
                if "f" in flags:
                    is_func = True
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
                    # Readonly functions can still be unexported (`export -nf`).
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
                    # Readonly variables can still have their export attribute removed (`export -n`).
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
            if tok.text.startswith("--"):
                return
            if tok.text.startswith("-") and len(tok.text) > 1:
                flags = tok.text[1:]
                if not set(flags) <= set("aAfFgiIlnprtux"):
                    return
                if "x" in flags:
                    exporting = True
                    unexport = False
                if "r" in flags:
                    mark_readonly = True
                if "g" in flags and cmd_name != "local":
                    is_global = True
                if "f" in flags or "F" in flags:
                    is_func = True
                k += 1
                continue
            if tok.text.startswith("+") and not tok.text.startswith("++") and len(tok.text) > 1:
                flags = tok.text[1:]
                if not set(flags) <= set("aAfFgiIlnprtux"):
                    return
                if "x" in flags:
                    exporting = False
                    unexport = True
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
                    # Readonly functions can still be unexported (`declare +x -f`).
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
                        # Readonly variables can still have their export attribute removed (`declare +x`).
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


def _parse_read_fields(
    raw_input: str,
    num_vars: int,
    *,
    raw_mode: bool,
    delim: str | None,
    ifs_empty: bool,
) -> list[str]:
    """Parse one `read` record respecting `-r` vs backslash escapes, continuations, and IFS."""
    sep = "\n" if delim is None else delim
    if raw_mode:
        line = raw_input if sep == "" else raw_input.split(sep, 1)[0]
        if num_vars == 1:
            return [line if ifs_empty else line.strip()]
        if ifs_empty:
            return [line] + [""] * (num_vars - 1)
        stripped = line.strip()
        parts = stripped.split(None, num_vars - 1) if stripped else []
        while len(parts) < num_vars:
            parts.append("")
        return parts

    # Non-raw mode (`read` without `-r`): handle `\<newline>` continuations and `\x` escapes.
    chars: list[tuple[str, bool]] = []  # (char, escaped)
    i = 0
    n = len(raw_input)
    while i < n:
        ch = raw_input[i]
        if ch == "\\":
            if i + 1 < n:
                nxt = raw_input[i + 1]
                if nxt == "\n":
                    # Line continuation: discard `\<newline>`
                    i += 2
                    continue
                chars.append((nxt, True))
                i += 2
                continue
            i += 1
            continue
        if sep != "" and ch == sep:
            break
        chars.append((ch, False))
        i += 1

    if ifs_empty:
        text = "".join(c for c, _ in chars)
        return [text] + [""] * (num_vars - 1)

    # Strip leading unescaped IFS whitespace.
    start = 0
    while start < len(chars) and not chars[start][1] and chars[start][0] in " \t":
        start += 1
    # Strip trailing unescaped IFS whitespace.
    end = len(chars)
    while end > start and not chars[end - 1][1] and chars[end - 1][0] in " \t":
        end -= 1
    trimmed = chars[start:end]

    if num_vars == 1:
        return ["".join(c for c, _ in trimmed)]

    fields: list[str] = []
    idx = 0
    m = len(trimmed)
    while len(fields) < num_vars - 1 and idx < m:
        buf: list[str] = []
        while idx < m and (trimmed[idx][1] or trimmed[idx][0] not in " \t"):
            buf.append(trimmed[idx][0])
            idx += 1
        fields.append("".join(buf))
        while idx < m and not trimmed[idx][1] and trimmed[idx][0] in " \t":
            idx += 1
    if idx < m:
        fields.append("".join(c for c, _ in trimmed[idx:]))
    while len(fields) < num_vars:
        fields.append("")
    return fields


def _handle_read_builtin(
    toks: list[Token],
    cmd_idx: int,
    state: _GuardEnvState,
    heredoc_bodies: tuple[str, ...],
    piped_stdin: str | None,
    leading_assigns: list[tuple[str, bool, str, bool]],
    heredoc_quoted: tuple[bool, ...] = (),
    budget: _GuardBudget | None = None,
    depth: int = 0,
) -> None:
    """Update tracked variable state for a `read` builtin invocation."""
    read_fd = 0
    read_delim: str | None = None
    raw_mode = False
    is_array = False
    unmodeled_opt = False
    k = cmd_idx + 1
    while k < len(toks):
        w = toks[k]
        if w.is_redir:
            k += 2
            continue
        if w.text == "--":
            k += 1
            break
        if w.text.startswith("--"):
            return
        if w.text.startswith("-") and len(w.text) > 1:
            flags = w.text[1:]
            fi = 0
            consumed = 1
            while fi < len(flags):
                ch = flags[fi]
                if ch == "r":
                    raw_mode = True
                    fi += 1
                    continue
                if ch in {"e", "s"}:
                    fi += 1
                    continue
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
                    elif ch in {"n", "N"}:
                        unmodeled_opt = True
                    break
                # Invalid option: preserve incoming state.
                return
            k += consumed
            continue
        break

    var_names = [t.text for t in _non_redir_tokens(toks[k:]) if SHELL_IDENT_RE.fullmatch(t.text)]
    if not var_names:
        if is_array:
            return
        var_names = ["REPLY"]

    ifs_empty = False
    custom_ifs = False
    for aname, _, aval, _ in leading_assigns:
        if aname == "IFS":
            ifs_empty = aval == ""
            if aval not in {"", " \t\n", " \t"}:
                custom_ifs = True

    eff_stdins: tuple[str, ...] = ()
    is_devnull = False
    if read_fd >= 0:
        eff_stdins, is_devnull = _resolve_effective_stdin(
            toks,
            heredoc_bodies,
            piped_stdin,
            target_fd=read_fd,
            heredoc_quoted=heredoc_quoted,
            state=state,
            budget=budget,
            depth=depth,
        )
    if not eff_stdins and is_devnull:
        eff_stdins = ("",)

    if eff_stdins and not unmodeled_opt and not custom_ifs and _UNMODELED_STDOUT not in eff_stdins:
        if len(eff_stdins) == 1:
            fields = _parse_read_fields(
                eff_stdins[0],
                len(var_names),
                raw_mode=raw_mode,
                delim=read_delim,
                ifs_empty=ifs_empty,
            )
            for vname, vval in zip(var_names, fields):
                _apply_var_assignment(state, vname, vval)
        else:
            merged: _GuardEnvState | None = None
            for sin in eff_stdins:
                branch = state.copy()
                fields = _parse_read_fields(
                    sin,
                    len(var_names),
                    raw_mode=raw_mode,
                    delim=read_delim,
                    ifs_empty=ifs_empty,
                )
                for vname, vval in zip(var_names, fields):
                    _apply_var_assignment(branch, vname, vval)
                merged = branch if merged is None else merged.join(branch)
            if merged is not None:
                state.copy_from(merged)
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


def _consume_bd_short_cluster(flag_text: str) -> tuple[bool, bool]:
    """Parse a `bd` short-flag cluster (e.g. `-qC`, `-qC/tmp`, `-qh`).

    Returns `(saw_help, consumes_next_arg)`.
    """
    if not flag_text.startswith("-") or flag_text.startswith("--") or len(flag_text) <= 1:
        return False, False
    flags = flag_text[1:]
    saw_help = False
    for fi, ch in enumerate(flags):
        if ch == "h":
            saw_help = True
        elif ch == "C":
            # `-C` takes a directory value: attached if more chars follow, else next argv.
            return saw_help, (fi + 1 >= len(flags))
    return saw_help, False


def _tokenize_xargs_default_input(text: str) -> list[str] | None:
    """Tokenize default `xargs` input honoring single/double quotes and backslash escapes.

    Returns `None` on unclosed quotes or malformed input so callers fail closed.
    """
    items: list[str] = []
    buf: list[str] = []
    in_word = False
    quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == "\n":
                # Unterminated quote before newline in xargs input.
                return None
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue
        if ch in " \t\n\r":
            if in_word:
                items.append("".join(buf))
                buf.clear()
                in_word = False
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            in_word = True
            i += 1
            continue
        if ch == "\\":
            if i + 1 < n:
                buf.append(text[i + 1])
                in_word = True
                i += 2
                continue
            return None
        buf.append(ch)
        in_word = True
        i += 1
    if quote is not None:
        return None
    if in_word:
        items.append("".join(buf))
    return items


def _is_unrelated_simple_command(tokens: list[Token], state: _GuardEnvState) -> bool:
    """Return True if `tokens` is statically known to be unrelated to `bd`, shells, or env mutation."""
    k = 0
    while k < len(tokens):
        tok = tokens[k]
        if tok.is_redir:
            k += 2
            continue
        if not tok.quoted and tok.text in CONTROL_KEYWORDS:
            k += 1
            continue
        if tok.assign_prefix_unquoted:
            return False
        if _token_is_dynamic_or_glob(tok) or _token_has_unquoted_brace(tok):
            return False
        cmd = tok.text
        base = os.path.basename(cmd)
        if (
            cmd in state.functions
            or cmd in TRACKED_BUILTINS
            or base in WRAPPER_COMMANDS
            or base in SHELL_COMMANDS
            or base in {"xargs", "find"}
        ):
            return False
        if base == "bd":
            if state.exported_migrate_vars:
                return False
            # Fast-skip `bd <safe_subcmd> ...` (e.g. `bd show "$a$b"`) when global flags
            # and subcommand are statically resolved and not `edit`/`migrate`.
            j = k + 1
            while j < len(tokens):
                t = tokens[j]
                if t.is_redir:
                    j += 2
                    continue
                if _token_is_dynamic_or_glob(t) or _token_has_unquoted_brace(t):
                    return False
                if t.text in {"-h", "--help"}:
                    return True
                if t.text == "--":
                    j += 1
                    break
                if t.text in BD_VALUE_FLAGS:
                    j += 2
                    continue
                if t.text.startswith("-") and not t.text.startswith("--") and len(t.text) > 1:
                    saw_h, takes_val = _consume_bd_short_cluster(t.text)
                    if saw_h:
                        return True
                    j += 2 if takes_val else 1
                    continue
                if t.text in BD_BOOL_FLAGS or t.text.startswith("-"):
                    j += 1
                    continue
                break
            if j >= len(tokens):
                return True
            sub_tok = tokens[j]
            if _token_is_dynamic_or_glob(sub_tok) or _token_has_unquoted_brace(sub_tok):
                return False
            return sub_tok.text not in {"edit", "migrate"}
        return True
    return False


def _pipeline_has_stdin_consumer(
    items: list[ShellItem], start_pos: int, state: _GuardEnvState
) -> bool:
    """Return True if any downstream stage of the current pipeline may consume stdin as code/args."""
    pos = start_pos
    while pos < len(items):
        op_item = items[pos]
        if not (isinstance(op_item, ShellOp) and op_item.op in {"|", "|&"}):
            break
        pos += 1
        while pos < len(items) and isinstance(items[pos], ShellOp) and items[pos].op == "\n":
            pos += 1
        if pos >= len(items):
            break
        nxt = items[pos]
        if isinstance(nxt, ShellOp):
            # Compound command (`(`, `{`, `if`, `while`, etc.) could contain `bash`/`read`.
            return True
        # Inspect command word of this pipeline stage.
        k = 0
        toks = nxt.tokens
        while k < len(toks):
            t = toks[k]
            if t.is_redir:
                k += 2
                continue
            if t.assign_prefix_unquoted:
                k += 1
                continue
            if _token_is_unresolved(t):
                return True
            cmd = t.text
            base = os.path.basename(cmd)
            if (
                cmd in state.functions
                or base in SHELL_COMMANDS
                or base in WRAPPER_COMMANDS
                or base in {"cat", "xargs", "read", "eval", "builtin"}
            ):
                return True
            break
        pos += 1
    return False


def _segment_guard_reason(
    tokens: list[Token],
    state: _GuardEnvState,
    depth: int = 0,
    call_stack: frozenset[tuple[str, Any]] = frozenset(),
    allow_local_decl: bool = False,
    allow_return: bool = False,
    loop_depth: int = 0,
    heredoc_bodies: tuple[str, ...] = (),
    heredoc_quoted: tuple[bool, ...] = (),
    piped_stdin: str | None = None,
    skip_function_name: str | None = None,
    eval_sink: _GuardFlowEvaluator | None = None,
    budget: _GuardBudget | None = None,
    pre_expanded_prefix: dict[int, list[Token]] | None = None,
) -> tuple[str | None, tuple[str, int] | None]:
    """Evaluate a simple command segment across positional/variable expansion variants."""
    active_budget = budget if budget is not None else _GuardBudget()
    active_budget.step()
    if not pre_expanded_prefix and _is_unrelated_simple_command(tokens, state):
        return None, None

    if pre_expanded_prefix:
        # Prefix assignments were already expanded sequentially left-to-right;
        # expand only non-prefix tokens against the parent `state`.
        non_prefix_indices = [i for i in range(len(tokens)) if i not in pre_expanded_prefix]
        non_prefix_raw = [tokens[i] for i in non_prefix_indices]
        non_prefix_variants = _expand_token_variants(
            non_prefix_raw, state, active_budget, depth=depth
        )
        prefix_combos: list[dict[int, Token]] = [{}]
        for pidx in sorted(pre_expanded_prefix):
            next_combos: list[dict[int, Token]] = []
            for combo in prefix_combos:
                for ptok in pre_expanded_prefix[pidx]:
                    if len(next_combos) >= MAX_EXPAND_COMBINATIONS:
                        raise _GuardLimitExceeded()
                    c = dict(combo)
                    c[pidx] = ptok
                    next_combos.append(c)
            prefix_combos = next_combos
        if len(prefix_combos) * len(non_prefix_variants) > MAX_EXPAND_COMBINATIONS:
            raise _GuardLimitExceeded()
        variants: list[list[Token]] = []
        for pcombo in prefix_combos:
            for np_toks in non_prefix_variants:
                # Reassemble prefix tokens before expanded non-prefix tokens,
                # preserving any leading redirections in relative order.
                combined: list[Token] = []
                np_it = iter(np_toks)
                consumed_np = False
                for orig_i in range(len(tokens)):
                    if orig_i in pcombo:
                        combined.append(pcombo[orig_i])
                    elif not consumed_np:
                        # Remaining expanded non-prefix tokens follow once prefix ends,
                        # except leading redir pairs before the first command word.
                        if tokens[orig_i].is_redir:
                            try:
                                combined.append(next(np_it))
                                combined.append(next(np_it))
                            except StopIteration:
                                pass
                        elif orig_i > 0 and tokens[orig_i - 1].is_redir:
                            continue
                        else:
                            combined.extend(np_it)
                            consumed_np = True
                if not consumed_np:
                    combined.extend(np_it)
                variants.append(combined)
    else:
        variants = _expand_token_variants(list(tokens), state, active_budget, depth=depth)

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
            heredoc_quoted=heredoc_quoted,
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
            heredoc_quoted=heredoc_quoted,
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
    heredoc_quoted: tuple[bool, ...] = (),
    piped_stdin: str | None = None,
    skip_function_name: str | None = None,
    eval_sink: _GuardFlowEvaluator | None = None,
    budget: _GuardBudget | None = None,
) -> tuple[str | None, tuple[str, int] | None]:
    """Evaluate an already-expanded simple command segment; return `(block_reason, control_flow)`."""
    active_budget = budget if budget is not None else _GuardBudget()
    active_budget.step()
    toks = list(toks)
    fallible_redir = _has_fallible_redir(toks)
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

            call_stdins, _ = _resolve_effective_stdin(
                toks,
                heredoc_bodies,
                piped_stdin,
                target_fd=0,
                heredoc_quoted=heredoc_quoted,
                state=state,
                budget=active_budget,
                depth=depth,
            )
            call_key = (fn_name, (call_state.signature(), call_stdins))
            if call_key in call_stack:
                return None, None
            if len(call_stack) >= MAX_RECURSIVE_CALLS:
                return BD_GUARD_LIMIT_BLOCK_MESSAGE, None

            bodies = state.functions[fn_name]
            exit_states: list[_GuardEnvState] = []
            fallback_cf: tuple[str, int] | None = None
            all_paths_transferred = True
            next_stack = call_stack | {call_key}
            fn_stdin_choices: tuple[str | None, ...] = call_stdins if call_stdins else (None,)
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
                        heredoc_quoted=heredoc_quoted,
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
                for fn_stdin in fn_stdin_choices:
                    sub_eval = _GuardFlowEvaluator(
                        list(body),
                        depth=depth,
                        call_stack=next_stack,
                        allow_local_decl=True,
                        allow_return=True,
                        loop_depth=0,
                        budget=active_budget,
                        inherited_stdin=fn_stdin,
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

            if fallible_redir:
                exit_states.append(caller_snapshot)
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
                if base == "doas":
                    if w.text.startswith("-") and not w.text.startswith("--") and len(w.text) > 1:
                        flags = w.text[1:]
                        fi = 0
                        consumed = 1
                        while fi < len(flags):
                            if flags[fi] in DOAS_SHORT_VAL_FLAGS:
                                if fi + 1 >= len(flags) and idx + 1 < len(toks):
                                    consumed = 2
                                break
                            fi += 1
                        idx += consumed
                        continue
                    if w.text.startswith("--"):
                        idx += 1
                        continue
                    break
                if base == "stdbuf":
                    if w.text in {"--help", "--version"}:
                        cmd_query_only = True
                        idx += 1
                        continue
                    if w.text in STDBUF_LONG_VAL_FLAGS:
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
                            if flags[fi] in STDBUF_SHORT_VAL_FLAGS:
                                if fi + 1 >= len(flags) and idx + 1 < len(toks):
                                    consumed = 2
                                break
                            fi += 1
                        idx += consumed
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

        if base == "xargs":
            if depth >= MAX_GUARD_DEPTH:
                return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
            xargs_j = idx + 1
            replace_str: str | None = None
            null_delim = False
            custom_delim: str | None = None
            no_run_if_empty = False
            max_args: int | None = None
            max_lines: int | None = None
            has_max_chars = False
            bad_batch_opt = False
            xargs_query_only = False
            while xargs_j < len(toks):
                w = toks[xargs_j]
                if w.is_redir:
                    xargs_j += 2
                    continue
                if w.text == "--":
                    xargs_j += 1
                    break
                if w.text in {"--help", "--version"}:
                    xargs_query_only = True
                    xargs_j += 1
                    continue
                if w.text in {"--null", "-0"}:
                    null_delim = True
                    xargs_j += 1
                    continue
                if w.text in {"--no-run-if-empty", "-r"}:
                    no_run_if_empty = True
                    xargs_j += 1
                    continue
                if w.text == "--replace":
                    replace_str = "{}"
                    xargs_j += 1
                    continue
                if w.text.startswith("--replace="):
                    replace_str = w.text.split("=", 1)[1] or "{}"
                    xargs_j += 1
                    continue
                if w.text == "--delimiter":
                    if xargs_j + 1 < len(toks):
                        custom_delim = toks[xargs_j + 1].text
                    xargs_j += 2
                    continue
                if w.text.startswith("--delimiter="):
                    custom_delim = w.text.split("=", 1)[1]
                    xargs_j += 1
                    continue
                if w.text == "--max-args" or w.text.startswith("--max-args="):
                    raw_n = (
                        w.text.split("=", 1)[1]
                        if "=" in w.text
                        else (toks[xargs_j + 1].text if xargs_j + 1 < len(toks) else "")
                    )
                    try:
                        parsed_n = int(raw_n)
                        if parsed_n > 0:
                            max_args = parsed_n
                        else:
                            bad_batch_opt = True
                    except ValueError:
                        bad_batch_opt = True
                    xargs_j += 1 if "=" in w.text else 2
                    continue
                if w.text == "--max-lines":
                    max_lines = 1
                    xargs_j += 1
                    continue
                if w.text.startswith("--max-lines="):
                    raw_l = w.text.split("=", 1)[1]
                    try:
                        parsed_l = int(raw_l) if raw_l else 1
                        if parsed_l > 0:
                            max_lines = parsed_l
                        else:
                            bad_batch_opt = True
                    except ValueError:
                        bad_batch_opt = True
                    xargs_j += 1
                    continue
                if w.text == "--max-chars" or w.text.startswith("--max-chars="):
                    has_max_chars = True
                    xargs_j += 1 if "=" in w.text else 2
                    continue
                if w.text in XARGS_LONG_VAL_FLAGS:
                    xargs_j += 2
                    continue
                if w.text.startswith("--"):
                    xargs_j += 1
                    continue
                if w.text.startswith("-") and len(w.text) > 1:
                    flags = w.text[1:]
                    fi = 0
                    consumed = 1
                    while fi < len(flags):
                        ch = flags[fi]
                        if ch == "0":
                            null_delim = True
                            fi += 1
                            continue
                        if ch == "r":
                            no_run_if_empty = True
                            fi += 1
                            continue
                        if ch == "l":
                            # GNU `-l[max-lines]` (optional attached count; defaults to 1)
                            rest_l = flags[fi + 1 :]
                            if rest_l:
                                try:
                                    parsed_l = int(rest_l)
                                    if parsed_l > 0:
                                        max_lines = parsed_l
                                    else:
                                        bad_batch_opt = True
                                except ValueError:
                                    bad_batch_opt = True
                            else:
                                max_lines = 1
                            break
                        if ch in XARGS_SHORT_VAL_FLAGS:
                            if fi + 1 < len(flags):
                                fval = flags[fi + 1 :]
                            elif xargs_j + 1 < len(toks):
                                fval = toks[xargs_j + 1].text
                                consumed = 2
                            else:
                                fval = ""
                            if ch in {"I", "J"}:
                                replace_str = fval or "{}"
                            elif ch == "d":
                                custom_delim = fval
                            elif ch == "n":
                                try:
                                    parsed_n = int(fval)
                                    if parsed_n > 0:
                                        max_args = parsed_n
                                    else:
                                        bad_batch_opt = True
                                except ValueError:
                                    bad_batch_opt = True
                            elif ch == "L":
                                try:
                                    parsed_l = int(fval)
                                    if parsed_l > 0:
                                        max_lines = parsed_l
                                    else:
                                        bad_batch_opt = True
                                except ValueError:
                                    bad_batch_opt = True
                            elif ch == "s":
                                has_max_chars = True
                            break
                        fi += 1
                    xargs_j += consumed
                    continue
                break
            if xargs_query_only:
                return None, None
            launched_base = _non_redir_tokens(toks[xargs_j:])
            if not launched_base:
                return None, None
            child_state = _GuardEnvState(
                exported_migrate_vars=set(cmd_migrate_vars),
                shell_migrate_vars=set(cmd_migrate_vars),
                marked_for_export=set(cmd_migrate_vars) | set(cmd_exported_var_values.keys()),
                functions=dict(cmd_exported_funcs),
                exported_functions=set(cmd_exported_funcs.keys()),
                var_values=dict(cmd_exported_var_values),
            )
            # If the launched command is statically unrelated (e.g. `xargs echo` or `xargs bd show`),
            # skip input expansion — accounting for appended/replaced xargs arguments.
            dyn_tok = Token("$xargs_arg", quoted=False, parts=(("$xargs_arg", "u"),))
            if replace_str is not None:
                probe_cmd = [
                    dyn_tok if replace_str in t.text else t for t in launched_base
                ]
            else:
                probe_cmd = list(launched_base) + [dyn_tok, dyn_tok]
            if _is_unrelated_simple_command(probe_cmd, child_state):
                return None, None

            eff_stdins, is_devnull = _resolve_effective_stdin(
                toks,
                heredoc_bodies,
                piped_stdin,
                target_fd=0,
                heredoc_quoted=heredoc_quoted,
                state=state,
                budget=active_budget,
                depth=depth,
            )
            if not eff_stdins and is_devnull:
                eff_stdins = ("",)
            candidate_cmds: list[list[Token]] = []
            if eff_stdins and _UNMODELED_STDOUT not in eff_stdins and not bad_batch_opt:
                for sin in eff_stdins:
                    if replace_str is not None:
                        lines = [ln for ln in sin.splitlines() if ln.strip()]
                        if not lines:
                            if not no_run_if_empty:
                                candidate_cmds.append(list(launched_base))
                        else:
                            if len(lines) > MAX_EXPAND_COMBINATIONS:
                                raise _GuardLimitExceeded()
                            for ln in lines:
                                rep_cmd = [
                                    Token(
                                        t.text.replace(replace_str, ln),
                                        quoted=True,
                                        parts=((t.text.replace(replace_str, ln), "s"),),
                                    )
                                    if replace_str in t.text
                                    else t
                                    for t in launched_base
                                ]
                                candidate_cmds.append(rep_cmd)
                    else:
                        batches: list[list[str]] = []
                        parse_failed = False
                        if max_lines is not None and not null_delim and custom_delim is None:
                            non_empty_lines = [ln for ln in sin.splitlines() if ln.strip()]
                            for li in range(0, len(non_empty_lines), max_lines):
                                chunk_text = "\n".join(non_empty_lines[li : li + max_lines])
                                parsed_chunk = _tokenize_xargs_default_input(chunk_text)
                                if parsed_chunk is None:
                                    parse_failed = True
                                    break
                                if parsed_chunk:
                                    batches.append(parsed_chunk)
                        else:
                            if null_delim:
                                items_x: list[str] | None = [p for p in sin.split("\x00") if p]
                            elif custom_delim is not None:
                                sep_x, _ = _decode_shell_escapes(custom_delim, mode="printf_fmt")
                                items_x = [p for p in sin.split(sep_x or custom_delim) if p]
                            else:
                                items_x = _tokenize_xargs_default_input(sin)
                            if items_x is None:
                                parse_failed = True
                            elif items_x:
                                if max_args is not None:
                                    for bi in range(0, len(items_x), max_args):
                                        batches.append(items_x[bi : bi + max_args])
                                else:
                                    batches.append(items_x)
                                    if has_max_chars:
                                        # `-s` may split before any item; check single-item starts too.
                                        for single_it in items_x:
                                            batches.append([single_it])
                        if parse_failed:
                            candidate_cmds.append(list(launched_base) + [dyn_tok])
                            continue
                        if not batches:
                            if not no_run_if_empty:
                                candidate_cmds.append(list(launched_base))
                            continue
                        if len(batches) > MAX_EXPAND_COMBINATIONS:
                            raise _GuardLimitExceeded()
                        for batch in batches:
                            candidate_cmds.append(
                                list(launched_base)
                                + [Token(w, quoted=True, parts=((w, "s"),)) for w in batch]
                            )
            else:
                if replace_str is not None:
                    rep_cmd = [
                        Token(
                            t.text.replace(replace_str, "$xargs_arg"),
                            quoted=False,
                            parts=((t.text.replace(replace_str, "$xargs_arg"), "u"),),
                        )
                        if replace_str in t.text
                        else t
                        for t in launched_base
                    ]
                    candidate_cmds.append(rep_cmd)
                else:
                    candidate_cmds.append(list(launched_base) + [dyn_tok])
            for cand in candidate_cmds:
                reason_x, _ = _segment_guard_reason_expanded(
                    cand,
                    child_state.copy(),
                    depth=depth + 1,
                    call_stack=call_stack,
                    budget=active_budget,
                )
                if reason_x is not None:
                    return reason_x, None
            return None, None

        if base == "find":
            if depth >= MAX_GUARD_DEPTH:
                return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
            child_state = _GuardEnvState(
                exported_migrate_vars=set(cmd_migrate_vars),
                shell_migrate_vars=set(cmd_migrate_vars),
                marked_for_export=set(cmd_migrate_vars) | set(cmd_exported_var_values.keys()),
                functions=dict(cmd_exported_funcs),
                exported_functions=set(cmd_exported_funcs.keys()),
                var_values=dict(cmd_exported_var_values),
            )
            find_args = _non_redir_tokens(toks[idx + 1 :])
            fj = 0
            while fj < len(find_args):
                if find_args[fj].text in {"-exec", "-execdir", "-ok", "-okdir"}:
                    fj += 1
                    exec_toks: list[Token] = []
                    while fj < len(find_args) and find_args[fj].text not in {";", "+"}:
                        et = find_args[fj]
                        if "{}" in et.text:
                            rep_txt = et.text.replace("{}", "$find_arg")
                            exec_toks.append(
                                Token(rep_txt, quoted=False, parts=((rep_txt, "u"),))
                            )
                        else:
                            exec_toks.append(et)
                        fj += 1
                    if exec_toks:
                        reason_f, _ = _segment_guard_reason_expanded(
                            exec_toks,
                            child_state.copy(),
                            depth=depth + 1,
                            call_stack=call_stack,
                            budget=active_budget,
                        )
                        if reason_f is not None:
                            return reason_f, None
                fj += 1
            return None, None

        if not saw_external_wrapper and tok.text == "return" and allow_return:
            pre_state = state.copy()
            if not saw_wrapper and leading_assigns:
                for name, is_append, val, val_unknown in leading_assigns:
                    _apply_var_assignment(
                        state, name, val, append=is_append, value_unknown=val_unknown
                    )
            if fallible_redir:
                if eval_sink is not None:
                    eval_sink.returned_states.append(state.copy())
                state.copy_from(pre_state)
                return None, None
            return None, ("return", 0)

        if not saw_external_wrapper and tok.text in {"break", "continue"} and loop_depth > 0:
            pre_state = state.copy()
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
            if fallible_redir:
                if eval_sink is not None:
                    if tok.text == "break":
                        eval_sink.break_events.append((level, state.copy()))
                    else:
                        eval_sink.continue_events.append((level, state.copy()))
                state.copy_from(pre_state)
                return None, None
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
            eval_stdins, _ = _resolve_effective_stdin(
                toks,
                heredoc_bodies,
                piped_stdin,
                target_fd=0,
                heredoc_quoted=heredoc_quoted,
                state=state,
                budget=active_budget,
                depth=depth,
            )
            eval_items = _normalize_shell_items(tokenize_shell_units(eval_script))
            eval_stdin_choices: tuple[str | None, ...] = eval_stdins if eval_stdins else (None,)
            eval_fallthroughs: list[_GuardEnvState] = []
            any_cf = False
            for es in eval_stdin_choices:
                sub_eval = _GuardFlowEvaluator(
                    eval_items,
                    depth=depth + 1,
                    call_stack=call_stack,
                    allow_local_decl=allow_local_decl,
                    allow_return=allow_return,
                    loop_depth=loop_depth,
                    budget=active_budget,
                    inherited_stdin=es,
                )
                reason, fallthrough = sub_eval.eval_list(eval_state.copy())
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
                if sub_eval.returned_states or sub_eval.break_events or sub_eval.continue_events:
                    any_cf = True
                if fallthrough is not None:
                    eval_fallthroughs.append(
                        _restore_prefix_vars(caller_snapshot, fallthrough, prefix_names)
                    )
            if not eval_fallthroughs and any_cf and not fallible_redir:
                # `eval` definitely returned/broke/continued — signal unreachable fallthrough.
                return None, ("eval_terminated", 0)
            if not eval_fallthroughs:
                restored = caller_snapshot
            else:
                restored = eval_fallthroughs[0]
                for ef in eval_fallthroughs[1:]:
                    restored = restored.join(ef)
                if fallible_redir:
                    restored = caller_snapshot.join(restored)
            state.copy_from(restored)
            return None, None

        if not saw_external_wrapper and tok.text == "let":
            pre_state = state.copy() if fallible_redir else None
            let_exprs = tuple(t.text for t in _non_redir_tokens(toks[idx + 1 :]))
            _apply_arith_side_effects(let_exprs, state)
            if pre_state is not None:
                state.copy_from(pre_state.join(state))
            return None, None

        if not saw_external_wrapper and tok.text == "read":
            pre_state = state.copy() if fallible_redir else None
            _handle_read_builtin(
                toks,
                idx,
                state,
                heredoc_bodies,
                piped_stdin,
                leading_assigns,
                heredoc_quoted=heredoc_quoted,
                budget=active_budget,
                depth=depth,
            )
            if pre_state is not None:
                state.copy_from(pre_state.join(state))
            return None, None

        if not saw_external_wrapper and tok.text == "printf":
            pre_state = state.copy() if fallible_redir else None
            _handle_printf_builtin(toks, idx, state)
            if pre_state is not None:
                state.copy_from(pre_state.join(state))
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
            pre_state = state.copy() if fallible_redir else None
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
            if pre_state is not None:
                state.copy_from(pre_state.join(state))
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
                    c_stdins, _ = _resolve_effective_stdin(
                        toks,
                        heredoc_bodies,
                        piped_stdin,
                        target_fd=0,
                        heredoc_quoted=heredoc_quoted,
                        state=state,
                        budget=active_budget,
                        depth=depth,
                    )
                    for cs in c_stdins if c_stdins else (None,):
                        reason = guard_block_reason(
                            script,
                            depth=depth + 1,
                            inherited_migrate_vars=frozenset(cmd_migrate_vars),
                            initial_allexport=shell_allexport,
                            inherited_functions=child_funcs,
                            positional_args=child_pos,
                            arg0=child_arg0,
                            inherited_var_values=cmd_exported_var_values,
                            budget=active_budget,
                            inherited_stdin=cs,
                        )
                        if reason is not None:
                            return reason, None
                return None, None

            # No `-c`: if reading stdin (`bash`, `bash -s args...`), resolve the
            # effective fd-0 stdin across all redirections (including before `bash`).
            if saw_s or not operands:
                eff_stdins, _ = _resolve_effective_stdin(
                    toks,
                    heredoc_bodies,
                    piped_stdin,
                    target_fd=0,
                    heredoc_quoted=heredoc_quoted,
                    state=state,
                    budget=active_budget,
                    depth=depth,
                )
                stdin_pos = tuple(operands) if saw_s else ()
                _check_pos_args_bounds(stdin_pos)
                for eff_stdin in eff_stdins:
                    if eff_stdin == _UNMODELED_STDOUT:
                        return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
                    if not eff_stdin or not eff_stdin.strip():
                        continue
                    if len(eff_stdin) > MAX_GUARD_TEXT_CHARS or depth >= MAX_GUARD_DEPTH:
                        return BD_GUARD_LIMIT_BLOCK_MESSAGE, None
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
            pre_state = state.copy() if fallible_redir else None
            for name, is_append, val, val_unknown in leading_assigns:
                _apply_var_assignment(
                    state, name, val, append=is_append, value_unknown=val_unknown
                )
            if pre_state is not None:
                state.copy_from(pre_state.join(state))
        return None, None

    cmd_tok = toks[idx]
    is_known_bd = os.path.basename(cmd_tok.text) == "bd"
    can_be_bd_glob = (
        not is_known_bd
        and _token_has_unquoted_glob(cmd_tok)
        and fnmatch.fnmatchcase("bd", os.path.basename(cmd_tok.text))
    )
    is_unresolved_cmd = not is_known_bd and _token_is_dynamic_or_glob(cmd_tok)
    if not is_known_bd and not is_unresolved_cmd:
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
        if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
            saw_h, takes_val = _consume_bd_short_cluster(tok.text)
            if saw_h:
                return None, None
            idx += 2 if takes_val else 1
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

    subcmd_tok = toks[idx]
    subcmd = subcmd_tok.text
    rest = toks[idx + 1 :]

    if (is_known_bd or can_be_bd_glob) and _token_is_dynamic_or_glob(subcmd_tok):
        # Conservatively reject unresolved/glob `bd` subcommands unless help is requested.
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
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                saw_h, takes_val = _consume_bd_short_cluster(tok.text)
                if saw_h:
                    return None, None
                k += 2 if takes_val else 1
                continue
            k += 1
        return BD_MIGRATE_BLOCK_MESSAGE, None

    if subcmd == "edit" and (is_known_bd or can_be_bd_glob):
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
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                saw_h, takes_val = _consume_bd_short_cluster(tok.text)
                if saw_h:
                    return None, None
                k += 2 if takes_val else 1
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
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                saw_h, takes_val = _consume_bd_short_cluster(tok.text)
                if saw_h:
                    saw_help = True
                if _token_is_dynamic_or_glob(tok):
                    saw_unresolved = True
                k += 2 if takes_val else 1
                continue
            if _token_is_dynamic_or_glob(tok):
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
        hd_quoted = item.heredoc_quoted
        ariths = item.arith_exprs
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
                if toks or subs or hd_subs or hd_bodies or ariths:
                    out.append(
                        ShellSegment(
                            tuple(toks), subs, hd_subs, hd_bodies, hd_quoted, ariths
                        )
                    )
                toks = []
                subs = ()
                hd_subs = ()
                hd_bodies = ()
                hd_quoted = ()
                ariths = ()
                break
            break
        if toks or subs or hd_subs or hd_bodies or ariths:
            out.append(
                ShellSegment(tuple(toks), subs, hd_subs, hd_bodies, hd_quoted, ariths)
            )
    return out


def _is_redirect_only_segment(seg: ShellSegment) -> bool:
    """Return True if `seg` contains only redirections (e.g. after `)`, `fi`, `}`)."""
    if not seg.tokens:
        return not seg.arith_exprs and bool(seg.heredoc_bodies or seg.heredoc_substitutions)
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
        inherited_stdin: str | None = None,
    ) -> None:
        self.items = items
        self.depth = depth
        self.call_stack = call_stack
        self.allow_local_decl = allow_local_decl
        self.allow_return = allow_return
        self.loop_depth = loop_depth
        self.budget = budget if budget is not None else _GuardBudget()
        self.inherited_stdin = inherited_stdin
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

    def _skip_trailing_redirs(self) -> None:
        while self.pos < len(self.items):
            item = self.items[self.pos]
            if isinstance(item, ShellSegment) and _is_redirect_only_segment(item):
                self.pos += 1
                continue
            break

    def _peek_compound_trailing_redirs(self, open_pos: int) -> list[ShellSegment]:
        """Scan ahead past the compound command at `open_pos` and return its trailing redir segments."""
        closers = {
            "(": ")",
            "{": "}",
            "if": "fi",
            "while": "done",
            "until": "done",
            "for": "done",
            "case": "esac",
        }
        if open_pos >= len(self.items):
            return []
        first = self.items[open_pos]
        if not isinstance(first, ShellOp) or first.op not in closers:
            return []
        stack: list[str] = [closers[first.op]]
        p = open_pos + 1
        n = len(self.items)
        while p < n and stack:
            it = self.items[p]
            p += 1
            if not isinstance(it, ShellOp):
                continue
            op = it.op
            if op == stack[-1]:
                stack.pop()
                continue
            if op == ")" and stack[-1] == "esac":
                continue
            if op in closers:
                stack.append(closers[op])
        if stack:
            return []
        redirs: list[ShellSegment] = []
        while p < n:
            nxt = self.items[p]
            if isinstance(nxt, ShellSegment) and _is_redirect_only_segment(nxt):
                redirs.append(nxt)
                p += 1
                continue
            break
        return redirs

    def _prepare_compound_redirs(
        self,
        open_pos: int,
        entry: _GuardEnvState,
        eff_cmd_stdin: str | None,
    ) -> tuple[str | None, tuple[str, ...], bool]:
        """Evaluate a compound command's trailing redirections against `entry` before its body.

        Returns `(block_reason, effective_stdin_variants, has_fallible_redir)`.
        """
        redir_segs = self._peek_compound_trailing_redirs(open_pos)
        all_toks: list[Token] = []
        all_hd_bodies: list[str] = []
        all_hd_quoted: list[bool] = []
        for rseg in redir_segs:
            reason = self._eval_subs(rseg.substitutions, entry)
            if reason is not None:
                return reason, (), False
            if rseg.arith_exprs:
                _apply_arith_side_effects(rseg.arith_exprs, entry)
            p_assigns = _extract_param_assigns_from_tokens(list(rseg.tokens))
            if p_assigns:
                _apply_param_assign_side_effects(p_assigns, entry)
            exp_r = _expand_token_variants(list(rseg.tokens), entry, self.budget, depth=self.depth)
            all_toks.extend(exp_r[0] if exp_r else list(rseg.tokens))
            all_hd_bodies.extend(rseg.heredoc_bodies)
            all_hd_quoted.extend(rseg.heredoc_quoted)
        c_stdins, _ = _resolve_effective_stdin(
            all_toks,
            tuple(all_hd_bodies),
            eff_cmd_stdin,
            target_fd=0,
            heredoc_quoted=tuple(all_hd_quoted),
            state=entry,
            budget=self.budget,
            depth=self.depth,
        )
        c_fallible = _has_fallible_redir(all_toks)
        return None, c_stdins, c_fallible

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
        reason, first_state = self._eval_command(state.copy(), piped_stdin=self.inherited_stdin)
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
        saved_stdin = self.inherited_stdin
        self.allow_return = False
        self.loop_depth = 0
        last_state: _GuardEnvState | None = first_state
        if stage_item is not None and _pipeline_has_stdin_consumer(self.items, self.pos, state):
            if isinstance(stage_item, ShellOp):
                piped_stdins: tuple[str, ...] = (_UNMODELED_STDOUT,)
            else:
                piped_stdins = _extract_static_stdout(
                    stage_item,
                    state,
                    self.budget,
                    piped_stdin=saved_stdin,
                    include_stderr=(pipe_op == "|&"),
                    depth=self.depth,
                )
        else:
            piped_stdins = ()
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
                    self.inherited_stdin = ps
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
                if (
                    next_pipe_op in {"|", "|&"}
                    and next_item is not None
                    and _pipeline_has_stdin_consumer(self.items, self.pos, state)
                ):
                    if isinstance(next_item, ShellOp):
                        piped_stdins = (_UNMODELED_STDOUT,)
                    else:
                        next_stdins: list[str] = []
                        seen_stdins: set[str] = set()
                        for ps in in_stdins:
                            for out_s in _extract_static_stdout(
                                next_item,
                                state,
                                self.budget,
                                piped_stdin=ps,
                                include_stderr=(next_pipe_op == "|&"),
                                depth=self.depth,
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
            self.inherited_stdin = saved_stdin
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
        eff_cmd_stdin = piped_stdin if piped_stdin is not None else self.inherited_stdin

        if isinstance(item, ShellOp):
            op = item.op
            compound_open_pos = self.pos
            if op in {"(", "{", "if", "while", "until", "for", "case"}:
                entry = state.copy()
                redir_reason, c_stdins, c_fallible = self._prepare_compound_redirs(
                    compound_open_pos, entry, eff_cmd_stdin
                )
                if redir_reason is not None:
                    return redir_reason, state
                c_stdin_choices: tuple[str | None, ...] = c_stdins if c_stdins else (None,)
            else:
                return None, state

            if op == "(":
                self.pos += 1
                body_start = self.pos
                body_end = body_start
                saved_ret = self.allow_return
                saved_loop = self.loop_depth
                saved_stdin = self.inherited_stdin
                self.allow_return = False
                self.loop_depth = 0
                try:
                    for cs in c_stdin_choices:
                        self.pos = body_start
                        self.inherited_stdin = cs
                        reason, _ = self.eval_list(entry.copy(), stop_ops=frozenset({")"}))
                        if reason is not None:
                            return reason, state
                        body_end = self.pos
                finally:
                    self.allow_return = saved_ret
                    self.loop_depth = saved_loop
                    self.inherited_stdin = saved_stdin
                self.pos = body_end
                if self._peek_op() == ")":
                    self.pos += 1
                self._skip_trailing_redirs()
                return None, entry

            if op == "{":
                self.pos += 1
                body_start = self.pos
                body_end = body_start
                saved_stdin = self.inherited_stdin
                out: _GuardEnvState | None = None
                try:
                    for cs in c_stdin_choices:
                        self.pos = body_start
                        self.inherited_stdin = cs
                        reason, branch_out = self.eval_list(
                            entry.copy(), stop_ops=frozenset({"}"})
                        )
                        if reason is not None:
                            return reason, state
                        body_end = self.pos
                        if branch_out is not None:
                            out = branch_out if out is None else out.join(branch_out)
                finally:
                    self.inherited_stdin = saved_stdin
                self.pos = body_end
                if self._peek_op() == "}":
                    self.pos += 1
                self._skip_trailing_redirs()
                if c_fallible:
                    out = entry.join(out) if out is not None else entry.copy()
                return None, out

            if op == "if":
                self.pos += 1
                if_body_start = self.pos
                if_body_end = if_body_start
                saved_stdin = self.inherited_stdin
                all_branch_exits: list[_GuardEnvState] = []
                try:
                    for cs in c_stdin_choices:
                        self.pos = if_body_start
                        self.inherited_stdin = cs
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
                                    after_cond.copy(),
                                    stop_ops=frozenset({"elif", "else", "fi"}),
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
                        if not saw_else and not branch_exits and cond_state is not None:
                            branch_exits.append(cond_state)
                        if_body_end = self.pos
                        all_branch_exits.extend(branch_exits)
                finally:
                    self.inherited_stdin = saved_stdin
                self.pos = if_body_end
                if self._peek_op() == "fi":
                    self.pos += 1
                self._skip_trailing_redirs()
                out = None
                for b in all_branch_exits:
                    out = b if out is None else out.join(b)
                if c_fallible:
                    out = entry.join(out) if out is not None else entry.copy()
                return None, out

            if op in {"while", "until"}:
                self.pos += 1
                cond_start = self.pos
                loop_final_end = cond_start
                saved_stdin = self.inherited_stdin
                all_loop_exits: list[_GuardEnvState] = []
                any_fallthrough = False
                try:
                    for cs in c_stdin_choices:
                        self.pos = cond_start
                        self.inherited_stdin = cs
                        reason, after_cond = self.eval_list(
                            entry.copy(), stop_ops=frozenset({"do", "done"})
                        )
                        if reason is not None:
                            return reason, state
                        if after_cond is None:
                            self._skip_to_stop(frozenset({"done"}))
                            loop_final_end = self.pos
                            continue
                        any_fallthrough = True
                        loop_state = after_cond.copy()
                        loop_exits: list[_GuardEnvState] = [after_cond.copy()]
                        if self._peek_op() == "do":
                            self.pos += 1
                            body_start = self.pos
                            loop_end = body_start
                            self.loop_depth += 1
                            converged = False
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
                                        converged = True
                                        break
                                    after_body = loop_state.join(iter_next)
                                    self.pos = cond_start
                                    reason, cond_out = self.eval_list(
                                        after_body.copy(), stop_ops=frozenset({"do", "done"})
                                    )
                                    if reason is not None:
                                        return reason, state
                                    next_state = (
                                        after_body.join(cond_out)
                                        if cond_out is not None
                                        else after_body
                                    )
                                    loop_exits.append(next_state)
                                    if next_state == loop_state:
                                        converged = True
                                        break
                                    loop_state = next_state
                            finally:
                                self.loop_depth -= 1
                            if not converged:
                                raise _GuardLimitExceeded()
                            loop_final_end = loop_end
                        else:
                            loop_final_end = self.pos
                        all_loop_exits.extend(loop_exits)
                finally:
                    self.inherited_stdin = saved_stdin
                self.pos = loop_final_end
                if self._peek_op() == "done":
                    self.pos += 1
                self._skip_trailing_redirs()
                if not any_fallthrough:
                    return None, (entry.copy() if c_fallible else None)
                final_out = all_loop_exits[0]
                for ex in all_loop_exits[1:]:
                    final_out = final_out.join(ex)
                if c_fallible:
                    final_out = entry.join(final_out)
                return None, final_out

            if op == "for":
                self.pos += 1
                hdr_tokens: list[Token] = []
                hdr_arith_exprs: list[str] = []
                while self.pos < len(self.items) and self._peek_op() not in {"do", "done"}:
                    hdr = self.items[self.pos]
                    self.pos += 1
                    if isinstance(hdr, ShellSegment):
                        reason = self._eval_subs(hdr.substitutions, entry)
                        if reason is not None:
                            return reason, state
                        if hdr.arith_exprs:
                            hdr_arith_exprs.extend(hdr.arith_exprs)
                            _apply_arith_side_effects(hdr.arith_exprs, entry)
                        p_assigns = _extract_param_assigns_from_tokens(list(hdr.tokens))
                        if p_assigns:
                            _apply_param_assign_side_effects(p_assigns, entry)
                        hdr_tokens.extend(t for t in hdr.tokens if not t.is_redir)
                loop_var = hdr_tokens[0].text if hdr_tokens else ""
                has_in = len(hdr_tokens) >= 2 and hdr_tokens[1].text == "in"
                word_tokens = hdr_tokens[2:] if has_in else []

                expanded_in_variants: list[list[Token]] = (
                    _expand_token_variants(word_tokens, entry, self.budget, depth=self.depth)
                    if (has_in and word_tokens)
                    else ([[]] if has_in else [])
                )

                def apply_for_var(base_state: _GuardEnvState) -> _GuardEnvState:
                    s_base = base_state.copy()
                    if hdr_arith_exprs:
                        _apply_arith_side_effects(tuple(hdr_arith_exprs), s_base)
                    if not loop_var or not SHELL_IDENT_RE.fullmatch(loop_var):
                        return s_base
                    if not has_in:
                        non_empty_args = [
                            arg
                            for pargs in s_base.positional_arg_sets
                            for arg in pargs
                        ]
                        if non_empty_args:
                            acc: _GuardEnvState | None = None
                            for arg in non_empty_args:
                                s = s_base.copy()
                                _apply_var_assignment(s, loop_var, arg)
                                acc = s if acc is None else acc.join(s)
                            return acc if acc is not None else s_base
                        s = s_base.copy()
                        _apply_var_assignment(s, loop_var, "1", value_unknown=True)
                        return s
                    if not word_tokens:
                        return s_base
                    acc_in: _GuardEnvState | None = None
                    for wt_variant in _expand_token_variants(
                        word_tokens, s_base, self.budget, depth=self.depth
                    ):
                        for wt in wt_variant:
                            s = s_base.copy()
                            _apply_var_assignment(
                                s,
                                loop_var,
                                wt.text,
                                value_unknown=_token_value_is_unknown(wt, wt.text),
                            )
                            acc_in = s if acc_in is None else acc_in.join(s)
                    return acc_in if acc_in is not None else s_base

                out = entry.copy()
                if self._peek_op() == "do":
                    self.pos += 1
                    body_start = self.pos
                    body_end = body_start
                    if has_in and all(not wl for wl in expanded_in_variants):
                        # Every expanded word-list variant is empty: zero iterations guaranteed.
                        self._skip_to_stop(frozenset({"done"}))
                        body_end = self.pos
                    else:
                        saved_stdin = self.inherited_stdin
                        all_for_exits: list[_GuardEnvState] = [entry.copy()]
                        try:
                            for cs in c_stdin_choices:
                                self.inherited_stdin = cs
                                loop_state = apply_for_var(entry)
                                loop_exits_for: list[_GuardEnvState] = [entry.copy()]
                                self.loop_depth += 1
                                converged_for = False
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
                                            converged_for = True
                                            break
                                        loop_exits_for.append(iter_next)
                                        next_iter = apply_for_var(iter_next)
                                        next_state = loop_state.join(iter_next).join(next_iter)
                                        if next_state == loop_state:
                                            converged_for = True
                                            break
                                        loop_state = next_state
                                finally:
                                    self.loop_depth -= 1
                                if not converged_for:
                                    raise _GuardLimitExceeded()
                                all_for_exits.extend(loop_exits_for)
                        finally:
                            self.inherited_stdin = saved_stdin
                        out = all_for_exits[0]
                        for ex in all_for_exits[1:]:
                            out = out.join(ex)
                    self.pos = body_end
                if self._peek_op() == "done":
                    self.pos += 1
                self._skip_trailing_redirs()
                if c_fallible:
                    out = entry.join(out)
                return None, out

            if op == "case":
                self.pos += 1
                case_start = self.pos
                case_end = case_start
                saved_stdin = self.inherited_stdin
                out = entry.copy()
                try:
                    for cs in c_stdin_choices:
                        self.pos = case_start
                        self.inherited_stdin = cs
                        arm_in = entry.copy()
                        if self.pos < len(self.items) and isinstance(
                            self.items[self.pos], ShellSegment
                        ):
                            hdr_seg = self.items[self.pos]
                            self.pos += 1
                            reason = self._eval_subs(hdr_seg.substitutions, arm_in)
                            if reason is not None:
                                return reason, state
                            if hdr_seg.arith_exprs:
                                _apply_arith_side_effects(hdr_seg.arith_exprs, arm_in)
                            p_assigns = _extract_param_assigns_from_tokens(list(hdr_seg.tokens))
                            if p_assigns:
                                _apply_param_assign_side_effects(p_assigns, arm_in)
                        case_entry = arm_in.copy()
                        out = out.join(case_entry)
                        while self.pos < len(self.items) and self._peek_op() != "esac":
                            while self.pos < len(self.items) and self._peek_op() not in {
                                ")",
                                "esac",
                            }:
                                pat = self.items[self.pos]
                                self.pos += 1
                                if isinstance(pat, ShellSegment):
                                    reason = self._eval_subs(pat.substitutions, arm_in)
                                    if reason is not None:
                                        return reason, state
                                    if pat.arith_exprs:
                                        _apply_arith_side_effects(pat.arith_exprs, arm_in)
                                    p_assigns = _extract_param_assigns_from_tokens(
                                        list(pat.tokens)
                                    )
                                    if p_assigns:
                                        _apply_param_assign_side_effects(p_assigns, arm_in)
                            if self._peek_op() == ")":
                                self.pos += 1
                                reason, arm_out = self.eval_list(
                                    arm_in.copy(),
                                    stop_ops=frozenset({";;", ";&", ";;&", "esac"}),
                                )
                                if reason is not None:
                                    return reason, state
                                if arm_out is not None:
                                    out = out.join(arm_out)
                                term = self._peek_op()
                                if term == ";;":
                                    self.pos += 1
                                    arm_in = case_entry.copy()
                                elif term in {";&", ";;&"}:
                                    self.pos += 1
                                    arm_in = (
                                        arm_in.join(arm_out)
                                        if arm_out is not None
                                        else case_entry.copy()
                                    )
                            else:
                                break
                        case_end = self.pos
                finally:
                    self.inherited_stdin = saved_stdin
                self.pos = case_end
                if self._peek_op() == "esac":
                    self.pos += 1
                self._skip_trailing_redirs()
                if c_fallible:
                    out = entry.join(out)
                return None, out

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

        # Standalone arithmetic compound command `(( ... ))` or tokenless segment.
        if not seg.tokens:
            if seg.substitutions:
                reason = self._eval_subs(seg.substitutions, state)
                if reason is not None:
                    return reason, state
            if seg.arith_exprs:
                _apply_arith_side_effects(seg.arith_exprs, state)
            return None, state

        # Assignment-only command: apply assignments left-to-right, evaluating each
        # assignment's substitutions and expansions against the state produced by earlier ones.
        if seg.tokens and _is_assignment_only_segment(seg.tokens):
            pre_assign_state = (
                state.copy() if _has_fallible_redir(list(seg.tokens)) else None
            )
            redir_subs: list[str] = []
            redir_ariths: list[str] = []
            redir_param_assigns: list[tuple[str, str, bool]] = []
            k = 0
            while k < len(seg.tokens):
                raw_tok = seg.tokens[k]
                if raw_tok.is_redir:
                    if k + 1 < len(seg.tokens):
                        redir_subs.extend(seg.tokens[k + 1].substitutions)
                        redir_ariths.extend(seg.tokens[k + 1].arith_exprs)
                        redir_param_assigns.extend(
                            _extract_param_assigns_from_tokens([seg.tokens[k + 1]])
                        )
                    k += 2
                    continue
                reason = self._eval_subs(raw_tok.substitutions, state)
                if reason is not None:
                    return reason, state
                if raw_tok.arith_exprs:
                    _apply_arith_side_effects(raw_tok.arith_exprs, state)
                tok_p_assigns = _extract_param_assigns_from_tokens([raw_tok])
                if tok_p_assigns:
                    _apply_param_assign_side_effects(tok_p_assigns, state)
                exp_variants = _expand_token_variants(
                    [raw_tok], state, self.budget, depth=self.depth
                )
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
            for h_idx, h_body in enumerate(seg.heredoc_bodies):
                h_quoted = (
                    seg.heredoc_quoted[h_idx] if h_idx < len(seg.heredoc_quoted) else True
                )
                if not h_quoted and "${" in h_body:
                    redir_param_assigns.extend(_extract_param_assigns_from_text(h_body))
            all_redir_subs = tuple(redir_subs) + seg.heredoc_substitutions
            reason = self._eval_subs(all_redir_subs, state)
            if reason is not None:
                return reason, state
            if redir_ariths:
                _apply_arith_side_effects(tuple(redir_ariths), state)
            if redir_param_assigns:
                _apply_param_assign_side_effects(redir_param_assigns, state)
            if pre_assign_state is not None:
                state.copy_from(pre_assign_state.join(state))
            return None, state

        # Command with a command word: ordinary argument & redirection substitutions
        # expand BEFORE prefix assignments; prefix-assignment substitutions and
        # values then expand left-to-right in a temporary command environment.
        prefix_entries: list[tuple[int, Token]] = []
        other_subs: list[str] = []
        other_ariths: list[str] = []
        other_param_assigns: list[tuple[str, str, bool]] = []
        k = 0
        in_prefix = True
        while k < len(seg.tokens):
            tok = seg.tokens[k]
            if tok.is_redir:
                if k + 1 < len(seg.tokens):
                    other_subs.extend(seg.tokens[k + 1].substitutions)
                    other_ariths.extend(seg.tokens[k + 1].arith_exprs)
                    other_param_assigns.extend(
                        _extract_param_assigns_from_tokens([seg.tokens[k + 1]])
                    )
                k += 2
                continue
            if in_prefix and tok.assign_prefix_unquoted:
                prefix_entries.append((k, tok))
                k += 1
                continue
            in_prefix = False
            other_subs.extend(tok.substitutions)
            other_ariths.extend(tok.arith_exprs)
            other_param_assigns.extend(_extract_param_assigns_from_tokens([tok]))
            k += 1
        for h_idx, h_body in enumerate(seg.heredoc_bodies):
            h_quoted = seg.heredoc_quoted[h_idx] if h_idx < len(seg.heredoc_quoted) else True
            if not h_quoted and "${" in h_body:
                other_param_assigns.extend(_extract_param_assigns_from_text(h_body))
        other_subs.extend(seg.heredoc_substitutions)

        reason = self._eval_subs(tuple(other_subs), state)
        if reason is not None:
            return reason, state
        if other_ariths:
            _apply_arith_side_effects(tuple(other_ariths), state)
        if other_param_assigns:
            _apply_param_assign_side_effects(other_param_assigns, state)

        pre_expanded_prefix: dict[int, list[Token]] | None = None
        if prefix_entries:
            pre_expanded_prefix = {}
            prefix_env = state.copy()
            for pidx, ptok in prefix_entries:
                reason = self._eval_subs(ptok.substitutions, prefix_env)
                if reason is not None:
                    return reason, state
                if ptok.arith_exprs:
                    _apply_arith_side_effects(ptok.arith_exprs, prefix_env)
                    _apply_arith_side_effects(ptok.arith_exprs, state)
                p_tok_assigns = _extract_param_assigns_from_tokens([ptok])
                if p_tok_assigns:
                    _apply_param_assign_side_effects(p_tok_assigns, prefix_env)
                    _apply_param_assign_side_effects(p_tok_assigns, state)
                exp_p = _expand_token_variants(
                    [ptok], prefix_env, self.budget, depth=self.depth
                )
                expanded_toks: list[Token] = []
                merged_p: _GuardEnvState | None = None
                for ev in exp_p:
                    if not ev:
                        continue
                    etok = ev[0]
                    expanded_toks.append(etok)
                    p_branch = prefix_env.copy()
                    m = SHELL_ASSIGN_RE.match(etok.text)
                    if m:
                        name, op, val = m.group(1), m.group(2), m.group(3)
                        _apply_var_assignment(
                            p_branch,
                            name,
                            val,
                            append=(op == "+="),
                            force_export=True,
                            value_unknown=_token_value_is_unknown(etok, val),
                        )
                    merged_p = p_branch if merged_p is None else merged_p.join(p_branch)
                if expanded_toks:
                    pre_expanded_prefix[pidx] = expanded_toks
                if merged_p is not None:
                    prefix_env = merged_p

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
                heredoc_quoted=seg.heredoc_quoted,
                piped_stdin=eff_cmd_stdin,
                eval_sink=self,
                budget=self.budget,
                pre_expanded_prefix=pre_expanded_prefix,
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
    inherited_stdin: str | None = None,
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
        inherited_stdin=inherited_stdin,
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
    inherited_stdin: str | None = None,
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
        return _eval_command_string(
            command,
            state,
            depth=depth,
            budget=active_budget,
            inherited_stdin=inherited_stdin,
        )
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
