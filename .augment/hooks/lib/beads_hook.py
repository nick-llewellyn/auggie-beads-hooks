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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from shell_tokens import (
    ShellOp,
    ShellSegment,
    Token,
    _read_arith_expansion,
    _read_backtick,
    _read_paren_subst,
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
    "-R",
    "--remote",
    "--db",
    "--database",
    "--actor",
    "--dolt-auto-commit",
    "--format",
    "--mem-profile",
}
BD_SHORT_VALUE_FLAGS = frozenset({"C", "R"})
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
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "sudo": {
        "-u",
        "-g",
        "-C",
        "-D",
        "-R",
        "-a",
        "-c",
        "-h",
        "-p",
        "-r",
        "-t",
        "-T",
        "-U",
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
    },
    "time": {"-f", "--format", "-o", "--output"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
}
DOAS_SHORT_VAL_FLAGS = frozenset({"C", "a", "u"})
EXEC_SHORT_VAL_FLAGS = frozenset({"a"})
STDBUF_SHORT_VAL_FLAGS = frozenset({"i", "o", "e"})
TIME_SHORT_VAL_FLAGS = frozenset({"f", "o"})
SUDO_SHORT_VAL_FLAGS = frozenset(
    {"C", "D", "R", "T", "U", "a", "c", "g", "h", "p", "r", "t", "u"}
)
XARGS_SHORT_VAL_FLAGS = frozenset({"a", "d", "E", "I", "J", "L", "n", "P", "R", "S", "s"})
XARGS_LONG_VAL_FLAGS = frozenset(
    {"--arg-file", "--delimiter", "--eof", "--max-args", "--max-chars", "--max-procs"}
)
READ_SHORT_VAL_FLAGS = frozenset({"N", "a", "d", "i", "n", "p", "t", "u"})

WRAPPER_COMMANDS = frozenset(
    {"builtin", "command", "doas", "env", "exec", "nice", "nohup", "stdbuf", "sudo", "time", "timeout"}
)
SHELL_COMMANDS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
CONTROL_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "{", "!", "coproc"}
)
MIGRATE_CONSENT_ENV_VARS = frozenset({"BD_ALLOW_MIGRATE", "BD_ALLOW_REMOTE_MIGRATE"})

SHELL_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$", re.DOTALL)
ARITH_MIGRATE_ASSIGN_RE = re.compile(
    r"\b(?:BD_ALLOW_MIGRATE|BD_ALLOW_REMOTE_MIGRATE)\s*(?:\[[^\]]*\])?\s*"
    r"(?:<<=|>>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|=(?!=)|\+\+|--)"
    r"|(?:\+\+|--)\s*(?:BD_ALLOW_MIGRATE|BD_ALLOW_REMOTE_MIGRATE)\b"
)
PARAM_MIGRATE_ASSIGN_RE = re.compile(
    r"\$\{(?:BD_ALLOW_MIGRATE|BD_ALLOW_REMOTE_MIGRATE):?=([^}]+)\}"
)
DQ_MULTIWORD_PARAM_RE = re.compile(
    r"^(?:!|@(?![A-Za-z0-9_])|[A-Za-z_][A-Za-z0-9_]*\[@\])"
)
DYNAMIC_DOLLAR_NEXT = frozenset("_@*#?$!-{(")

MAX_GUARD_DEPTH = 6
MAX_GUARD_PARENS = 64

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

BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE = (
    "beads: unquoted or dynamic flag expansion before the 'bd' subcommand could not "
    "be verified safe against 'bd edit' or schema migrations. Quote the flag value "
    '(e.g. `bd -C "$dir" ...`) or use a literal flag instead.'
)

BD_GROUPED_VALUE_FLAG_BLOCK_MESSAGE = (
    "beads: grouped short flag with a separate dynamic argument (such as '-qC' or '-qR') "
    "is routed differently by 'bd' than separate flags and could not be verified safe "
    "against 'bd edit' or schema migrations. Split the short-flag cluster "
    '(e.g. `bd -q -C "$dir" ...` or `bd -q -R "$rem" ...`) instead.'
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
    # Beads 1.5+ orchestrator safeguard: ignore ambient BD_REMOTE / user
    # default personal remotes so workspace hooks always target the local store.
    env["BD_NO_PERSONAL_REMOTES"] = "1"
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
    """Return True if `beads_dir` holds Beads project files (matches bd 1.5.1)."""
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
#
# Guardrail scope: prevents coding agents from accidentally or autonomously
# running interactive `bd edit` or one-way schema migrations (`bd migrate
# schema`, `bd migrate --force`, `BD_ALLOW_MIGRATE`, `BD_ALLOW_REMOTE_MIGRATE`).
# Fails closed on non-clearing assignments/exports of consent variables,
# dynamic/glob/brace `bd` subcommands or `bd migrate` arguments, and excessive
# nesting depth. Deliberately does NOT emulate a full Bash runtime (e.g.
# variable/function/stdout/IFS evaluation or hostile encoding obfuscation).
# ---------------------------------------------------------------------------


def _token_parts(tok: Token) -> tuple[tuple[str, str], ...]:
    if tok.parts:
        return tok.parts
    return ((tok.text, "s" if tok.quoted else "u"),)


def _token_has_dynamic_expansion(tok: Token) -> bool:
    """Return True if `tok` contains an unescaped parameter/command expansion."""
    for chunk, mode in _token_parts(tok):
        if mode not in {"u", "d"}:
            continue
        i = 0
        n = len(chunk)
        while i < n:
            ch = chunk[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                return True
            if ch == "$" and i + 1 < n:
                nxt = chunk[i + 1]
                if nxt.isalnum() or nxt in DYNAMIC_DOLLAR_NEXT:
                    return True
            i += 1
    return False


def _token_has_unquoted_glob(tok: Token) -> bool:
    """Return True if `tok` contains an unquoted glob metacharacter (`*`, `?`, `[`)."""
    for chunk, mode in _token_parts(tok):
        if mode != "u":
            continue
        i = 0
        n = len(chunk)
        while i < n:
            ch = chunk[i]
            if ch == "\\":
                i += 2
                continue
            if ch in "*?[":
                return True
            i += 1
    return False


def _has_unquoted_brace_span(text: str) -> bool:
    """Return True if `text` contains a balanced `{...,...}` or `{... .. ...}` brace span."""
    stack: list[int] = []
    for idx, ch in enumerate(text):
        if ch == "{":
            stack.append(idx)
        elif ch == "}" and stack:
            start = stack.pop()
            inner = text[start + 1 : idx]
            if "," in inner or ".." in inner:
                return True
    return False


def _token_has_unquoted_brace(tok: Token) -> bool:
    """Return True if `tok` contains an unquoted brace-expansion candidate (`{a,b}` / `{1..3}`)."""
    buf: list[str] = []
    for chunk, mode in _token_parts(tok):
        if mode != "u":
            continue
        i = 0
        n = len(chunk)
        while i < n:
            ch = chunk[i]
            if ch == "\\":
                i += 2
                continue
            if ch == "$" and i + 1 < n and chunk[i + 1] == "{":
                i += 2
                continue
            buf.append(ch)
            i += 1
    return _has_unquoted_brace_span("".join(buf))


def _double_quoted_has_multiword_expansion(chunk: str) -> bool:
    """Return True if a double-quoted chunk contains `$@`, `${!ref}`, or array `[@]` expansion.

    Skips nested `$(...)`, `$((...))`, and backtick substitution bodies because an
    outer quoted substitution always produces a single argument and its body is
    analyzed separately via `ShellSegment.substitutions`.
    """
    i = 0
    n = len(chunk)
    while i < n:
        ch = chunk[i]
        if ch == "\\" and i + 1 < n and chunk[i + 1] in {'"', "\\", "$", "`"}:
            i += 2
            continue
        if ch == "`":
            _, i = _read_backtick(chunk, i)
            continue
        if ch == "$" and i + 1 < n:
            nxt = chunk[i + 1]
            if nxt == "(":
                if chunk.startswith("$((", i):
                    _, i, _ = _read_arith_expansion(chunk, i)
                else:
                    _, i = _read_paren_subst(chunk, i)
                continue
            if nxt == "@":
                return True
            if nxt == "{":
                end = chunk.find("}", i + 2)
                inner = chunk[i + 2 : end] if end >= 0 else chunk[i + 2 :]
                if DQ_MULTIWORD_PARAM_RE.match(inner):
                    return True
                i += 2
                continue
        i += 1
    return False


def _token_can_change_argc(tok: Token) -> bool:
    """Return True if shell expansion of `tok` can produce 0 or 2+ arguments."""
    if _token_has_unquoted_glob(tok) or _token_has_unquoted_brace(tok):
        return True
    for chunk, mode in _token_parts(tok):
        if mode == "u":
            i = 0
            n = len(chunk)
            while i < n:
                ch = chunk[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == "`":
                    return True
                if ch == "$" and i + 1 < n:
                    nxt = chunk[i + 1]
                    if nxt.isalnum() or nxt in DYNAMIC_DOLLAR_NEXT:
                        return True
                i += 1
        elif mode == "d":
            if _double_quoted_has_multiword_expansion(chunk):
                return True
    return False


def _token_is_unresolved(tok: Token) -> bool:
    return (
        _token_has_dynamic_expansion(tok)
        or _token_has_unquoted_glob(tok)
        or _token_has_unquoted_brace(tok)
    )


def _token_has_migrate_param_assign(tok: Token) -> bool:
    """Return True if `tok` has an active `${BD_ALLOW_*MIGRATE:=...}` assignment."""
    # Replace `$` inside single-quoted/escaped (`s`/`a`) chunks with a sentinel so
    # only genuinely active `$` from `u`/`d` chunks can open `${...}`, while still
    # matching quoted default values like `${BD_ALLOW_MIGRATE:='1'}`.
    buf: list[str] = []
    for chunk, mode in _token_parts(tok):
        if mode in {"u", "d"}:
            buf.append(chunk)
        else:
            buf.append(chunk.replace("$", "\x00"))
    return bool(PARAM_MIGRATE_ASSIGN_RE.search("".join(buf)))


def _arith_sets_migrate_var(expr: str) -> bool:
    """Return True if an arithmetic expression assigns a migration consent env var."""
    return bool(ARITH_MIGRATE_ASSIGN_RE.search(expr) or PARAM_MIGRATE_ASSIGN_RE.search(expr))


def _heredoc_has_migrate_assign(body: str) -> bool:
    """Return True if an unquoted heredoc body has active `${BD_ALLOW_*:=...}` or `$((...))`."""
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and i + 2 < n and body[i + 1 : i + 3] == "((":
            depth = 2
            j = i + 3
            while j < n and depth > 0:
                if body[j] == "\\":
                    j += 2
                    continue
                if body[j] == "(":
                    depth += 1
                elif body[j] == ")":
                    depth -= 1
                j += 1
            expr = body[i + 3 : j - 2] if depth == 0 else body[i + 3 :]
            if _arith_sets_migrate_var(expr):
                return True
            i = j
            continue
        if ch == "$" and i + 1 < n and body[i + 1] == "{":
            if PARAM_MIGRATE_ASSIGN_RE.match(body, i):
                return True
        i += 1
    return False


def _substitute_placeholder_token(
    tok: Token, placeholder: str, dyn_var: str, *, single_arg: bool = False
) -> Token:
    """Replace `placeholder` inside `tok` with `dyn_var`, preserving surrounding literal text.

    When `single_arg` is True (e.g. semicolon-terminated `find -exec ... \\;` or `xargs -I`/`-i`),
    the substituted placeholder is modeled in double-quoted (`"d"`) mode so it remains unresolved
    while producing exactly one argument without shell word-splitting or globbing.
    """
    if placeholder not in tok.text:
        return tok
    sub_mode = "d" if single_arg else "u"
    if tok.text == placeholder:
        return Token(dyn_var, quoted=single_arg, parts=((dyn_var, sub_mode),))
    new_parts: list[tuple[str, str]] = []
    for chunk, mode in _token_parts(tok):
        if placeholder in chunk:
            pieces = chunk.split(placeholder)
            for idx_p, piece in enumerate(pieces):
                if piece:
                    new_parts.append((piece, mode))
                if idx_p + 1 < len(pieces):
                    new_parts.append((dyn_var, sub_mode))
        elif chunk:
            new_parts.append((chunk, mode))
    return Token(
        tok.text.replace(placeholder, dyn_var),
        quoted=tok.quoted and single_arg,
        parts=tuple(new_parts),
    )


def _assign_sets_migrate_var(tok: Token) -> bool:
    """Return True if `tok` assigns a non-empty value to a migration consent env var."""
    m = SHELL_ASSIGN_RE.match(tok.text)
    if m:
        name, _op, val = m.group(1), m.group(2), m.group(3)
        if name in MIGRATE_CONSENT_ENV_VARS:
            return val != ""
    if _token_has_unquoted_brace(tok) and "BD_ALLOW_" in tok.text and "=" in tok.text:
        return True
    return False


def _is_pflag_bool_true(val: str) -> bool:
    return val.strip().lower() in {"1", "t", "true"}


def _parse_help_long_flag(text: str) -> bool | None:
    """Return True for truthy `--help`, False for falsy `--help=...`, else None."""
    if text == "--help":
        return True
    if text.startswith("--help="):
        return _is_pflag_bool_true(text.split("=", 1)[1])
    return None


def _consume_bd_short_cluster(flag_text: str) -> tuple[bool | None, bool]:
    """Parse a grouped `bd` short-flag token like `-qC`, `-qC/tmp/repo`, `-qhC`, or `-hh=false`.

    Returns `(help_state, takes_separate_value)` where `help_state` is the last-value-wins
    boolean set by `-h` before any value-taking short flag (`-C`, `-R`), or `None` if no
    `-h` appeared before a value flag.
    """
    chars = flag_text[1:]
    help_state: bool | None = None
    for i, ch in enumerate(chars):
        if ch == "h":
            rest_after = chars[i + 1 :]
            if rest_after.startswith("="):
                return _is_pflag_bool_true(rest_after[1:]), False
            help_state = True
            continue
        if ch in BD_SHORT_VALUE_FLAGS:
            return help_state, (i + 1 == len(chars))
        if i + 1 < len(chars) and chars[i + 1] == "=":
            return help_state, False
        if not ch.isalpha():
            return help_state, False
    return help_state, False


def _is_safe_attached_bd_value_flag(tok: Token) -> bool:
    """Return True if `tok` is a long `bd` value flag (`--flag=val`) with fixed-argc value.

    Short-attached dynamic values like `-R"$rem"` are intentionally rejected because
    an empty `$rem` collapses the token to bare `-R`, consuming the next word.
    """
    if _token_can_change_argc(tok):
        return False
    return tok.text.startswith("--") and "=" in tok.text and tok.text.split("=", 1)[0] in BD_VALUE_FLAGS


def _has_help_flag(args: list[Token]) -> bool:
    """Return True if pflag parsing of `args` leaves help enabled (last-value-wins) before `--`.

    Returns False if any unresolved token before `--` (except safe `--flag=value` or
    fixed-argc values of literal `BD_VALUE_FLAGS` / literal short value clusters) could
    expand to a value-taking flag or a falsy `-h=false`/`--help=false` override.
    """
    help_enabled = False
    k = 0
    while k < len(args):
        tok = args[k]
        if tok.text == "--":
            break
        help_val = _parse_help_long_flag(tok.text)
        if help_val is not None:
            if _token_can_change_argc(tok):
                return False
            help_enabled = help_val
            k += 1
            continue
        if tok.text in BD_VALUE_FLAGS:
            if k + 1 < len(args) and _token_can_change_argc(args[k + 1]):
                return False
            k += 2
            continue
        if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
            if _token_is_unresolved(tok):
                return False
            h_val, takes_val = _consume_bd_short_cluster(tok.text)
            if h_val is not None:
                help_enabled = h_val
            if takes_val:
                if k + 1 < len(args) and _token_can_change_argc(args[k + 1]):
                    return False
                k += 2
                continue
            k += 1
            continue
        if _token_is_unresolved(tok) and not _is_safe_attached_bd_value_flag(tok):
            return False
        k += 1
    return help_enabled


def _eval_bd_migrate_pflag(
    args: list[Token],
    *,
    routed_subcmd: Token | None,
    via_grouped_cluster: bool = False,
) -> str | None:
    """Evaluate `bd migrate` flags in exact pflag order after Cobra strips `routed_subcmd`."""
    help_enabled = False
    saw_force = False
    saw_unresolved = False
    saw_unresolved_before_dd = False
    after_dd = False
    first_pos: str | None = routed_subcmd.text if routed_subcmd is not None else None
    subcmd_unresolved = routed_subcmd is not None and _token_is_unresolved(routed_subcmd)

    k = 0
    while k < len(args):
        tok = args[k]
        if not after_dd and tok.text == "--":
            after_dd = True
            k += 1
            continue
        if not after_dd:
            help_val = _parse_help_long_flag(tok.text)
            if help_val is not None:
                if _token_can_change_argc(tok):
                    saw_unresolved = True
                    saw_unresolved_before_dd = True
                else:
                    help_enabled = help_val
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
                if _token_can_change_argc(tok):
                    saw_unresolved = True
                    saw_unresolved_before_dd = True
                k += 1
                continue
            if tok.text in BD_VALUE_FLAGS:
                if k + 1 < len(args) and _token_can_change_argc(args[k + 1]):
                    saw_unresolved = True
                    saw_unresolved_before_dd = True
                k += 2
                continue
            if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
                if _token_is_unresolved(tok):
                    saw_unresolved = True
                    saw_unresolved_before_dd = True
                    k += 1
                    continue
                h_val, takes_val = _consume_bd_short_cluster(tok.text)
                if h_val is not None:
                    help_enabled = h_val
                if takes_val:
                    if k + 1 < len(args) and _token_can_change_argc(args[k + 1]):
                        saw_unresolved = True
                        saw_unresolved_before_dd = True
                    k += 2
                    continue
                k += 1
                continue
            if tok.text.startswith("-"):
                if _token_is_unresolved(tok) and not _is_safe_attached_bd_value_flag(tok):
                    saw_unresolved = True
                    saw_unresolved_before_dd = True
                k += 1
                continue
        if _token_is_unresolved(tok):
            saw_unresolved = True
            if not after_dd:
                saw_unresolved_before_dd = True
        if first_pos is None:
            first_pos = tok.text
        k += 1

    if help_enabled and not saw_unresolved_before_dd and not subcmd_unresolved:
        return None
    if first_pos == "schema" or saw_force or saw_unresolved:
        return BD_MIGRATE_BLOCK_MESSAGE
    if subcmd_unresolved:
        if via_grouped_cluster:
            return BD_GROUPED_VALUE_FLAG_BLOCK_MESSAGE
        return BD_MIGRATE_BLOCK_MESSAGE
    return None


def _check_bd_migrate_args(
    args: list[Token],
    *,
    start_idx: int = 0,
    via_grouped_cluster: bool = False,
    branch_depth: int = 0,
) -> str | None:
    """Find candidate `bd migrate` subcommands (Cobra + pflag) and evaluate in original arg order."""
    k = start_idx
    n = len(args)
    deferred_reason: str | None = None
    while k < n:
        tok = args[k]
        if tok.text == "--":
            reason = _eval_bd_migrate_pflag(
                args,
                routed_subcmd=None,
                via_grouped_cluster=via_grouped_cluster,
            )
            return reason if reason is not None else deferred_reason
        if (
            _parse_help_long_flag(tok.text) is not None
            or tok.text == "--force"
            or tok.text.startswith("--force=")
        ):
            k += 1
            continue
        if tok.text in BD_VALUE_FLAGS:
            k += 2
            continue
        if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
            if _token_is_unresolved(tok):
                reason = _eval_bd_migrate_pflag(
                    args,
                    routed_subcmd=None,
                    via_grouped_cluster=via_grouped_cluster,
                )
                return reason if reason is not None else deferred_reason
            _h_val, takes_val = _consume_bd_short_cluster(tok.text)
            if takes_val:
                # Cobra's stripFlags only skips values for 2-character short flags (`-C`, `-R`),
                # so grouped clusters (`-qC`, `-qR`) leave the next word eligible as a subcommand.
                if len(tok.text) > 2 and k + 1 < n:
                    if branch_depth >= MAX_GUARD_DEPTH:
                        return BD_GUARD_LIMIT_BLOCK_MESSAGE
                    no_skip_reason = _check_bd_migrate_args(
                        args,
                        start_idx=k + 1,
                        via_grouped_cluster=True,
                        branch_depth=branch_depth + 1,
                    )
                    if no_skip_reason is not None:
                        if no_skip_reason != BD_GROUPED_VALUE_FLAG_BLOCK_MESSAGE:
                            return no_skip_reason
                        if deferred_reason is None:
                            deferred_reason = no_skip_reason
                k += 2
                continue
            k += 1
            continue
        if tok.text.startswith("-"):
            k += 1
            continue
        # Remove only the routed subcommand token so remaining flags preserve Cobra's exact order.
        reason = _eval_bd_migrate_pflag(
            args[:k] + args[k + 1 :],
            routed_subcmd=tok,
            via_grouped_cluster=via_grouped_cluster,
        )
        return reason if reason is not None else deferred_reason

    reason = _eval_bd_migrate_pflag(
        args,
        routed_subcmd=None,
        via_grouped_cluster=via_grouped_cluster,
    )
    return reason if reason is not None else deferred_reason


def _check_bd_invocation(
    args: list[Token],
    *,
    is_known_bd: bool,
    can_be_bd_glob: bool,
    start_idx: int = 0,
    via_grouped_cluster: bool = False,
    branch_depth: int = 0,
) -> str | None:
    """Walk `bd` global flags, preserve Cobra arg order when stripping the subcommand, and inspect it."""
    idx = start_idx
    n = len(args)
    deferred_reason: str | None = None
    while idx < n:
        tok = args[idx]
        if tok.text == "--":
            idx += 1
            break
        if _parse_help_long_flag(tok.text) is not None:
            if (is_known_bd or can_be_bd_glob) and _token_can_change_argc(tok):
                return BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE
            idx += 1
            continue
        if tok.text == "--force":
            idx += 1
            continue
        if tok.text.startswith("--force="):
            if (is_known_bd or can_be_bd_glob) and _token_can_change_argc(tok):
                return BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE
            idx += 1
            continue
        if tok.text in BD_VALUE_FLAGS:
            if (
                (is_known_bd or can_be_bd_glob)
                and idx + 1 < n
                and _token_can_change_argc(args[idx + 1])
            ):
                return BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE
            idx += 2
            continue
        if tok.text.startswith("-") and not tok.text.startswith("--") and len(tok.text) > 1:
            if (is_known_bd or can_be_bd_glob) and _token_is_unresolved(tok):
                return BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE
            _h_val, takes_val = _consume_bd_short_cluster(tok.text)
            if takes_val:
                if (
                    (is_known_bd or can_be_bd_glob)
                    and idx + 1 < n
                    and _token_can_change_argc(args[idx + 1])
                ):
                    return BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE
                # Cobra's stripFlags only skips values for 2-character short flags (`-C`, `-R`),
                # so grouped clusters (`-qC`, `-qR`) leave the next word eligible as a subcommand.
                if len(tok.text) > 2 and idx + 1 < n:
                    if branch_depth >= MAX_GUARD_DEPTH:
                        return BD_GUARD_LIMIT_BLOCK_MESSAGE
                    no_skip_reason = _check_bd_invocation(
                        args,
                        is_known_bd=is_known_bd,
                        can_be_bd_glob=can_be_bd_glob,
                        start_idx=idx + 1,
                        via_grouped_cluster=True,
                        branch_depth=branch_depth + 1,
                    )
                    if no_skip_reason is not None:
                        if no_skip_reason != BD_GROUPED_VALUE_FLAG_BLOCK_MESSAGE:
                            return no_skip_reason
                        if deferred_reason is None:
                            deferred_reason = no_skip_reason
                idx += 2
                continue
            idx += 1
            continue
        if tok.text in BD_BOOL_FLAGS or tok.text.startswith("-"):
            if (
                (is_known_bd or can_be_bd_glob)
                and _token_is_unresolved(tok)
                and not _is_safe_attached_bd_value_flag(tok)
            ):
                return BD_AMBIGUOUS_FLAG_BLOCK_MESSAGE
            idx += 1
            continue
        break

    if idx >= n:
        return deferred_reason

    subcmd_tok = args[idx]
    subcmd = subcmd_tok.text
    # Preserve Cobra's exact original argument order by removing only the routed subcommand token.
    remaining = args[:idx] + args[idx + 1 :]

    if (is_known_bd or can_be_bd_glob) and _token_is_unresolved(subcmd_tok):
        # An unresolved subcommand token could disable an earlier `--help` (via `--help=false`)
        # or consume a following `--help` (via `--actor`), so only trust a lone trailing help flag
        # when the unresolved token has fixed single-argument arity.
        if (
            not via_grouped_cluster
            and not _token_can_change_argc(subcmd_tok)
            and idx + 1 < n
            and len(args) == idx + 2
            and _has_help_flag(args[idx + 1 :])
        ):
            return deferred_reason
        if via_grouped_cluster:
            return BD_GROUPED_VALUE_FLAG_BLOCK_MESSAGE
        return BD_MIGRATE_BLOCK_MESSAGE

    if subcmd == "edit" and (is_known_bd or can_be_bd_glob):
        if _has_help_flag(remaining):
            return deferred_reason
        return BD_EDIT_BLOCK_MESSAGE

    if subcmd == "migrate":
        reason = _check_bd_migrate_args(
            remaining,
            via_grouped_cluster=via_grouped_cluster,
            branch_depth=branch_depth,
        )
        return reason if reason is not None else deferred_reason

    return deferred_reason


def _non_redir_tokens(tokens: list[Token]) -> list[Token]:
    out: list[Token] = []
    i = 0
    while i < len(tokens):
        if tokens[i].is_redir:
            i += 2
            continue
        out.append(tokens[i])
        i += 1
    return out


def _stdin_redirect_scripts(
    tokens: list[Token], heredoc_bodies: tuple[str, ...]
) -> list[str]:
    """Return here-string / heredoc bodies bound to fd 0 unless overridden by `< /dev/null`."""
    scripts: list[str] = []
    overridden_devnull = False
    hd_idx = 0
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok.is_redir:
            i += 1
            continue
        op = tok.text
        target = tokens[i + 1].text if i + 1 < len(tokens) else ""
        # Split optional leading fd digits (e.g. `0<<<`, `3<<`).
        fd_digits = ""
        j = 0
        while j < len(op) and op[j].isdigit():
            fd_digits += op[j]
            j += 1
        base_op = op[j:]
        is_stdin_fd = fd_digits in {"", "0"}
        if base_op in {"<<", "<<-"}:
            body = heredoc_bodies[hd_idx] if hd_idx < len(heredoc_bodies) else ""
            hd_idx += 1
            if is_stdin_fd:
                scripts = [body] if body else []
                overridden_devnull = False
        elif base_op == "<<<":
            if is_stdin_fd:
                scripts = [target] if target else []
                overridden_devnull = False
        elif base_op in {"<", "<>"}:
            if is_stdin_fd:
                scripts = []
                overridden_devnull = target == "/dev/null"
        i += 2
    return [] if overridden_devnull else scripts


def _check_migrate_builtin(cmd: str, args: list[Token]) -> str | None:
    """Block builtins that assign or export `BD_ALLOW_*MIGRATE` consent variables."""
    if cmd == "export":
        unexport = False
        parsing_opts = True
        for w in args:
            if parsing_opts and w.text == "--":
                parsing_opts = False
                continue
            if parsing_opts and w.text.startswith("-") and len(w.text) > 1:
                if "n" in w.text[1:]:
                    unexport = True
                continue
            parsing_opts = False
            if _assign_sets_migrate_var(w):
                return BD_MIGRATE_BLOCK_MESSAGE
            if not unexport and (
                w.text in MIGRATE_CONSENT_ENV_VARS
                or (_token_has_unquoted_brace(w) and "BD_ALLOW_" in w.text)
            ):
                return BD_MIGRATE_BLOCK_MESSAGE
        return None

    if cmd in {"declare", "typeset", "local", "readonly"}:
        saw_x = False
        saw_plus_x = False
        saw_query = False
        parsing_opts = True
        for w in args:
            if parsing_opts and w.text == "--":
                parsing_opts = False
                continue
            if parsing_opts and (w.text.startswith("-") or w.text.startswith("+")) and len(w.text) > 1:
                sign = w.text[0]
                flags = w.text[1:]
                if sign == "-" and "x" in flags:
                    saw_x = True
                if sign == "+" and "x" in flags:
                    saw_plus_x = True
                if sign == "-" and any(ch in flags for ch in ("f", "F", "p")):
                    saw_query = True
                continue
            parsing_opts = False
            if _assign_sets_migrate_var(w):
                return BD_MIGRATE_BLOCK_MESSAGE
            if saw_x and not saw_plus_x and not saw_query and (
                w.text in MIGRATE_CONSENT_ENV_VARS
                or (_token_has_unquoted_brace(w) and "BD_ALLOW_" in w.text)
            ):
                return BD_MIGRATE_BLOCK_MESSAGE
        return None

    if cmd == "read":
        j = 0
        while j < len(args):
            w = args[j]
            if w.text == "--":
                j += 1
                break
            if w.text.startswith("-") and len(w.text) > 1:
                flags = w.text[1:]
                consumed = 1
                for fi, ch in enumerate(flags):
                    if ch in READ_SHORT_VAL_FLAGS:
                        val = flags[fi + 1 :] if fi + 1 < len(flags) else (args[j + 1].text if j + 1 < len(args) else "")
                        if fi + 1 >= len(flags) and j + 1 < len(args):
                            consumed = 2
                        if ch == "a" and val in MIGRATE_CONSENT_ENV_VARS:
                            return BD_MIGRATE_BLOCK_MESSAGE
                        break
                j += consumed
                continue
            break
        for w in args[j:]:
            if w.text in MIGRATE_CONSENT_ENV_VARS:
                return BD_MIGRATE_BLOCK_MESSAGE
        return None

    if cmd == "printf":
        j = 0
        while j < len(args):
            w = args[j]
            if w.text == "--":
                break
            if w.text == "-v" and j + 1 < len(args):
                if args[j + 1].text in MIGRATE_CONSENT_ENV_VARS:
                    return BD_MIGRATE_BLOCK_MESSAGE
                j += 2
                continue
            if w.text.startswith("-v") and len(w.text) > 2:
                if w.text[2:] in MIGRATE_CONSENT_ENV_VARS:
                    return BD_MIGRATE_BLOCK_MESSAGE
                j += 1
                continue
            break
        return None

    if cmd == "let":
        for w in args:
            if w.text == "--":
                continue
            if ARITH_MIGRATE_ASSIGN_RE.search(w.text):
                return BD_MIGRATE_BLOCK_MESSAGE
        return None

    return None


def _tokens_guard_reason(
    tokens: list[Token],
    heredoc_bodies: tuple[str, ...] = (),
    depth: int = 0,
) -> str | None:
    """Inspect a single shell command segment and return a block message or None."""
    if depth > MAX_GUARD_DEPTH:
        return BD_GUARD_LIMIT_BLOCK_MESSAGE

    # Check every token (including redirection targets) for `${BD_ALLOW_*:=...}`.
    for tok in tokens:
        if not tok.is_redir and _token_has_migrate_param_assign(tok):
            return BD_MIGRATE_BLOCK_MESSAGE

    # Strip redirection/target pairs before option/argument parsing so a redirection
    # between a flag and its value (e.g. `bd -qC >/dev/null . migrate schema`) cannot
    # be mistaken for the flag's value. Keep raw `tokens` for shell stdin redir checks.
    words = _non_redir_tokens(tokens)
    idx = 0
    n = len(words)

    # Strip leading control keywords, function headers, env assignments, and wrappers.
    while idx < n:
        tok = words[idx]
        if not tok.quoted and tok.text == "function" and idx + 1 < n:
            idx += 2
            continue
        if not tok.quoted and tok.text in CONTROL_KEYWORDS:
            idx += 1
            continue
        if tok.assign_prefix_unquoted:
            if _assign_sets_migrate_var(tok):
                return BD_MIGRATE_BLOCK_MESSAGE
            idx += 1
            continue

        base = os.path.basename(tok.text)
        if base in WRAPPER_COMMANDS:
            if base == "command":
                idx += 1
                while idx < n:
                    w = words[idx]
                    if w.text == "--":
                        idx += 1
                        break
                    if w.text.startswith("-") and len(w.text) > 1:
                        if any(ch in w.text[1:] for ch in ("v", "V")):
                            return None
                        idx += 1
                        continue
                    break
                continue

            if base == "env":
                idx += 1
                parsing_opts = True
                while idx < n:
                    w = words[idx]
                    if parsing_opts and w.text == "--":
                        parsing_opts = False
                        idx += 1
                        continue
                    if SHELL_ASSIGN_RE.match(w.text) or (
                        _token_has_unquoted_brace(w) and "BD_ALLOW_" in w.text and "=" in w.text
                    ):
                        if _assign_sets_migrate_var(w):
                            return BD_MIGRATE_BLOCK_MESSAGE
                        idx += 1
                        continue
                    if not parsing_opts:
                        break
                    if w.text == "-":
                        idx += 1
                        continue
                    if w.text in {"--unset", "--chdir"}:
                        idx += 2
                        continue
                    s_arg: str | None = None
                    if w.text == "--split-string":
                        s_arg = words[idx + 1].text if idx + 1 < n else ""
                        idx += 2
                    elif w.text.startswith("--split-string="):
                        s_arg = w.text.split("=", 1)[1]
                        idx += 1
                    elif w.text.startswith("--"):
                        idx += 1
                        continue
                    elif w.text.startswith("-") and len(w.text) > 1:
                        flags = w.text[1:]
                        consumed = 1
                        for fi, ch in enumerate(flags):
                            if ch in {"u", "C", "P", "a", "S"}:
                                val = (
                                    flags[fi + 1 :]
                                    if fi + 1 < len(flags)
                                    else (words[idx + 1].text if idx + 1 < n else "")
                                )
                                if fi + 1 >= len(flags) and idx + 1 < n:
                                    consumed = 2
                                if ch == "S":
                                    s_arg = val
                                break
                        idx += consumed
                        if s_arg is None:
                            continue
                    else:
                        break

                    if s_arg is not None:
                        if depth + 1 > MAX_GUARD_DEPTH:
                            return BD_GUARD_LIMIT_BLOCK_MESSAGE
                        try:
                            s_items = tokenize_shell_units(s_arg)
                        except RecursionError:
                            return BD_GUARD_LIMIT_BLOCK_MESSAGE
                        s_tokens: list[Token] = []
                        s_paren = 0
                        for sit in s_items:
                            if isinstance(sit, ShellOp):
                                if sit.op == "(":
                                    s_paren += 1
                                    if s_paren > MAX_GUARD_PARENS:
                                        return BD_GUARD_LIMIT_BLOCK_MESSAGE
                                elif sit.op == ")":
                                    s_paren = max(0, s_paren - 1)
                                continue
                            if isinstance(sit, ShellSegment):
                                for expr in sit.arith_exprs:
                                    if _arith_sets_migrate_var(expr):
                                        return BD_MIGRATE_BLOCK_MESSAGE
                                for sub in sit.substitutions:
                                    if sub.strip():
                                        reason = guard_block_reason(sub, depth=depth + 1)
                                        if reason is not None:
                                            return reason
                                s_tokens.extend(_non_redir_tokens(list(sit.tokens)))
                        # Splice expanded `-S` tokens into a single `env` invocation and analyze once.
                        return _tokens_guard_reason(
                            [Token("env", quoted=False)] + s_tokens + words[idx:],
                            depth=depth + 1,
                        )
                continue

            if base == "sudo":
                idx += 1
                parsing_opts = True
                while idx < n:
                    w = words[idx]
                    if parsing_opts and w.text == "--":
                        parsing_opts = False
                        idx += 1
                        continue
                    if parsing_opts and w.text == "--help":
                        return None
                    if SHELL_ASSIGN_RE.match(w.text):
                        if _assign_sets_migrate_var(w):
                            return BD_MIGRATE_BLOCK_MESSAGE
                        idx += 1
                        continue
                    if not parsing_opts:
                        break
                    if w.text in WRAPPER_VALUE_FLAGS["sudo"]:
                        idx += 2
                        continue
                    if w.text.startswith("--"):
                        idx += 1
                        continue
                    if w.text.startswith("-") and len(w.text) > 1:
                        consumed = 1
                        for fi, ch in enumerate(w.text[1:]):
                            if ch in SUDO_SHORT_VAL_FLAGS:
                                if fi + 1 >= len(w.text[1:]):
                                    consumed = 2
                                break
                        idx += consumed
                        continue
                    break
                continue

            if base == "timeout":
                idx += 1
                while idx < n:
                    w = words[idx]
                    if w.text == "--":
                        idx += 1
                        break
                    if w.text in WRAPPER_VALUE_FLAGS["timeout"]:
                        idx += 2
                        continue
                    if w.text.startswith("-") and len(w.text) > 1:
                        idx += 1
                        continue
                    break
                if idx < n:
                    idx += 1
                continue

            # Generic wrappers: builtin, exec, nohup, time, nice, doas, stdbuf
            val_flags = WRAPPER_VALUE_FLAGS.get(base, set())
            short_val = {
                "doas": DOAS_SHORT_VAL_FLAGS,
                "exec": EXEC_SHORT_VAL_FLAGS,
                "stdbuf": STDBUF_SHORT_VAL_FLAGS,
                "time": TIME_SHORT_VAL_FLAGS,
            }.get(base, frozenset())
            idx += 1
            while idx < n:
                w = words[idx]
                if w.text == "--":
                    idx += 1
                    break
                if w.text in val_flags:
                    idx += 2
                    continue
                if w.text.startswith("--"):
                    idx += 1
                    continue
                if w.text.startswith("-") and len(w.text) > 1:
                    consumed = 1
                    if short_val:
                        for fi, ch in enumerate(w.text[1:]):
                            if ch in short_val:
                                if fi + 1 >= len(w.text[1:]):
                                    consumed = 2
                                break
                    idx += consumed
                    continue
                break
            continue

        break

    if idx >= n:
        return None

    cmd_tok = words[idx]
    cmd = cmd_tok.text
    base = os.path.basename(cmd)
    rest_words = words[idx + 1 :]

    # Consent-variable builtins (`export`, `declare`/`typeset`/`local`/`readonly`, `read`, `printf -v`, `let`).
    if cmd in {"export", "declare", "typeset", "local", "readonly", "read", "printf", "let"}:
        return _check_migrate_builtin(cmd, rest_words)

    # `eval` concatenates its operands and executes them as a shell command.
    if cmd == "eval":
        eval_args = rest_words[1:] if rest_words and rest_words[0].text == "--" else rest_words
        if eval_args:
            return guard_block_reason(" ".join(t.text for t in eval_args), depth=depth + 1)
        return None

    # `xargs`: conservatively treat appended/replaced stdin arguments as dynamic.
    if base == "xargs":
        xj = 0
        replace_str: str | None = None
        replace_single_arg = False
        while xj < len(rest_words):
            w = rest_words[xj]
            if w.text == "--":
                xj += 1
                break
            if w.text in {"--help", "--version"}:
                return None
            if w.text == "--replace":
                replace_str = "{}"
                replace_single_arg = True
                xj += 1
                continue
            if w.text.startswith("--replace="):
                replace_str = w.text.split("=", 1)[1] or "{}"
                replace_single_arg = True
                xj += 1
                continue
            if w.text == "--max-lines" or w.text.startswith("--max-lines="):
                xj += 1
                continue
            if w.text in XARGS_LONG_VAL_FLAGS:
                xj += 2
                continue
            if w.text.startswith("--"):
                xj += 1
                continue
            if w.text.startswith("-") and len(w.text) > 1:
                consumed = 1
                flags = w.text[1:]
                for fi, ch in enumerate(flags):
                    if ch == "l":
                        break
                    if ch == "i":
                        replace_str = flags[fi + 1 :] or "{}"
                        replace_single_arg = True
                        break
                    if ch in XARGS_SHORT_VAL_FLAGS:
                        fval = (
                            flags[fi + 1 :]
                            if fi + 1 < len(flags)
                            else (rest_words[xj + 1].text if xj + 1 < len(rest_words) else "")
                        )
                        if fi + 1 >= len(flags) and xj + 1 < len(rest_words):
                            consumed = 2
                        if ch in {"I", "J"}:
                            replace_str = fval or "{}"
                            replace_single_arg = ch == "I"
                        break
                xj += consumed
                continue
            break
        launched = rest_words[xj:]
        if not launched:
            return None
        dyn_tok = Token("$xargs_arg", quoted=False, parts=(("$xargs_arg", "u"),))
        if replace_str is not None:
            probe = [
                _substitute_placeholder_token(
                    t, replace_str, "$xargs_arg", single_arg=replace_single_arg
                )
                for t in launched
            ]
        else:
            probe = launched + [dyn_tok, dyn_tok]
        return _tokens_guard_reason(probe, depth=depth + 1)

    # `find ... -exec / -execdir / -ok / -okdir <cmd> ;|+`
    if base == "find":
        fj = 0
        while fj < len(rest_words):
            w = rest_words[fj]
            if w.text in {"-exec", "-execdir", "-ok", "-okdir"}:
                fj += 1
                raw_sub: list[Token] = []
                terminator: str | None = None
                while fj < len(rest_words):
                    t = rest_words[fj]
                    if t.text in {";", "+"}:
                        terminator = t.text
                        fj += 1
                        break
                    raw_sub.append(t)
                    fj += 1
                if raw_sub:
                    single_arg = terminator == ";"
                    sub = [
                        _substitute_placeholder_token(t, "{}", "$find_arg", single_arg=single_arg)
                        for t in raw_sub
                    ]
                    reason = _tokens_guard_reason(sub, depth=depth + 1)
                    if reason is not None:
                        return reason
                continue
            fj += 1
        return None

    # Shell invocations: finish option parsing before reading `-c` script, and only
    # inspect stdin redirections when the shell reads its program from stdin.
    if base in SHELL_COMMANDS:
        saw_c = False
        saw_s = False
        j = 0
        while j < len(rest_words):
            arg = rest_words[j]
            if arg.text in {"--", "-"}:
                j += 1
                break
            if arg.text in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
                j += 2
                continue
            if arg.text.startswith("--"):
                j += 1
                continue
            if (arg.text.startswith("-") or arg.text.startswith("+")) and len(arg.text) > 1:
                flags = arg.text[1:]
                if arg.text.startswith("-"):
                    if "c" in flags:
                        saw_c = True
                    if "s" in flags:
                        saw_s = True
                if "o" in flags or "O" in flags:
                    j += 2
                    continue
                j += 1
                continue
            break
        if saw_c:
            if j < len(rest_words):
                reason = guard_block_reason(rest_words[j].text, depth=depth + 1)
                if reason is not None:
                    return reason
            return None
        if saw_s or j >= len(rest_words):
            for script in _stdin_redirect_scripts(tokens, heredoc_bodies):
                reason = guard_block_reason(script, depth=depth + 1)
                if reason is not None:
                    return reason
        return None

    # Inspect `bd` (exact basename, glob matching `bd`, or dynamic command with `migrate`).
    is_known_bd = base == "bd"
    can_be_bd_glob = (
        not is_known_bd
        and _token_has_unquoted_glob(cmd_tok)
        and fnmatch.fnmatchcase("bd", base)
    )
    is_dynamic_cmd = not is_known_bd and _token_has_dynamic_expansion(cmd_tok)
    if not (is_known_bd or can_be_bd_glob or is_dynamic_cmd):
        return None

    return _check_bd_invocation(
        words[idx + 1 :],
        is_known_bd=is_known_bd,
        can_be_bd_glob=can_be_bd_glob,
    )


def guard_block_reason(command: str, depth: int = 0) -> str | None:
    """Return a denial message if `command` violates the guard policy, else None."""
    if not command or not command.strip():
        return None
    if depth > MAX_GUARD_DEPTH:
        return BD_GUARD_LIMIT_BLOCK_MESSAGE

    try:
        items = tokenize_shell_units(command)
    except RecursionError:
        return BD_GUARD_LIMIT_BLOCK_MESSAGE

    paren_depth = 0
    for item in items:
        if isinstance(item, ShellOp):
            if item.op == "(":
                paren_depth += 1
                if paren_depth > MAX_GUARD_PARENS:
                    return BD_GUARD_LIMIT_BLOCK_MESSAGE
            elif item.op == ")":
                paren_depth = max(0, paren_depth - 1)
            continue

        if isinstance(item, ShellSegment):
            for expr in item.arith_exprs:
                if _arith_sets_migrate_var(expr):
                    return BD_MIGRATE_BLOCK_MESSAGE
            for body, is_quoted in zip(item.heredoc_bodies, item.heredoc_quoted):
                if not is_quoted and _heredoc_has_migrate_assign(body):
                    return BD_MIGRATE_BLOCK_MESSAGE
            for sub in item.substitutions:
                if sub.strip():
                    reason = guard_block_reason(sub, depth=depth + 1)
                    if reason is not None:
                        return reason
            reason = _tokens_guard_reason(list(item.tokens), item.heredoc_bodies, depth=depth)
            if reason is not None:
                return reason

    return None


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
