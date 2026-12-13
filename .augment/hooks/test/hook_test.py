#!/usr/bin/env python3
"""Comprehensive test suite for Beads hooks (`beads_hook.py`, shims, `install.sh`).

Runs in a few seconds with stubbed `bd` in scratch directories — never touches
any real bead store or user configuration.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
HOOKS_DIR = REPO_ROOT / ".augment" / "hooks"
PRIME_SH = HOOKS_DIR / "beads-prime.sh"
SYNC_SH = HOOKS_DIR / "beads-sync.sh"
GUARD_SH = HOOKS_DIR / "beads-guard.sh"
INSTALL_SH = REPO_ROOT / "install.sh"
BASH_BIN = os.environ.get("BASH_UNDER_TEST", "/bin/bash")


def make_bd_stub(bin_dir: Path, log_file: Path) -> Path:
    """Create a configurable stub `bd` executable in `bin_dir`."""
    stub = bin_dir / "bd"
    stub.write_text(
        f"""#!/usr/bin/env python3
import os, sys, time
from pathlib import Path

log_path = Path(os.environ.get("BD_LOG", {str(log_file)!r}))
args = sys.argv[1:]
cwd = os.getcwd()
with log_path.open("a", encoding="utf-8") as f:
    f.write(f"{{cwd}}|{{' '.join(args)}}\\n")

if not args:
    sys.exit(0)

cmd = args[0]

def find_store(start: Path):
    override = os.environ.get("BD_WHERE_OVERRIDE", "").strip()
    if override:
        return Path(override)
    cur = start.resolve()
    while True:
        cand = cur / ".beads"
        if cand.is_dir():
            if any((cand / m).exists() for m in ("metadata.json", "config.yaml", "dolt", "embeddeddolt", "redirect")):
                return cand
        if (cur / ".git").exists():
            # Support linked git worktrees (.git file pointing to main repo)
            git_marker = cur / ".git"
            if git_marker.is_file():
                text = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
                if text.startswith("gitdir:"):
                    gitdir = Path(text.split(":", 1)[1].strip())
                    if not gitdir.is_absolute():
                        gitdir = (cur / gitdir).resolve()
                    commondir_file = gitdir / "commondir"
                    if commondir_file.is_file():
                        common = (gitdir / commondir_file.read_text().strip()).resolve()
                        main_beads = common.parent / ".beads"
                        if main_beads.is_dir():
                            return main_beads
            return None
        if cur.parent == cur:
            return None
        cur = cur.parent

if cmd == "where":
    sleep_dir = os.environ.get("BD_WHERE_SLEEP_DIR", "")
    in_sleep = (not sleep_dir) or (Path(cwd).resolve() == Path(sleep_dir).resolve())
    delay = float(os.environ.get("BD_WHERE_SLEEP", "0"))
    if delay > 0 and in_sleep:
        time.sleep(delay)
    if os.environ.get("BD_WHERE_FAIL") == "1":
        sys.stderr.write("Error: failed to read metadata.json: permission denied\\n")
        sys.exit(1)
    if os.environ.get("BD_WHERE_UNKNOWN") == "1":
        sys.stderr.write("Error: unknown command \\"where\\" for \\"bd\\"\\n")
        sys.exit(1)
    store = find_store(Path(cwd))
    if store is None:
        sys.stderr.write("Error: No active beads workspace found.\\n")
        sys.exit(1)
    # Follow .beads/redirect while preserving source dolt_database
    redir = store / "redirect"
    resolved = store
    if redir.is_file():
        target = Path(redir.read_text(encoding="utf-8").strip())
        resolved = target if target.is_absolute() else (store.parent / target).resolve()
    print(str(resolved))
    print(f"  database: {{resolved / 'dolt'}}")
    sys.exit(0)

if cmd == "prime":
    if os.environ.get("BD_PRIME_FAIL") == "1":
        print("prime refused: store locked")
        sys.exit(1)
    print(os.environ.get("BD_PRIME_OUTPUT", "PRIMED-CONTEXT"))
    sys.exit(0)

if cmd == "config" and len(args) >= 3 and args[1] == "get":
    key = args[2]
    env_key = "BD_CFG_" + key.upper().replace(".", "_").replace("-", "_")
    val = os.environ.get(env_key)
    if val is None:
        print(f"{{key}} (not set in config.yaml)")
    else:
        print(val)
    sys.exit(0)

if cmd == "dolt" and len(args) >= 3 and args[1] == "remote" and args[2] == "list":
    delay = float(os.environ.get("BD_REMOTES_SLEEP", "0"))
    if delay > 0:
        time.sleep(delay)
    if os.environ.get("BD_REMOTES_FAIL") == "1":
        sys.stderr.write("Error: failed to read dolt remotes\\n")
        sys.exit(1)
    remotes = os.environ.get("BD_REMOTES", "")
    if remotes.strip():
        print(remotes)
    else:
        print("No remotes configured.")
    sys.exit(0)

if cmd == "dolt" and len(args) >= 2 and args[1] == "pull":
    delay = float(os.environ.get("BD_PULL_SLEEP", "0"))
    if delay > 0:
        time.sleep(delay)
    if os.environ.get("BD_PULL_FAIL") == "1":
        sys.stderr.write("remote unreachable\\n")
        sys.exit(1)
    print("Pulled from remote")
    sys.exit(0)

if cmd == "dolt" and len(args) >= 2 and args[1] == "commit":
    sleep_dir = os.environ.get("BD_COMMIT_SLEEP_DIR", "")
    in_sleep_dir = (not sleep_dir) or (Path(cwd).resolve() == Path(sleep_dir).resolve())
    if os.environ.get("BD_COMMIT_STARTED_FILE") and in_sleep_dir:
        Path(os.environ["BD_COMMIT_STARTED_FILE"]).write_text(str(os.getpid()))
    delay = float(os.environ.get("BD_COMMIT_SLEEP", "0"))
    if delay > 0 and in_sleep_dir:
        time.sleep(delay)
    if os.environ.get("BD_COMMIT_OVERLAP_FILE"):
        f = Path(os.environ["BD_COMMIT_OVERLAP_FILE"])
        with f.open("a") as fh:
            fh.write(f"enter:{{time.monotonic()}}\\n")
        time.sleep(0.15)
        with f.open("a") as fh:
            fh.write(f"exit:{{time.monotonic()}}\\n")
    fail_dir = os.environ.get("BD_COMMIT_FAIL_DIR", "")
    if os.environ.get("BD_COMMIT_FAIL") == "1" or (fail_dir and Path(cwd).resolve() == Path(fail_dir).resolve()):
        sys.stderr.write("commit failed: disk full\\n")
        sys.exit(1)
    if os.environ.get("BD_COMMIT_NOTHING") == "1":
        print("Nothing to commit.")
        sys.exit(1)
    print("Committed")
    sys.exit(0)

if cmd == "dolt" and len(args) >= 2 and args[1] == "push":
    if os.environ.get("BD_PUSH_REQUIRE_NO_ADOPT") == "1":
        if "--no-adopt" not in args or os.environ.get("BD_NO_REMOTE_ADOPT") != "1":
            sys.stderr.write("missing --no-adopt safeguard\\n")
            sys.exit(2)
    if os.environ.get("BD_PUSH_FAIL") == "1":
        sys.stderr.write("push rejected: auth failed\\n")
        sys.exit(1)
    print("Pushed")
    sys.exit(0)

sys.exit(0)
""",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


class HookTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="abh-test-"))
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.log_file = self.tmp / "bd.log"
        self.log_file.write_text("", encoding="utf-8")
        make_bd_stub(self.bin_dir, self.log_file)

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_store(self, path: Path) -> Path:
        beads = path / ".beads"
        beads.mkdir(parents=True, exist_ok=True)
        (beads / "metadata.json").write_text('{"prefix": "tst"}\n', encoding="utf-8")
        return beads

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        e = os.environ.copy()
        e["PATH"] = f"{self.bin_dir}:{e.get('PATH', '/usr/bin:/bin')}"
        e["BD_LOG"] = str(self.log_file)
        if extra:
            e.update(extra)
        return e

    def run_hook(
        self,
        script: Path,
        *,
        args: list[str] | None = None,
        payload: dict | None = None,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        stdin_text = json.dumps(payload) if payload is not None else ""
        return subprocess.run(
            [BASH_BIN, str(script), *(args or [])],
            input=stdin_text,
            cwd=str(cwd or self.tmp),
            env=self.env(extra_env),
            capture_output=True,
            text=True,
            check=False,
        )

    def bd_calls(self) -> list[tuple[str, str]]:
        lines = [ln for ln in self.log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        out = []
        for ln in lines:
            c, a = ln.split("|", 1)
            out.append((c, a))
        return out


class TestPrimeHook(HookTestBase):
    def test_auggie_prime_basic_and_cwd(self) -> None:
        ws = self.tmp / "proj"
        self.make_store(ws)
        other = self.tmp / "other"
        self.make_store(other)

        res = self.run_hook(PRIME_SH, cwd=other, extra_env={"AUGMENT_PROJECT_DIR": str(ws)})
        self.assertEqual(res.returncode, 0)
        self.assertIn("PRIMED-CONTEXT", res.stdout)
        prime_calls = [c for c, a in self.bd_calls() if a == "prime --sandbox"]
        self.assertEqual([Path(c).resolve() for c in prime_calls], [ws.resolve()])

    def test_antigravity_prime_json_schema(self) -> None:
        ws = self.tmp / "proj"
        self.make_store(ws)
        res = self.run_hook(
            PRIME_SH,
            args=["--agent", "antigravity"],
            payload={"workspacePaths": [str(ws)], "cwd": str(ws)},
        )
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout)
        self.assertEqual(
            data,
            {"injectSteps": [{"systemMessage": {"systemMessage": "PRIMED-CONTEXT"}}]},
        )

    def test_antigravity_prime_no_store_returns_empty_json(self) -> None:
        ws = self.tmp / "no-beads"
        ws.mkdir()
        res = self.run_hook(
            PRIME_SH,
            args=["--agent", "antigravity"],
            payload={"workspacePaths": [str(ws)]},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout), {})

    def test_empty_beads_dir_without_project_files_ignored(self) -> None:
        home_like = self.tmp / "fake-home"
        (home_like / ".beads").mkdir(parents=True)
        res = self.run_hook(PRIME_SH, extra_env={"AUGMENT_PROJECT_DIR": str(home_like)})
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")

    def test_linked_git_worktree_resolves_main_store(self) -> None:
        main_repo = self.tmp / "main-repo"
        main_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(main_repo)], check=True)
        subprocess.run(
            ["git", "-C", str(main_repo), "-c", "user.name=t", "-c", "user.email=t@e", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "init"],
            check=True,
        )
        self.make_store(main_repo)

        wt = self.tmp / "orca-worktree"
        subprocess.run(
            ["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "wt-branch", str(wt)],
            check=True,
        )
        self.assertFalse((wt / ".beads").exists())

        res = self.run_hook(
            PRIME_SH,
            args=["--agent", "antigravity"],
            payload={"workspacePaths": [str(wt)], "cwd": str(wt)},
        )
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout)
        self.assertEqual(data["injectSteps"][0]["systemMessage"]["systemMessage"], "PRIMED-CONTEXT")

    def test_deduplicates_multiple_roots_sharing_same_store(self) -> None:
        ws = self.tmp / "repo"
        sub = ws / "sub"
        sub.mkdir(parents=True)
        self.make_store(ws)
        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws), str(sub)]},
        )
        self.assertEqual(res.returncode, 0)
        prime_calls = [a for _, a in self.bd_calls() if a == "prime --sandbox"]
        self.assertEqual(len(prime_calls), 1)

    def test_cdpath_and_relative_path_bd(self) -> None:
        decoy = self.tmp / "decoy" / "rel"
        real = self.tmp / "real" / "rel"
        self.make_store(decoy)
        self.make_store(real)
        res = self.run_hook(
            PRIME_SH,
            cwd=self.tmp / "real",
            extra_env={"AUGMENT_PROJECT_DIR": "rel", "CDPATH": str(self.tmp / "decoy")},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "PRIMED-CONTEXT")
        prime_calls = [Path(c).resolve() for c, a in self.bd_calls() if a == "prime --sandbox"]
        self.assertEqual(prime_calls, [real.resolve()])

        # Relative PATH entry (`bin:/usr/bin:/bin`) resolved before chdir
        proj = self.tmp / "proj2"
        self.make_store(proj)
        res2 = subprocess.run(
            [BASH_BIN, str(PRIME_SH)],
            cwd=str(self.tmp),
            env={
                "PATH": "bin:/usr/bin:/bin",
                "AUGMENT_PROJECT_DIR": str(proj),
                "BD_LOG": str(self.log_file),
                "HOME": os.environ.get("HOME", str(self.tmp)),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res2.returncode, 0)
        self.assertEqual(res2.stdout.strip(), "PRIMED-CONTEXT")

    def test_session_start_pull_when_remote_configured(self) -> None:
        ws = self.tmp / "remote-repo"
        self.make_store(ws)
        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={"BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo"},
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("PRIMED-CONTEXT", res.stdout)
        actions = [a for _, a in self.bd_calls()]
        self.assertIn("dolt pull --sandbox --remote origin", actions)
        self.assertLess(actions.index("dolt pull --sandbox --remote origin"), actions.index("prime --sandbox"))

    def test_session_start_skips_pull_when_local_only_or_no_remote(self) -> None:
        ws = self.tmp / "local-repo"
        self.make_store(ws)
        self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={
                "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                "BD_CFG_DOLT_LOCAL_ONLY": "true",
            },
        )
        actions = [a for _, a in self.bd_calls()]
        self.assertFalse(any(a.startswith("dolt pull") for a in actions))
        self.assertIn("prime --sandbox", actions)

    def test_session_start_pull_timeout_still_primes(self) -> None:
        ws = self.tmp / "slow-remote"
        self.make_store(ws)
        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={
                "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                "BD_PULL_SLEEP": "1.5",
                "BEADS_HOOK_PULL_TIMEOUT": "0.6",
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("timed out", res.stdout)
        self.assertIn("PRIMED-CONTEXT", res.stdout)

    def test_prime_failure_reported_with_exit_0(self) -> None:
        ws = self.tmp / "broken"
        self.make_store(ws)
        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={"BD_PRIME_FAIL": "1"},
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("'bd prime' failed", res.stdout)
        self.assertIn("store locked", res.stdout)

    def test_bd_where_error_and_timeout_reported_not_silently_skipped(self) -> None:
        ws = self.tmp / "bad-where"
        ws.mkdir()
        res_err = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={"BD_WHERE_FAIL": "1"},
        )
        self.assertEqual(res_err.returncode, 0)
        self.assertIn("'bd where' failed", res_err.stdout)
        self.assertIn(str(ws), res_err.stdout)

        res_to = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "Stop", "workspace_roots": [str(ws)]},
            extra_env={"BD_WHERE_SLEEP": "0.5", "BEADS_HOOK_PROBE_TIMEOUT": "0.1"},
        )
        self.assertEqual(res_to.returncode, 0)
        self.assertIn("'bd where' timed out", res_to.stderr)
        self.assertIn(str(ws), res_to.stderr)

    def test_redirect_distinct_dolt_databases_not_collapsed(self) -> None:
        shared = self.tmp / "shared-store"
        shared_beads = self.make_store(shared)

        root_a = self.tmp / "root-a"
        (root_a / ".beads").mkdir(parents=True)
        (root_a / ".beads" / "redirect").write_text(str(shared_beads) + "\n", encoding="utf-8")
        (root_a / ".beads" / "metadata.json").write_text('{"dolt_database": "db_alpha"}\n', encoding="utf-8")

        root_b = self.tmp / "root-b"
        (root_b / ".beads").mkdir(parents=True)
        (root_b / ".beads" / "redirect").write_text(str(shared_beads) + "\n", encoding="utf-8")
        (root_b / ".beads" / "metadata.json").write_text('{"dolt_database": "db_beta"}\n', encoding="utf-8")

        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(root_a), str(root_b)]},
        )
        self.assertEqual(res.returncode, 0)
        prime_cwds = [Path(c).resolve() for c, a in self.bd_calls() if a == "prime --sandbox"]
        self.assertEqual(prime_cwds, [root_a.resolve(), root_b.resolve()])

        self.log_file.write_text("", encoding="utf-8")
        res_sync = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "Stop", "workspace_roots": [str(root_a), str(root_b)]},
        )
        self.assertEqual(res_sync.returncode, 0)
        commit_cwds = [Path(c).resolve() for c, a in self.bd_calls() if a.startswith("dolt commit")]
        self.assertEqual(commit_cwds, [root_a.resolve(), root_b.resolve()])

        # Main root + redirect root sharing the SAME dolt_database MUST deduplicate to 1 prime
        self.log_file.write_text("", encoding="utf-8")
        (shared_beads / "metadata.json").write_text('{"dolt_database": "db_alpha"}\n', encoding="utf-8")
        res_same = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(shared), str(root_a)]},
        )
        self.assertEqual(res_same.returncode, 0)
        same_primes = [c for c, a in self.bd_calls() if a == "prime --sandbox"]
        self.assertEqual(len(same_primes), 1)

        # An empty nested .beads/ inside a subdirectory of root_b MUST NOT hide root_b's dolt_database
        nested_sub = root_b / "nested"
        (nested_sub / ".beads").mkdir(parents=True)
        self.log_file.write_text("", encoding="utf-8")
        res_nested = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(shared), str(nested_sub)]},
        )
        self.assertEqual(res_nested.returncode, 0)
        nested_primes = [Path(c).resolve() for c, a in self.bd_calls() if a == "prime --sandbox"]
        self.assertEqual(nested_primes, [shared.resolve(), nested_sub.resolve()])

    def test_slow_later_root_discovery_does_not_starve_first_root_prime(self) -> None:
        good = self.tmp / "good-root"
        self.make_store(good)
        slow = self.tmp / "slow-root"
        slow.mkdir()
        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(good), str(slow)]},
            extra_env={
                "BD_WHERE_SLEEP_DIR": str(slow),
                "BD_WHERE_SLEEP": "1.0",
                "BEADS_HOOK_TOTAL_TIMEOUT": "1.2",
                "BEADS_HOOK_PROBE_TIMEOUT": "0.3",
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("PRIMED-CONTEXT", res.stdout)
        self.assertIn("'bd where' timed out", res.stdout)

    def test_whole_hook_deadline_reserves_budget_for_prime(self) -> None:
        ws = self.tmp / "tight-budget"
        self.make_store(ws)
        res = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={
                "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                "BD_PULL_SLEEP": "1.0",
                "BEADS_HOOK_TOTAL_TIMEOUT": "1.2",
                "BEADS_HOOK_PULL_TIMEOUT": "5.0",
            },
        )
        self.assertEqual(res.returncode, 0)
        # Pull must be bounded well inside total budget so bd prime still succeeds
        self.assertIn("PRIMED-CONTEXT", res.stdout)

    def test_probes_pass_json_false_and_report_remote_list_failures(self) -> None:
        ws = self.tmp / "remote-err"
        self.make_store(ws)
        res_prime = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={"BD_REMOTES_FAIL": "1"},
        )
        self.assertEqual(res_prime.returncode, 0)
        self.assertIn("bd dolt remote list", res_prime.stdout)
        self.assertIn("PRIMED-CONTEXT", res_prime.stdout)
        calls = [a for _, a in self.bd_calls()]
        self.assertIn("where --sandbox --json=false", calls)
        self.assertIn("config get dolt.local-only --sandbox --json=false", calls)
        self.assertIn("dolt remote list --sandbox --json=false", calls)
        self.assertIn("prime --sandbox", calls)

        self.log_file.write_text("", encoding="utf-8")
        res_sync = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "Stop", "workspace_roots": [str(ws)]},
            extra_env={"BD_REMOTES_FAIL": "1"},
        )
        self.assertEqual(res_sync.returncode, 0)
        self.assertIn("bd dolt remote list", res_sync.stderr)
        self.assertIn(str(ws), res_sync.stderr)


class TestGuardHook(HookTestBase):
    BLOCKED_COMMANDS = [
        "bd edit abh-1",
        "bd edit",
        "bd -C /tmp/repo edit abh-1 --title",
        "bd --db=/tmp/x edit abh-1",
        "bd --directory /tmp/x --quiet edit abh-1",
        "/opt/homebrew/bin/bd edit abh-1",
        "BEADS_DIR=/tmp/.beads bd edit abh-1",
        'EDITOR="vim" bd edit abh-1',
        'env "EDITOR=vim" bd edit abh-1',
        "env FOO=1 -u BAR bd edit abh-1",
        "env -- FOO=1 bd edit abh-1",
        "timeout --signal=TERM 10s bd edit abh-1",
        "command bd edit abh-1",
        "exec bd edit abh-1",
        "cd sub && bd edit abh-1",
        "true; bd edit abh-1",
        "(bd edit abh-1)",
        'bash -c "bd edit abh-1"',
        "2>/dev/null bd edit abh-1",
        # Quoted command/subcommand words
        "b''d edit abh-1",
        "bd ed''it abh-1",
        '"bd" "edit" abh-1',
        # Control constructs (including loop conditions)
        "if true; then bd edit abh-1; fi",
        "if false; then true; else bd edit abh-1; fi",
        "while true; do bd edit abh-1; done",
        "while bd edit abh-1; do :; done",
        "until bd edit abh-1; do :; done",
        "{ bd edit abh-1; }",
        "! bd edit abh-1",
        # Command substitutions (unquoted, double-quoted, backticks, unquoted heredoc, arithmetic, process subst)
        'echo "$(bd edit abh-1)"',
        "echo $(bd edit abh-1)",
        "echo `bd edit abh-1`",
        "cat <<EOF\n$(bd edit abh-1)\nEOF",
        'echo "$(( $(bd edit abh-1) + 1 ))"',
        "echo $(( $(bd edit abh-1) + 1 ))",
        "cat <(bd edit abh-1)",
        # Heredoc with apostrophe inside $(...) followed by trailing bd edit
        "echo \"$(cat <<'EOF'\nDon't break boundary\nEOF\n)\" && bd edit abh-1",
        # Here-string inside multiline $(...) must not be misread as a heredoc
        'echo "$(cat <<<hello\n)"; bd edit abh-1',
        # Command after a heredoc closes
        "cat <<'EOF'\nhello\nEOF\nbd edit abh-1",
        # Round-8 blocked edit cases: grouped short flags, braces, globs, xargs
        "bd -qC /tmp/repo edit abh-1",
        "bd -qC/tmp/repo edit abh-1",
        "bd {edit,abh-1}",
        "b? edit abh-1",
        r"printf '%s\n' edit abh-1 | xargs -n 2 bd",
    ]

    ALLOWED_COMMANDS = [
        "bd list",
        "bd update abh-1 --title 'New title'",
        'bd update abh-1 --notes "never use bd edit"',
        "bd edit --help",
        "bd edit -h",
        "bd --help edit",
        'echo "bd edit abh-1"',
        "echo 'bd edit abh-1'",
        "echo '$(bd edit abh-1)'",
        r'echo "\$(bd edit abh-1)"',
        r"echo \$\(bd edit abh-1\)",
        r'echo "\`bd edit abh-1\`"',
        "echo $(true) bd edit abh-1",
        "printf '%s\\n' <(true) bd edit abh-1",
        'git commit -m "block bd edit"',
        "# bd edit abh-1",
        "mybd edit abh-1",
        "rg 'bd edit' README.md",
        # Heredoc literal bodies (quoted delimiter or unquoted without substitution)
        "cat <<'EOF' > README.md\nbd edit abh-1\nEOF",
        "cat <<'EOF'\n$(bd edit abh-1)\nEOF",
        "cat <<EOF\nbd edit abh-1\nEOF",
        "cat <<-EOF\n\tbd edit abh-1\n\tEOF",
        # Quoted control keyword or argument is not a command boundary
        'echo "then" bd edit abh-1',
        'echo ";" bd edit abh-1',
        # Safe `bd migrate` usage & `--help` bypasses
        "bd migrate --help",
        "bd migrate -h",
        "bd migrate schema --help",
        "bd migrate schema -h",
        "bd migrate --force --help",
        "bd migrate -C /tmp/repo --help",
        "bd -C /tmp/repo migrate schema --help",
        "bd --help migrate schema",
        "bd -h migrate --force",
        "bd help migrate schema",
        'bash -c "bd migrate schema --help"',
        "bd migrate --inspect",
        "bd migrate --dry-run",
        "bd migrate hooks",
        "bd migrate sync",
        "bd migrate --force=false",
        "bd migrate --force=0",
        "bd migrate -C schema",
        "bd -C migrate schema",
        "bd migrate -- --force",
        # Env vars unset/cleared or without invoking `bd`
        "unset BD_ALLOW_MIGRATE && bd status",
        "export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1 && unset BD_ALLOW_MIGRATE && bd status",
        "export BD_ALLOW_MIGRATE=1; { unset BD_ALLOW_MIGRATE; }; bd status",
        "export BD_ALLOW_MIGRATE=1; (unset BD_ALLOW_MIGRATE; bd status)",
        "(export BD_ALLOW_MIGRATE=1); bd status",
        "export BD_ALLOW_MIGRATE=1; if cond; then unset BD_ALLOW_MIGRATE; else unset BD_ALLOW_MIGRATE; fi; bd status",
        'echo "$(export BD_ALLOW_MIGRATE=1)"; bd status',
        "export BD_ALLOW_MIGRATE=; export BD_ALLOW_MIGRATE+=; bd status",
        "env BD_ALLOW_MIGRATE+=1 bd status",
        "bash -a +a -c 'BD_ALLOW_MIGRATE=1; bd status'",
        # Readonly, wrapped prefix, compound redirs, functions, assignment order (allowed)
        "export BD_ALLOW_MIGRATE=1; readonly BD_ALLOW_MIGRATE; env -u BD_ALLOW_MIGRATE bd status",
        "export BD_ALLOW_MIGRATE=1; time unset BD_ALLOW_MIGRATE; bd status",
        "BD_ALLOW_MIGRATE=1 command export FOO=1; bd status",
        '{ export BD_ALLOW_MIGRATE=1; } >"$(bd status)"',
        'if true; then export BD_ALLOW_MIGRATE=1; fi >"$(bd status)"',
        'for BD_ALLOW_MIGRATE in ""; do export BD_ALLOW_MIGRATE; bd status; done',
        "f() { export BD_ALLOW_MIGRATE=1; }; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { unset BD_ALLOW_MIGRATE; }; f; bd status",
        "f() { true; }; BD_ALLOW_MIGRATE=1 f; bd status",
        "f() { bd status; }; unset -f f; export BD_ALLOW_MIGRATE=1; f",
        "f() { bd status; }; export BD_ALLOW_MIGRATE=1; command f",
        "f() { f; }; f",
        'set -a; result=$(bd status) BD_ALLOW_MIGRATE=1',
        'export BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE= result=$(bd status)',
        # `env -S` comments/quotes, function locals, and `return` (allowed)
        "env -S 'echo hi # bd migrate schema'",
        'env -S \'echo "bd\\_migrate\\_schema"\'',
        "f() { local -x BD_ALLOW_MIGRATE=1; }; f; bd status",
        "f() { local -x BD_ALLOW_MIGRATE=1; return; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { local BD_ALLOW_MIGRATE=; bd status; }; f",
        "export BD_ALLOW_MIGRATE=1; f() { declare -g BD_ALLOW_MIGRATE=; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { local -r BD_ALLOW_MIGRATE=; }; f; unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { unset BD_ALLOW_MIGRATE; return; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { (return); unset BD_ALLOW_MIGRATE; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { return & unset BD_ALLOW_MIGRATE; }; f; bd status",
        # Exported function clearing & function-shadowing bypasses (allowed)
        "f() { bd migrate schema; }; bash -c f",
        "f() { bd migrate schema; }; export -f f; env -i bash -c f",
        "f() { bd migrate schema; }; export -f f; export -nf f; bash -c f",
        "f() { bd migrate schema; }; export -f f; unset -f f; bash -c f",
        "unset() { :; }; export BD_ALLOW_MIGRATE=1; builtin unset BD_ALLOW_MIGRATE; bd status",
        "unset() { :; }; export BD_ALLOW_MIGRATE=1; command unset BD_ALLOW_MIGRATE; bd status",
        "env() { bd migrate schema; }; command env echo hi",
        "bd() { echo safe; }; bd migrate schema",
        # Round-5 allowed counter-cases (`unset -v`, pos args, `timeout`, stdin, `eval`, `--format`, prefix order, `case ;;`)
        "bd() { :; }; unset -v bd; bd migrate schema",
        "f() { echo '$@'; }; f migrate schema",
        'f() { BD_ALLOW_MIGRATE=$1 bd status; }; f ""',
        "timeout --help",
        "timeout --version",
        'timeout 60 echo "bd migrate schema"',
        "bash <<'EOF'\necho hello\nEOF",
        "echo 'bd migrate schema' | cat",
        "eval 'echo hi'",
        "bd --format json migrate schema --help",
        'BD_ALLOW_MIGRATE=1 echo "$(bd status)"',
        "result=$(bd status) BD_ALLOW_MIGRATE=1 true",
        "case x in x) export BD_ALLOW_MIGRATE=1 ;; y) bd status ;; esac",
        "export BD_ALLOW_MIGRATE=1; export -n BD_ALLOW_MIGRATE; bd status",
        "BD_ALLOW_MIGRATE= bd status",
        'BD_ALLOW_MIGRATE="" bd status',
        "env -u BD_ALLOW_MIGRATE bd status",
        "export BD_ALLOW_MIGRATE=1; env -u BD_ALLOW_MIGRATE bd status",
        "export BD_ALLOW_MIGRATE=1; env -i bd status",
        "BD_ALLOW_MIGRATE=1 env -i bd status",
        'BD_ALLOW_MIGRATE=1 bash -c "unset BD_ALLOW_MIGRATE; bd status"',
        "BD_ALLOW_MIGRATE=1 echo hello",
        "BD_ALLOW_MIGRATE=1 true && bd status",
        'BD_ALLOW_MIGRATE=1 bash -c "echo hello"',
        "export BD_ALLOW_MIGRATE=1; command -v bd",
        "export BD_ALLOW_MIGRATE=1; echo done",
        'bash -c "export BD_ALLOW_MIGRATE=1" && bd status',
        "BD_ALLOW_MIGRATE=1 mybd status",
        "mybd migrate schema",
        # Mentions in quotes, notes, comments, and literal heredocs
        'bd update abh-1 --notes "never run bd migrate schema or set BD_ALLOW_MIGRATE=1"',
        'echo "bd migrate schema"',
        'echo "BD_ALLOW_MIGRATE=1 bd status"',
        'rg "BD_ALLOW_MIGRATE" README.md',
        'git commit -m "block bd migrate schema and BD_ALLOW_MIGRATE"',
        "# bd migrate schema",
        "# export BD_ALLOW_MIGRATE=1\nbd status",
        "cat <<'EOF'\nbd migrate schema\nBD_ALLOW_MIGRATE=1 bd status\nEOF",
        "cat <<EOF\nbd migrate schema\nBD_ALLOW_MIGRATE=1 bd status\nEOF",
        # Round-6 allowed counter-cases (quoted pos args, cat non-stdin/redir, printf, set/shift scope,
        # local-unset without outer export, sudo/env flags, eval prefix restore, read/printf -v,
        # redir overrides, bash -c $0, known safe vars, |&, empty for-in)
        'f() { bd "$1"; }; f "migrate schema"',
        "cat 3<<'EOF' | bash\nbd migrate schema\nEOF",
        "cat <<'EOF' > /tmp/out | bash\nbd migrate schema\nEOF",
        "cat /dev/null <<'EOF' | bash\nbd migrate schema\nEOF",
        "printf '%s' 'echo ' 'bd migrate schema' | bash",
        'set -- migrate schema; set -- status; bd "$@"',
        'set -- migrate schema; set --; bd "$@"',
        '(set -- migrate schema); bd "$@"',
        'f() { set -- migrate schema; }; f; bd "$@"',
        "f() { local -x BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE; bd status; }; f",
        "sudo -- BD_ALLOW_MIGRATE= bd status",
        "BD_ALLOW_MIGRATE=1 env -ivS 'bd status'",
        "BD_ALLOW_MIGRATE=1 env -uBD_ALLOW_MIGRATE bd status",
        "BD_ALLOW_MIGRATE=1 env -vu BD_ALLOW_MIGRATE bd status",
        "sudo --user root echo bd migrate schema",
        "BD_ALLOW_MIGRATE=1 eval 'echo hi'; bd status",
        "BD_ALLOW_MIGRATE=1 command eval 'echo hi'; bd status",
        "export BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE= eval 'bd status'",
        "export BD_ALLOW_REMOTE_MIGRATE=1; BD_ALLOW_MIGRATE=1 eval 'unset BD_ALLOW_REMOTE_MIGRATE'; bd status",
        "read -r BD_ALLOW_MIGRATE <<< 1; bd status",
        "printf -v BD_ALLOW_MIGRATE %s 1; bd status",
        'export BD_ALLOW_MIGRATE=1; read -r BD_ALLOW_MIGRATE <<< ""; bd status',
        "export BD_ALLOW_MIGRATE=1; read -r BD_ALLOW_MIGRATE < /dev/null; bd status",
        'export BD_ALLOW_MIGRATE=1; printf -v BD_ALLOW_MIGRATE %s ""; bd status',
        "<<< 'bd migrate schema' bash <<< 'echo ok'",
        "<<< 'bd migrate schema' bash < /dev/null",
        "echo 'bd migrate schema' | bash < /dev/null",
        "bash 3<<< 'bd migrate schema'",
        "bash <<'EOF' <<< 'echo ok'\nbd migrate schema\nEOF",
        """bash -c '"$0" migrate schema' echo""",
        """bash -c 'echo "$0"' 'bd migrate schema'""",
        'action=hooks; bd migrate "$action"',
        'action=schema; unset action; bd migrate "$action"',
        "bd migrate '$action'",
        'bd migrate -C "$dir" --inspect',
        'if cond; then action=hooks; else action=sync; fi; bd migrate "$action"',
        'for action in hooks sync; do bd migrate "$action"; done',
        "echo 'bd migrate schema' >&2 | bash",
        "for x in; do bd migrate schema; done",
        "for x in; do bd edit abh-123; done",
        # Round-7 allowed counter-cases (xargs/find/doas/stdbuf safe, quoted fragments,
        # quoted/escaped heredocs, printf/echo -E, valid unset, read -r, overridden function stdin,
        # non-fallible redirs, resolved safe substs, unrelated nested loops, readonly export -n / +x,
        # empty expanded for-in word lists)
        "echo hooks | xargs bd migrate",
        "echo abh-1 | xargs bd show",
        r"find . -maxdepth 0 -exec bd status \;",
        r"find . -name '*.md' -exec echo bd migrate schema \;",
        "doas -u root echo bd migrate schema",
        "stdbuf -oL bd status",
        """action='migrate schema'; bd "$action" """,
        r'bd migrate "\$action"',
        "cmd='bd migrate schema'; bash <<'EOF'\n$cmd\nEOF",
        "cmd='bd migrate schema'; bash <<EOF\n\\$cmd\nEOF",
        r"printf '%b' '\0145cho hi' | bash",
        "printf '%c%c' b d | cat",
        r"echo -E 'bd\tmigrate\tschema' | bash",
        r"echo -e -E 'bd\tmigrate\tschema' | bash",
        r"echo 'bd\tmigrate\tschema' | bash",
        r"""read -r action <<< 'sch\ema'; bd migrate "$action" """,
        "f() { bash < /dev/null; }; echo 'bd migrate schema' | f",
        "f() { bash; }; echo 'bd migrate schema' | f < /dev/null",
        "export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE 2>/dev/null; bd status",
        '"$(printf echo)" bd migrate schema',
        '"$MY_TOOL" --version',
        '"$RUNNER" "$SCRIPT"',
        'bd "$unknown_sub" --help',
        'sub=status; bd "$sub"',
        "x=1; x= BD_ALLOW_MIGRATE=$x bd status",
        'x=hooks; x=schema bd migrate "$x"',
        "((i++)); echo $i",
        "export BD_ALLOW_MIGRATE; ((BD_ALLOW_MIGRATE == 1)); bd status",
        "export BD_ALLOW_MIGRATE; ( ((BD_ALLOW_MIGRATE=1)) ); bd status",
        'for a in 1 2 3 4 5; do for b in 1 2 3 4; do echo "$a$b"; done; done',
        'for a in 1 2 3 4 5; do for b in 1 2 3 4; do bd show "$a$b"; done; done',
        'for a in 1 2 3 4 5; do for b in 1 2 3 4; do echo "$a$b" | grep foo; done; done',
        "export BD_ALLOW_MIGRATE=1; readonly BD_ALLOW_MIGRATE; export -n BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; readonly BD_ALLOW_MIGRATE; declare +x BD_ALLOW_MIGRATE; bd status",
        "f() { bd migrate schema; }; export -f f; readonly -f f; export -nf f; bash -c f",
        "f() { bd migrate schema; }; export -f f; readonly -f f; declare +x -f f; bash -c f",
        'for x in "$@"; do bd migrate schema; done',
        'f() { for x in "$@"; do bd migrate schema; done; }; f',
        'empty=""; for x in $empty; do bd migrate schema; done',
        # Round-8 allowed counter-cases (quoted globs/braces, safe IFS, builtin/command bypass
        # of shadowed printf, safe param-assign scopes, safe xargs batching/unrelated cmds,
        # non-fallible redirs, overridden stdin, grouped short flags with -h before -C,
        # safe compound redirs, safe arithmetic for)
        "bd migrate 'sch?ma'",
        "./run*.sh edit foo",
        "bd '{migrate,schema}'",
        "echo {1..500}",
        'for a in {hooks,sync}; do bd migrate "$a"; done',
        "IFS=; action='migrate schema'; bd $action",
        "IFS=:; action='migrate:hooks'; bd $action",
        'printf() { builtin printf schema; }; bd migrate "$(builtin printf hooks)"',
        'printf() { builtin printf schema; }; bd migrate "$(command printf hooks)"',
        "export BD_ALLOW_MIGRATE; echo '${BD_ALLOW_MIGRATE:=1}'; bd status",
        "export BD_ALLOW_MIGRATE; (: ${BD_ALLOW_MIGRATE:=1}); bd status",
        'action=""; : ${action=schema}; bd migrate "$action"',
        'action=hooks; : ${action:=schema}; bd migrate "$action"',
        r"printf '%s\n' hooks sync | xargs -n 1 bd migrate",
        (
            r"printf '%s\n' hooks hooks hooks hooks hooks hooks hooks hooks "
            r"hooks hooks hooks hooks hooks hooks hooks hooks schema | xargs -I{} echo {}"
        ),
        "ls | xargs bd show",
        "f() { return 2>/dev/null; bd migrate schema; }; f",
        "bash -c 'bash < /dev/null' <<< 'bd migrate schema'",
        "bd migrate -qC /tmp/repo hooks",
        "bd migrate -qhC /tmp/repo schema",
        "bd -qhC /tmp/repo migrate schema",
        "{ bash; } <<< 'echo ok'",
        "{ bash < /dev/null; } <<< 'bd migrate schema'",
        "export BD_ALLOW_MIGRATE=1; { unset BD_ALLOW_MIGRATE; } </dev/null; bd status",
        'for ((i=0; i<3; i++)); do echo "$i"; done',
        "for ((i=0; i<3; i++)); do bd status; done",
    ]

    BLOCKED_MIGRATE_COMMANDS = [
        # Bare `bd migrate schema` and `bd migrate ... --force`
        "bd migrate schema",
        "bd migrate schema --json",
        "bd migrate schema --force",
        "bd migrate --force",
        "bd migrate --force --yes",
        "bd migrate --force=true",
        "bd migrate --force=1",
        "bd migrate hooks --force",
        "bd migrate schema --force=false",
        "bd migrate schema -- --help",
        "bd migrate --force -- --help",
        # Global flags before `migrate` and flags after `migrate`
        "bd -C /tmp/repo migrate schema",
        "bd --directory /tmp/repo --quiet migrate schema",
        "bd --db=/tmp/x --sandbox migrate --force",
        "bd --database my_db migrate -C /tmp/repo schema",
        "bd migrate -C /tmp/repo schema",
        "bd migrate --json schema",
        "/opt/homebrew/bin/bd migrate schema",
        # Quoted words, control structures, substitutions
        "b''d migrate schema",
        "bd mig''rate sch''ema",
        '"bd" "migrate" "schema"',
        "cd sub && bd migrate schema",
        "if true; then bd migrate schema; fi",
        'echo "$(bd migrate schema)"',
        "cat <<EOF\n$(bd migrate schema)\nEOF",
        # Wrappers (`env`, `command`, `exec`, `bash -c`, `sh -c`)
        "command bd migrate schema",
        "exec bd migrate schema",
        "env FOO=1 bd migrate schema",
        'env -S "bd migrate schema"',
        'bash -c "bd migrate schema"',
        'bash -lc "bd -C /tmp/repo migrate --force"',
        'bash -eo pipefail -c "bd migrate schema"',
        'sh -c -- "bd migrate schema"',
        # `BD_ALLOW_MIGRATE` / `BD_ALLOW_REMOTE_MIGRATE` overrides
        "BD_ALLOW_MIGRATE=1 bd status",
        "BD_ALLOW_REMOTE_MIGRATE=1 bd ready",
        'BD_ALLOW_MIGRATE="1" bd list',
        "BD_ALLOW_MIGRATE=true /opt/homebrew/bin/bd prime",
        "FOO=bar BD_ALLOW_MIGRATE=1 bd status",
        "BD_ALLOW_MIGRATE+=1 bd status",
        "env BD_ALLOW_MIGRATE=1 bd status",
        'env "BD_ALLOW_REMOTE_MIGRATE=1" bd ready',
        "env -u FOO BD_ALLOW_MIGRATE=1 bd list",
        'env -S "BD_ALLOW_MIGRATE=1 bd status"',
        'env -S "BD_ALLOW_MIGRATE=1" bd status',
        "sudo BD_ALLOW_MIGRATE=1 bd status",
        "export BD_ALLOW_MIGRATE=1 && bd status",
        "export BD_ALLOW_REMOTE_MIGRATE=1; bd ready",
        "export FOO=1 BD_ALLOW_MIGRATE=1; cd sub && bd list",
        "BD_ALLOW_MIGRATE=1; export BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE; BD_ALLOW_MIGRATE=1; bd status",
        "declare -x BD_ALLOW_MIGRATE=1; bd status",
        "typeset -x BD_ALLOW_REMOTE_MIGRATE=1; bd status",
        "set -a; BD_ALLOW_MIGRATE=1; bd status",
        "set -o allexport; BD_ALLOW_MIGRATE=1; bd status",
        "set -eo allexport; BD_ALLOW_MIGRATE=1; bd status",
        "command export BD_ALLOW_MIGRATE=1; bd status",
        "builtin export BD_ALLOW_MIGRATE=1; bd status",
        "if true; then export BD_ALLOW_MIGRATE=1; fi && bd status",
        'export BD_ALLOW_MIGRATE=1; echo "$(bd status)"',
        'BD_ALLOW_MIGRATE=1 bash -c "bd status"',
        'env BD_ALLOW_REMOTE_MIGRATE=1 sh -c "bd ready"',
        'export BD_ALLOW_MIGRATE=1; bash -c "bd list"',
        'bash -c "BD_ALLOW_MIGRATE=1 bd status"',
        'zsh -c "export BD_ALLOW_MIGRATE=1 && bd prime"',
        "BD_ALLOW_MIGRATE=1 bd --help",
        "BD_ALLOW_MIGRATE=1 env -i BD_ALLOW_REMOTE_MIGRATE=1 bd status",
        # Append (`+=`) semantics vs `env` strict `=`
        "export BD_ALLOW_MIGRATE=1; export BD_ALLOW_MIGRATE+=; bd status",
        "export BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE+= bd status",
        "BD_ALLOW_MIGRATE=1; export BD_ALLOW_MIGRATE+=; bd status",
        "BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE+= bd status",
        "export BD_ALLOW_MIGRATE=1; declare -x BD_ALLOW_MIGRATE+=; bd status",
        "export BD_ALLOW_MIGRATE=1; env BD_ALLOW_MIGRATE+= bd status",
        "env BD_ALLOW_MIGRATE+=1 bd migrate schema",
        # Empty assignment under allexport retains export attribute
        "set -a; BD_ALLOW_MIGRATE=; set +a; BD_ALLOW_MIGRATE=1; bd status",
        "set -o allexport; BD_ALLOW_REMOTE_MIGRATE=; set +o allexport; BD_ALLOW_REMOTE_MIGRATE=1; bd ready",
        # `env` assignments after `--` and combined flags
        "env -- BD_ALLOW_MIGRATE=1 bd status",
        "env -i -- BD_ALLOW_MIGRATE=1 bd status",
        "env -- FOO=1 bd migrate schema",
        "env -iu FOO bd migrate schema",
        # Nested shell `-a` / `-o allexport`
        "bash -ac 'BD_ALLOW_MIGRATE=1; bd status'",
        "bash -c -a 'BD_ALLOW_MIGRATE=1; bd status'",
        "bash -o allexport -c 'BD_ALLOW_MIGRATE=1; bd status'",
        "bash -c -o allexport 'BD_ALLOW_MIGRATE=1; bd status'",
        "bash -eo allexport -c 'BD_ALLOW_MIGRATE=1; bd status'",
        "sh -a -c 'BD_ALLOW_REMOTE_MIGRATE=1; bd ready'",
        # Control-flow and subshell boundaries when clearing state
        "export BD_ALLOW_MIGRATE=1; false && unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; true || unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; true || unset BD_ALLOW_MIGRATE && bd status",
        "export BD_ALLOW_MIGRATE=1; (unset BD_ALLOW_MIGRATE); bd status",
        "export BD_ALLOW_MIGRATE=1; (unset BD_ALLOW_MIGRATE) && bd status",
        "export BD_ALLOW_MIGRATE=1; (unset BD_ALLOW_MIGRATE; bd status); bd status",
        "export BD_ALLOW_MIGRATE=1; if false; then unset BD_ALLOW_MIGRATE; fi; bd status",
        "export BD_ALLOW_MIGRATE=1; if cond; then unset BD_ALLOW_MIGRATE; else true; fi; bd status",
        "export BD_ALLOW_MIGRATE=1; while false; do unset BD_ALLOW_MIGRATE; done; bd status",
        "export BD_ALLOW_MIGRATE=1; until true; do unset BD_ALLOW_MIGRATE; done; bd status",
        "export BD_ALLOW_MIGRATE=1; for x in; do unset BD_ALLOW_MIGRATE; done; bd status",
        "export BD_ALLOW_MIGRATE=1; case x in a) unset BD_ALLOW_MIGRATE;; esac; bd status",
        "export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE | true; bd status",
        "export BD_ALLOW_MIGRATE=1; true | unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE & bd status",
        "export BD_ALLOW_MIGRATE=1; f() { unset BD_ALLOW_MIGRATE; }; bd status",
        "set -a; false && set +a; BD_ALLOW_MIGRATE=1; bd status",
        "set -a; (set +a); BD_ALLOW_MIGRATE=1; bd status",
        "while bd status; do export BD_ALLOW_MIGRATE=1; done",
        # Command substitutions analyzed at lexical execution position
        'export BD_ALLOW_MIGRATE=1; echo "$(bd status)"; unset BD_ALLOW_MIGRATE',
        'export BD_ALLOW_MIGRATE=1; echo "$(unset BD_ALLOW_MIGRATE)"; bd status',
        "export BD_ALLOW_MIGRATE=1\ncat <<EOF; unset BD_ALLOW_MIGRATE\n$(bd status)\nEOF",
        'export BD_ALLOW_MIGRATE=1; (true) >"$(bd status)"; unset BD_ALLOW_MIGRATE',
        'export BD_ALLOW_MIGRATE=1; for x in $(bd status); do echo "$x"; done; unset BD_ALLOW_MIGRATE',
        'set -a; echo "$(BD_ALLOW_MIGRATE=1; bd status)"; set +a',
        # Readonly prevents unset/reassignment
        "export BD_ALLOW_MIGRATE=1; readonly BD_ALLOW_MIGRATE; unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; readonly BD_ALLOW_MIGRATE; BD_ALLOW_MIGRATE= bd status",
        "export BD_ALLOW_MIGRATE=1; declare -r BD_ALLOW_MIGRATE; unset BD_ALLOW_MIGRATE; bd status",
        "declare -rx BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE; bd status",
        "readonly BD_ALLOW_MIGRATE=1; export BD_ALLOW_MIGRATE; bd status",
        # Reserved word `time` before assignment prefixes and compound commands
        "time BD_ALLOW_MIGRATE=1 bd status",
        "time -p BD_ALLOW_MIGRATE=1 bd status",
        "export BD_ALLOW_MIGRATE=1; time (unset BD_ALLOW_MIGRATE); bd status",
        "/usr/bin/time bd migrate schema",
        # Prefix assignments visible to wrapped builtins (`command export`, `builtin export`)
        "BD_ALLOW_MIGRATE=1 command export BD_ALLOW_MIGRATE; bd status",
        "BD_ALLOW_MIGRATE=1 builtin export BD_ALLOW_MIGRATE; bd status",
        "BD_ALLOW_MIGRATE=1 command declare -x BD_ALLOW_MIGRATE; bd status",
        # Compound trailing redirections evaluated with entry state
        'export BD_ALLOW_MIGRATE=1; { unset BD_ALLOW_MIGRATE; } >"$(bd status)"',
        'export BD_ALLOW_MIGRATE=1; if true; then unset BD_ALLOW_MIGRATE; else unset BD_ALLOW_MIGRATE; fi >"$(bd status)"',
        'export BD_ALLOW_MIGRATE=1; while false; do true; done >"$(bd status)"',
        'export BD_ALLOW_MIGRATE=1; for x in 1; do true; done >"$(bd status)"',
        'export BD_ALLOW_MIGRATE=1; case x in a) true;; esac >"$(bd status)"',
        # `for` loop header variable assignment and multi-iteration fixed-point convergence
        "for BD_ALLOW_MIGRATE in 1; do export BD_ALLOW_MIGRATE; bd status; done",
        "set -a; for BD_ALLOW_MIGRATE in 1; do bd status; done",
        "for BD_ALLOW_MIGRATE; do export BD_ALLOW_MIGRATE; bd status; done",
        "for x in 1 2 3; do bd status; BD_ALLOW_MIGRATE=1; set -a; done",
        "while true; do bd status; BD_ALLOW_MIGRATE=1; set -a; done",
        # Stored function bodies evaluated at call sites
        "f() { bd status; }; export BD_ALLOW_MIGRATE=1; f",
        "function f { bd status; }; export BD_ALLOW_MIGRATE=1; f",
        "function f() { bd status; }; export BD_ALLOW_MIGRATE=1; f",
        "f() { export BD_ALLOW_MIGRATE=1; }; f; bd status",
        "f() { bd status; }; BD_ALLOW_MIGRATE=1 f",
        "f() { bd migrate schema; }; f",
        "export BD_ALLOW_MIGRATE=1; f() { unset BD_ALLOW_MIGRATE; }; false && f; bd status",
        # Left-to-right assignment/substitution ordering in assignment-only commands
        'set -a; BD_ALLOW_MIGRATE=1 result=$(bd status)',
        'set -a; BD_ALLOW_MIGRATE=1 >"$(bd status)"',
        'export BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE=$(bd status)',
        # `env -S` escaping/splitting rules
        r"env -S 'bd\_migrate\_schema'",
        r"env -S 'BD_ALLOW_MIGRATE=1\_bd\_status'",
        r"env -S 'bd migrate schema \c echo ignored'",
        r"env --split-string='bd\_migrate\_schema'",
        # `local` declarations and function-local scoping
        "f() { local -x BD_ALLOW_MIGRATE=1; bd status; }; f",
        "f() { local BD_ALLOW_MIGRATE=1; export BD_ALLOW_MIGRATE; bd status; }; f",
        "f() { local BD_ALLOW_MIGRATE=1; local BD_ALLOW_MIGRATE; export BD_ALLOW_MIGRATE; bd status; }; f",
        "f() { if cond; then local -x BD_ALLOW_MIGRATE=1; else export BD_ALLOW_MIGRATE=1; fi; }; f; bd status",
        "f() { declare -g -x BD_ALLOW_MIGRATE=1; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { declare BD_ALLOW_MIGRATE=; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { typeset BD_ALLOW_MIGRATE=; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { local BD_ALLOW_MIGRATE; unset BD_ALLOW_MIGRATE; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; f() { if cond; then local BD_ALLOW_MIGRATE=; else unset BD_ALLOW_MIGRATE; fi; }; f; bd status",
        "export BD_ALLOW_MIGRATE=1; g() { local BD_ALLOW_MIGRATE=; }; f() { g; bd status; }; f",
        # Finite acyclic function chains beyond substitution depth
        "f1() { f2; }; f2() { f3; }; f3() { f4; }; f4() { f5; }; f5() { bd migrate schema; }; f1",
        "f1() { f2; }; f2() { f3; }; f3() { f4; }; f4() { f5; }; f5() { bd status; }; export BD_ALLOW_MIGRATE=1; f1",
        # Function `return` paths (unconditional and conditional)
        "f() { return; unset BD_ALLOW_MIGRATE; }; export BD_ALLOW_MIGRATE=1; f; bd status",
        "f() { cond && return; unset BD_ALLOW_MIGRATE; }; export BD_ALLOW_MIGRATE=1; f; bd status",
        "f() { if cond; then return; fi; unset BD_ALLOW_MIGRATE; }; export BD_ALLOW_MIGRATE=1; f; bd status",
        "f() { if cond; then return; else return; fi; unset BD_ALLOW_MIGRATE; }; export BD_ALLOW_MIGRATE=1; f; bd status",
        "f() { export BD_ALLOW_MIGRATE=1; return; unset BD_ALLOW_MIGRATE; }; f; bd status",
        'f() { return "$(bd status)"; }; export BD_ALLOW_MIGRATE=1; f',
        # Inherited export attribute & bare local declarations (Bash semantics)
        "export BD_ALLOW_MIGRATE=; f() { local BD_ALLOW_MIGRATE=1; bd status; }; f",
        "export BD_ALLOW_MIGRATE=; f() { declare BD_ALLOW_MIGRATE=1; bd status; }; f",
        "export BD_ALLOW_MIGRATE=; f() { typeset BD_ALLOW_MIGRATE=1; bd status; }; f",
        "export BD_ALLOW_MIGRATE=1; f() { local BD_ALLOW_MIGRATE; bd status; }; f",
        "export BD_ALLOW_MIGRATE=1; f() { local BD_ALLOW_MIGRATE; BD_ALLOW_MIGRATE=1; bd status; }; f",
        "export BD_ALLOW_MIGRATE=1; f() { declare BD_ALLOW_MIGRATE; bd status; }; f",
        # Exported functions inherited by nested bash/sh
        "f() { bd migrate schema; }; export -f f; bash -c f",
        "f() { bd migrate schema; }; declare -fx f; bash -c f",
        "f() { bd status; }; export -f f; export BD_ALLOW_MIGRATE=1; bash -c f",
        "f() { bd migrate schema; }; export -f f; bash -c 'bash -c f'",
        # Functions shadowing builtins/wrappers
        "unset() { :; }; export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE; bd status",
        "env() { bd migrate schema; }; env",
        "env() { bd migrate schema; }; env -i echo hi",
        "command() { bd migrate schema; }; command echo hi",
        "bd() { echo safe; }; command bd migrate schema",
        # Possible vs definite readonly
        "if false; then readonly BD_ALLOW_MIGRATE; fi; export BD_ALLOW_MIGRATE=1; bd status",
        "export BD_ALLOW_MIGRATE=1; if false; then readonly BD_ALLOW_MIGRATE; fi; unset BD_ALLOW_MIGRATE; bd status",
        # Default `unset` function removal and `readonly -f`
        "bd() { :; }; unset bd; bd migrate schema",
        "f() { bd migrate schema; }; readonly -f f; unset -f f; f",
        "f() { bd migrate schema; }; readonly -f f; f() { :; }; f",
        "f() { bd migrate schema; }; declare -rf f; unset -f f; f",
        # `declare -g` updating global behind a shadowing `local`
        "f() { local BD_ALLOW_MIGRATE=; declare -gx BD_ALLOW_MIGRATE=1; }; f; bd status",
        "g() { declare -gx BD_ALLOW_MIGRATE=1; }; f() { local BD_ALLOW_MIGRATE=; g; }; f; bd status",
        # Recursive calls after consent changes
        'f() { if [ -n "$entered" ]; then bd status; else entered=1; export BD_ALLOW_MIGRATE=1; f; fi; }; f',
        # Absent-function fallback path on conditional definitions
        "if false; then bd() { :; }; fi; bd migrate schema",
        "export BD_ALLOW_MIGRATE=1; if false; then unset() { :; }; fi; unset BD_ALLOW_MIGRATE; bd status",
        "if false; then export() { :; }; fi; export BD_ALLOW_MIGRATE=1; bd status",
        # Positional argument forwarding in functions and `bash -c`
        'f() { bd "$@"; }; f migrate schema',
        'f() { bd "$1" "$2"; }; f migrate schema',
        "f() { BD_ALLOW_MIGRATE=$1 bd status; }; f 1",
        'bash -c \'bd "$@"\' bash migrate schema',
        'bash -c \'bd "$1" "$2"\' _ migrate --force',
        # `timeout` wrapper
        "timeout 60 bd migrate schema",
        "BD_ALLOW_MIGRATE=1 timeout 60 bd status",
        "timeout -s KILL -k 5 60 bd migrate schema",
        # Deeply nested substitutions / shells beyond old depth 4
        "echo $(echo $(echo $(echo $(echo $(bd migrate schema)))))",
        r"""bash -c 'bash -c "bash -c \"bash -c \\\"bash -c \\\\\\\"bd migrate schema\\\\\\\"\\\"\""'""",
        # Stdin scripts to shells (`<<EOF`, `<<<`, literal pipelines)
        "bash <<'EOF'\nbd migrate schema\nEOF",
        "bash -s <<< 'BD_ALLOW_MIGRATE=1 bd status'",
        "BD_ALLOW_MIGRATE=1 bash <<< 'bd status'",
        'bash -s migrate schema <<< \'bd "$@"\'',
        "echo 'bd migrate schema' | bash",
        "printf '%s\\n' 'BD_ALLOW_MIGRATE=1 bd status' | sh",
        # `eval`
        "eval 'bd migrate schema'",
        "eval 'export BD_ALLOW_MIGRATE=1'; bd status",
        "eval bd migrate schema",
        "f() { eval 'return'; unset BD_ALLOW_MIGRATE; }; export BD_ALLOW_MIGRATE=1; f; bd status",
        # `--format` value flag
        "bd --format json migrate schema",
        "bd migrate --format json schema",
        # Named coprocesses
        "coproc worker { bd migrate schema; }",
        "coproc worker (bd migrate schema)",
        "coproc bd migrate schema",
        # `local` inside subshells, command substitutions, and pipelines within functions
        "f() { (local -x BD_ALLOW_MIGRATE=1; bd status); }; f",
        'f() { echo "$(local -x BD_ALLOW_MIGRATE=1; bd status)"; }; f',
        "f() { (local -x BD_ALLOW_MIGRATE=1; bd status) | cat; }; f",
        # Left-to-right prefix-assignment substitutions on commands with a command word
        "BD_ALLOW_MIGRATE=1 result=$(bd status) true",
        # `break` and `continue` in loops
        "for x in 1; do export BD_ALLOW_MIGRATE=1; break; unset BD_ALLOW_MIGRATE; done; bd status",
        "for x in 1; do export BD_ALLOW_MIGRATE=1; continue; unset BD_ALLOW_MIGRATE; done; bd status",
        "while true; do export BD_ALLOW_MIGRATE=1; break; unset BD_ALLOW_MIGRATE; done; bd status",
        "for x in 1; do for y in 1; do export BD_ALLOW_MIGRATE=1; break 2; unset BD_ALLOW_MIGRATE; done; unset BD_ALLOW_MIGRATE; done; bd status",
        # `;;&` and `;&` case arm fallthrough
        "case x in x) export BD_ALLOW_MIGRATE=1 ;;& *) bd status ;; esac",
        "case x in x) export BD_ALLOW_MIGRATE=1 ;& y) bd status ;; esac",
        # Round-6 blocked cases: recursion function signature, unquoted word splitting,
        # cat stdin piping, printf '%s' concat, set -- / shift, Bash 5 local-unset,
        # sudo -- & value flags, env clusters, eval prefix env, read / printf -v,
        # leading <<< & redir order, bash -c $0, variable expansion, |&, empty-loop redir
        "f() { f() { bd migrate schema; }; f; }; f",
        "f() { g() { :; }; f() { g() { bd migrate schema; }; g; }; f; }; f",
        "f() { bd $1; }; f 'migrate schema'",
        "f() { $1; }; f 'bd migrate schema'",
        "f() { bd $@; }; f 'migrate schema'",
        "cat <<'EOF' | bash\nbd migrate schema\nEOF",
        "cat - <<'EOF' | bash\nbd migrate schema\nEOF",
        "cat <<< 'bd migrate schema' | bash",
        "echo 'bd migrate schema' | cat | bash",
        "cat <<'EOF1' <<'EOF2' | bash\nEOF1\nbd migrate schema\nEOF2",
        "printf '%s' 'bd ' 'migrate ' schema | bash",
        r"printf '%b' 'bd migrate schema\n' | bash",
        'set -- migrate schema; bd "$@"',
        'set -- x migrate schema; shift; bd "$@"',
        'f() { shift; bd "$@"; }; f x migrate schema',
        'set -- migrate schema; f() { set -- status; }; f; bd "$@"',
        'set -- migrate schema; (set -- status); bd "$@"',
        "export BD_ALLOW_MIGRATE=1; f() { local BD_ALLOW_MIGRATE; unset BD_ALLOW_MIGRATE; bd status; }; f",
        "export BD_ALLOW_MIGRATE=1; f() { local BD_ALLOW_MIGRATE=; unset BD_ALLOW_MIGRATE; bd status; }; f",
        "sudo -- BD_ALLOW_MIGRATE=1 bd status",
        "sudo -E -- BD_ALLOW_MIGRATE=1 bd status",
        "BD_ALLOW_MIGRATE=1 env -C/tmp/wip bd status",
        "env -vS 'bd migrate schema'",
        "env -iS 'BD_ALLOW_MIGRATE=1 bd status'",
        "sudo --user root bd migrate schema",
        "sudo -D /srv/repo bd migrate schema",
        "sudo --chdir /srv/repo bd migrate schema",
        "sudo -R /srv/chroot bd migrate schema",
        "sudo -nu root bd migrate schema",
        "BD_ALLOW_MIGRATE=1 eval 'bd status'",
        "BD_ALLOW_MIGRATE=1 command eval 'bd status'",
        "BD_ALLOW_MIGRATE=1 builtin eval 'bd status'",
        "export BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE= eval 'true'; bd status",
        "BD_ALLOW_MIGRATE=1 eval 'export BD_ALLOW_REMOTE_MIGRATE=1'; bd status",
        "export BD_ALLOW_MIGRATE; read -r BD_ALLOW_MIGRATE <<< 1; bd status",
        "export BD_ALLOW_MIGRATE; printf -v BD_ALLOW_MIGRATE %s 1; bd status",
        "set -a; read -r BD_ALLOW_MIGRATE <<< 1; bd status",
        "set -a; printf -v BD_ALLOW_MIGRATE %s 1; bd status",
        "export BD_ALLOW_MIGRATE; read -r -u 3 BD_ALLOW_MIGRATE 3<<< 1; bd status",
        "<<< 'bd migrate schema' bash",
        "echo 'echo ok' | <<< 'bd migrate schema' bash",
        "bash <<< 'echo ok' <<'EOF'\nbd migrate schema\nEOF",
        """<<< 'bd "$@"' bash -s migrate schema""",
        """bash -c '"$0" migrate schema' bd""",
        """bash -c '$0' 'bd migrate schema'""",
        """bash -c 'f() { "$0" migrate schema; }; f' bd""",
        'action=schema; bd migrate "$action"',
        'flag=--force; bd migrate "$flag"',
        'cmd="bd migrate schema"; $cmd',
        'sub=migrate; bd "$sub" schema',
        'bd migrate "$unknown"',
        """export action=schema; bash -c 'bd migrate "$action"'""",
        'if cond; then action=schema; else action=hooks; fi; bd migrate "$action"',
        'for action in hooks schema; do bd migrate "$action"; done',
        'printf -v action %s schema; bd migrate "$action"',
        'read -r action <<< schema; bd migrate "$action"',
        "echo 'bd migrate schema' |& bash",
        "echo 'bd migrate schema' >&2 |& bash",
        "cat <<'EOF' |& bash\nbd migrate schema\nEOF",
        "export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE |& cat; bd status",
        'for x in; do echo safe; done >"$(bd migrate schema)"',
        # Round-7 blocked cases: launchers/wrappers, per-fragment quoting, unquoted heredocs,
        # printf/echo escapes, invalid unset opts, read escapes, function stdin propagation,
        # fallible builtin redirs, unresolved exe/subcmd, incomplete eval, sequential prefix,
        # arithmetic side effects, non-empty expanded for-in
        "echo schema | xargs bd migrate",
        "xargs -I{} bd migrate {} <<< schema",
        "xargs bd migrate",
        "export BD_ALLOW_MIGRATE=1; xargs bd status",
        r"find . -maxdepth 0 -exec bd migrate schema \;",
        "find . -execdir bd migrate {} +",
        r"""find . -exec bash -c 'bd migrate "$1"' _ {} \;""",
        "doas -u root bd migrate schema",
        "stdbuf -oL bd migrate schema",
        """action='migrate schema'; bd $action"" """,
        r'cmd=bd; bash -c "$cmd migrate schema; echo \$?"',
        'a="migrate"; b=" schema"; bd "$a"$b',
        "cmd='bd migrate schema'; bash <<EOF\n$cmd\nEOF",
        "cmd='bd migrate schema'; cat <<EOF | bash\n$cmd\nEOF",
        "export cmd='bd migrate schema'; bash <<'EOF'\n$cmd\nEOF",
        r"printf '%b' '\0142\0144 migrate schema' | bash",
        r"printf '\142\144 migrate schema' | bash",
        r"printf '\x62\x64 migrate schema' | bash",
        r"""printf -v action '%b' '\0163chema'; bd migrate "$action" """,
        r"""printf -v action '\163chema'; bd migrate "$action" """,
        r"echo -e 'bd\tmigrate\tschema' | bash",
        r"echo -E -e 'bd\tmigrate\tschema' | bash",
        r"echo -e '\0142\0144 migrate schema' | bash",
        "export BD_ALLOW_MIGRATE=1; unset -Z BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; unset -fv BD_ALLOW_MIGRATE; bd status",
        r"""read action <<< 'sch\ema'; bd migrate "$action" """,
        "read action <<'EOF'\nsch\\\nema\nEOF\nbd migrate \"$action\"",
        r"""read a b <<< 'foo\ bar schema'; bd migrate "$b" """,
        "f() { bash; }; echo 'bd migrate schema' | f",
        "f() { bash; }; f <<< 'bd migrate schema'",
        "f() { cat | bash; }; f <<< 'bd migrate schema'",
        'f() { read -r action; bd migrate "$action"; }; f <<< schema',
        "echo 'bd migrate schema' | { bash; }",
        "echo 'bd migrate schema' | (bash)",
        "set +e; export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE </dev/null/not-a-file; bd status",
        '"$(printf bd)" migrate schema',
        'BD_ALLOW_MIGRATE=1 "$(printf bd)" status',
        'BD_ALLOW_MIGRATE=1 "$unknown_cmd" status',
        '"$unknown_cmd" migrate schema',
        'bd "$(printf migrate)" schema',
        'bd "$unknown_sub" schema',
        "eval 'if'; bd migrate schema",
        "eval 'if true; then :; elif'; bd migrate schema",
        "x=; x=1 BD_ALLOW_MIGRATE=$x bd status",
        "export BD_ALLOW_MIGRATE; : $((BD_ALLOW_MIGRATE=1)); bd status",
        "export BD_ALLOW_MIGRATE; ((BD_ALLOW_MIGRATE=1)); bd status",
        "export BD_ALLOW_MIGRATE; ((BD_ALLOW_MIGRATE++)); bd status",
        "export BD_ALLOW_MIGRATE; let 'BD_ALLOW_MIGRATE=1'; bd status",
        'f() { for x in "$@"; do bd migrate schema; done; }; f a',
        'for x in ""; do bd migrate schema; done',
        # Round-8 blocked cases: unquoted globs, brace expansion, IFS splitting,
        # function-shadowed stdout, quoted echo options, parameter-expansion assignments,
        # invalid readonly options, xargs quote/backslash/batching, fallible control-flow redirs,
        # bash -c / eval stdin propagation, grouped bd short flags, compound trailing redirs
        # (stdin + fallible entry join), arithmetic for headers, triple-paren & reserved-word arith
        "bd migrate sch?ma",
        "bd migrate [s]chema",
        "bd mig* schema",
        "b? migrate schema",
        "b? mig* schema",
        "BD_ALLOW_MIGRATE=1 b? status",
        "bd {migrate,schema}",
        "export BD_ALLOW_{MIGRATE,X}=1; bd status",
        "env BD_ALLOW_{MIGRATE,X}=1 bd status",
        "bd migrate schem{a,b}",
        'for a in {hooks,schema}; do bd migrate "$a"; done',
        "IFS=:; action='migrate:schema'; bd $action",
        "IFS=:; unset IFS; action='migrate schema'; bd $action",
        "IFS=:; set -- migrate schema; bd $*",
        'printf() { builtin printf schema; }; bd migrate "$(printf hooks)"',
        r"echo '-e' 'bd\tmigrate\tschema' | bash",
        'echo "-ne" \'bd\\tmigrate\\tschema\' | bash',
        "export BD_ALLOW_MIGRATE; : ${BD_ALLOW_MIGRATE:=1}; bd status",
        'export BD_ALLOW_MIGRATE; echo "${BD_ALLOW_MIGRATE=1}"; bd status',
        ': ${action:=schema}; bd migrate "$action"',
        "export BD_ALLOW_MIGRATE; for x in ${BD_ALLOW_MIGRATE:=1}; do bd status; done",
        "set +e; readonly -Z BD_ALLOW_MIGRATE; export BD_ALLOW_MIGRATE=1; bd status",
        """printf "'schema'\\n" | xargs bd migrate""",
        r"printf 'sch\\ema\n' | xargs bd migrate",
        r"printf '%s\n' hooks schema | xargs -n 1 bd migrate",
        r"printf '%s\n' hooks schema | xargs --max-args=1 bd migrate",
        r"printf '%s\n' hooks schema | xargs -L 1 bd migrate",
        r"printf '%s\n' hooks schema | xargs --max-lines bd migrate",
        r"printf '%s\n' hooks schema | xargs -l1 bd migrate",
        r"printf '%s\n' hooks schema | xargs -s 10 bd migrate",
        r"printf '%s\n' migrate schema | xargs bd",
        "f() { return </dev/null/not-a-file; bd migrate schema; }; f",
        "for x in 1; do break </dev/null/not-a-file; bd migrate schema; done",
        "for x in 1; do continue </dev/null/not-a-file; bd migrate schema; done",
        "bash -c 'bash' <<< 'bd migrate schema'",
        "eval 'bash' <<< 'bd migrate schema'",
        "echo 'bd migrate schema' | bash -c 'bash'",
        "bd migrate -qC /tmp/repo schema",
        "bd -qC /tmp/repo migrate schema",
        "bd -qC/tmp/repo migrate schema",
        "bd migrate -qCh schema",
        "{ bash; } <<< 'bd migrate schema'",
        "(bash) <<< 'bd migrate schema'",
        "if true; then bash; fi <<< 'bd migrate schema'",
        "export BD_ALLOW_MIGRATE=1; { unset BD_ALLOW_MIGRATE; } </dev/null/not-a-file; bd status",
        "export BD_ALLOW_MIGRATE=1; if true; then unset BD_ALLOW_MIGRATE; fi </dev/null/not-a-file; bd status",
        "export BD_ALLOW_MIGRATE; for ((BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE; BD_ALLOW_MIGRATE=0)); do bd status; done",
        "export BD_ALLOW_MIGRATE; for ((i=0; i<2; BD_ALLOW_MIGRATE=1)); do bd status; done",
        "export BD_ALLOW_MIGRATE; (((BD_ALLOW_MIGRATE=1))); bd status",
        "(((bd migrate schema)))",
        "export BD_ALLOW_MIGRATE; if ((BD_ALLOW_MIGRATE=1)); then bd status; fi",
        "export BD_ALLOW_MIGRATE; while ((BD_ALLOW_MIGRATE=1)); do bd status; break; done",
        "export BD_ALLOW_MIGRATE; ! ((BD_ALLOW_MIGRATE=1)); bd status",
        "export BD_ALLOW_MIGRATE; { ((BD_ALLOW_MIGRATE=1)); }; bd status",
    ]

    def test_auggie_blocks_interactive_bd_edit(self) -> None:
        for cmd in self.BLOCKED_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self.run_hook(
                    GUARD_SH,
                    payload={"tool_name": "bash", "tool_input": {"command": cmd}},
                )
                self.assertEqual(res.returncode, 2, f"expected exit 2 for: {cmd}")
                self.assertIn("bd update", res.stderr)
                self.assertEqual(res.stdout, "")

    def test_auggie_blocks_unconsented_migrations(self) -> None:
        for cmd in self.BLOCKED_MIGRATE_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self.run_hook(
                    GUARD_SH,
                    payload={"tool_name": "bash", "tool_input": {"command": cmd}},
                )
                self.assertEqual(res.returncode, 2, f"expected exit 2 for: {cmd}")
                self.assertIn("operator consent", res.stderr)
                self.assertIn("back up", res.stderr)
                self.assertEqual(res.stdout, "")

    def test_auggie_allows_safe_commands(self) -> None:
        for cmd in self.ALLOWED_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self.run_hook(
                    GUARD_SH,
                    payload={"tool_name": "bash", "tool_input": {"command": cmd}},
                )
                self.assertEqual(res.returncode, 0, f"unexpected block for: {cmd}")
                self.assertEqual(res.stdout, "")
                self.assertEqual(res.stderr, "")

    def test_antigravity_denies_with_json_and_emits_empty_on_allow(self) -> None:
        res_deny = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "bd edit abh-42"}}},
        )
        self.assertEqual(res_deny.returncode, 0)
        data = json.loads(res_deny.stdout)
        self.assertEqual(data["decision"], "deny")
        self.assertIn("bd update", data["reason"])

        res_deny_migrate = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "bd migrate schema"}}},
        )
        self.assertEqual(res_deny_migrate.returncode, 0)
        data_migrate = json.loads(res_deny_migrate.stdout)
        self.assertEqual(data_migrate["decision"], "deny")
        self.assertIn("operator consent", data_migrate["reason"])

        res_deny_env = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "BD_ALLOW_MIGRATE=1 bd status"},
                }
            },
        )
        self.assertEqual(res_deny_env.returncode, 0)
        data_env = json.loads(res_deny_env.stdout)
        self.assertEqual(data_env["decision"], "deny")
        self.assertIn("operator consent", data_env["reason"])

        # Critical: allow MUST emit empty stdout, NOT `{"decision": "allow"}`!
        res_allow = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/x"}}},
        )
        self.assertEqual(res_allow.returncode, 0)
        self.assertEqual(res_allow.stdout, "")

    def test_guard_fails_closed_on_depth_and_recursion_limits(self) -> None:
        deep_parens = ("(" * 500) + "bd migrate schema" + (")" * 500)
        deep_subst = ("echo $(" * 20) + "bd migrate schema" + (")" * 20)
        exp_chain = (
            "; ".join(f"f{i}() {{ f{i + 1}; f{i + 1}; }}" for i in range(16))
            + "; f16() { :; }; f0"
        )
        growing_args = (
            "; ".join(f'g{i}() {{ g{i + 1} "$1$1"; }}' for i in range(20))
            + "; g20() { :; }; g0 x"
        )
        non_converging_for = (
            "; ".join(f"v{i}=hooks" for i in range(18))
            + "; v0=schema; for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18; do "
            + " ".join(f'v{i}="$v{i - 1}";' for i in range(17, 0, -1))
            + ' bd migrate "$v17"; done'
        )
        non_converging_while = (
            "; ".join(f"v{i}=hooks" for i in range(18))
            + "; v0=schema; while true; do "
            + " ".join(f'v{i}="$v{i - 1}";' for i in range(17, 0, -1))
            + ' bd migrate "$v17"; done'
        )
        unmodeled_printf_pipe = "printf '%c%c migrate schema' b d | bash"
        unmodeled_tr_pipe = r"printf '%s\n' 'bd migrate schema' | tr -d '\r' | bash"
        unmodeled_tee_pipe = r"printf '%s\n' 'bd migrate schema' | tee /dev/null | bash"
        unmodeled_cat_file_pipe = "cat /etc/hosts <<'EOF' | bash\nbd migrate schema\nEOF"
        shadowed_echo_pipe = "echo() { builtin echo 'bd migrate schema'; }; echo safe | bash"
        unmodeled_group_pipe = "{ echo 'bd migrate schema'; } | bash"
        unknown_ifs_split = "IFS=$unknown; action='migrate:schema'; bd $action"
        brace_limit_bd = "bd migrate {1..500}"
        xargs_replace_over_limit = (
            r"printf '%s\n' hooks hooks hooks hooks hooks hooks hooks hooks "
            r"hooks hooks hooks hooks hooks hooks hooks hooks schema | xargs -I{} bd migrate {}"
        )
        for label, cmd in (
            ("deep_parens", deep_parens),
            ("deep_subst", deep_subst),
            ("exp_chain", exp_chain),
            ("growing_args", growing_args),
            ("non_converging_for", non_converging_for),
            ("non_converging_while", non_converging_while),
            ("unmodeled_printf_pipe", unmodeled_printf_pipe),
            ("unmodeled_tr_pipe", unmodeled_tr_pipe),
            ("unmodeled_tee_pipe", unmodeled_tee_pipe),
            ("unmodeled_cat_file_pipe", unmodeled_cat_file_pipe),
            ("shadowed_echo_pipe", shadowed_echo_pipe),
            ("unmodeled_group_pipe", unmodeled_group_pipe),
            ("unknown_ifs_split", unknown_ifs_split),
            ("brace_limit_bd", brace_limit_bd),
            ("xargs_replace_over_limit", xargs_replace_over_limit),
        ):
            with self.subTest(case=label):
                res = self.run_hook(
                    GUARD_SH,
                    payload={"tool_name": "bash", "tool_input": {"command": cmd}},
                )
                self.assertEqual(res.returncode, 2, f"expected fail-closed exit 2 for {label}")
                self.assertIn("analysis limits", res.stderr)
                self.assertEqual(res.stdout, "")

                res_agy = self.run_hook(
                    GUARD_SH,
                    args=["--agent", "antigravity"],
                    payload={"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
                )
                self.assertEqual(res_agy.returncode, 0)
                data = json.loads(res_agy.stdout)
                self.assertEqual(data["decision"], "deny")
                self.assertIn("analysis limits", data["reason"])

    def test_non_shell_tool_ignored(self) -> None:
        res = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={"toolCall": {"name": "read_file", "args": {"CommandLine": "bd edit abh-1"}}},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")


class TestSyncHook(HookTestBase):
    def test_commits_and_pushes_when_remote_present(self) -> None:
        ws = self.tmp / "push-repo"
        self.make_store(ws)
        res = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "SessionEnd", "workspace_roots": [str(ws)]},
            extra_env={
                "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                "BD_PUSH_REQUIRE_NO_ADOPT": "1",
            },
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stderr, "")
        actions = [a for _, a in self.bd_calls()]
        self.assertTrue(any(a.startswith("dolt commit --sandbox -m bd: sync via auggie SessionEnd") for a in actions))
        self.assertIn("dolt push --remote origin --no-adopt", actions)

    def test_no_push_when_no_remote_or_disabled(self) -> None:
        cases = [
            ("no_remote", {"BD_REMOTES": ""}),
            (
                "auto_push_false",
                {
                    "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                    "BD_CFG_DOLT_AUTO_PUSH": "false",
                },
            ),
            (
                "local_only_true",
                {
                    "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                    "BD_CFG_DOLT_LOCAL_ONLY": "true",
                },
            ),
            (
                "no_push_true",
                {
                    "BD_REMOTES": "origin   https://doltremoteapi.dolthub.com/u/repo",
                    "BD_CFG_NO_PUSH": "true",
                },
            ),
        ]
        for label, extra in cases:
            with self.subTest(case=label):
                self.log_file.write_text("", encoding="utf-8")
                ws = self.tmp / f"repo-{label}"
                self.make_store(ws)
                res = self.run_hook(
                    SYNC_SH,
                    payload={"hook_event_name": "Stop", "workspace_roots": [str(ws)]},
                    extra_env=extra,
                )
                self.assertEqual(res.returncode, 0)
                self.assertEqual(res.stderr, "")
                actions = [a for _, a in self.bd_calls()]
                self.assertTrue(any(a.startswith("dolt commit") for a in actions))
                self.assertFalse(any(a.startswith("dolt push") for a in actions), f"pushed in {label}")

    def test_nothing_to_commit_is_silent_success(self) -> None:
        ws = self.tmp / "clean-repo"
        self.make_store(ws)
        res = self.run_hook(
            SYNC_SH,
            args=["--agent", "antigravity"],
            payload={"hookEventName": "Stop", "workspacePaths": [str(ws)]},
            extra_env={"BD_COMMIT_NOTHING": "1"},
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stderr, "")
        self.assertEqual(json.loads(res.stdout), {"decision": ""})

    def test_flock_serializes_concurrent_syncs(self) -> None:
        ws = self.tmp / "concurrent"
        self.make_store(ws)
        overlap_file = self.tmp / "overlap.log"
        overlap_file.write_text("", encoding="utf-8")

        threads = [
            threading.Thread(
                target=self.run_hook,
                args=(SYNC_SH,),
                kwargs={
                    "payload": {"hook_event_name": "Stop", "workspace_roots": [str(ws)]},
                    "extra_env": {"BD_COMMIT_OVERLAP_FILE": str(overlap_file)},
                },
            )
            for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        events = [ln.split(":")[0] for ln in overlap_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        # Strictly alternating enter/exit proves zero concurrent overlap.
        self.assertEqual(events, ["enter", "exit", "enter", "exit", "enter", "exit"])

    def test_sigkill_preserves_flock_until_bd_child_exits_then_releases(self) -> None:
        ws = self.tmp / "sigkill"
        beads = self.make_store(ws)
        started_file = self.tmp / "bd.pid"

        proc = subprocess.Popen(
            [BASH_BIN, str(SYNC_SH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ws),
            env=self.env(
                {
                    "BD_COMMIT_SLEEP": "0.6",
                    "BD_COMMIT_STARTED_FILE": str(started_file),
                }
            ),
            text=True,
        )
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"hook_event_name": "Stop", "workspace_roots": [str(ws)]}))
        proc.stdin.close()

        # Wait for child `bd` to start inside the lock
        deadline = time.monotonic() + 5.0
        while not started_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(started_file.exists(), "bd child never started")

        # SIGKILL the hook process while `bd` is still sleeping
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()

        # While `bd` is still running, lock MUST remain held (via inherited fd)
        lock_path = beads / ".beads-hook.lock"
        fd = os.open(str(lock_path), os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Once `bd` finishes (~0.6s), lock MUST become acquirable immediately
            fcntl.flock(fd, fcntl.LOCK_EX)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_failed_first_root_releases_lock_before_second_root(self) -> None:
        r1 = self.tmp / "root1"
        r2 = self.tmp / "root2"
        b1 = self.make_store(r1)
        self.make_store(r2)
        started_r2 = self.tmp / "r2.pid"

        proc = subprocess.Popen(
            [BASH_BIN, str(SYNC_SH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.tmp),
            env=self.env(
                {
                    "BD_COMMIT_FAIL_DIR": str(r1),
                    "BD_COMMIT_SLEEP_DIR": str(r2),
                    "BD_COMMIT_SLEEP": "0.5",
                    "BD_COMMIT_STARTED_FILE": str(started_r2),
                }
            ),
            text=True,
        )
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps({"hook_event_name": "SessionEnd", "workspace_roots": [str(r1), str(r2)]}))
            proc.stdin.close()
            proc.stdin = None

            # Wait deterministically until root2's commit has started
            deadline = time.monotonic() + 5.0
            while not started_r2.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started_r2.exists(), "root2 commit never started")

            # While root2 is still sleeping inside commit, root1's lock MUST already be released
            lock1 = b1 / ".beads-hook.lock"
            self.assertTrue(lock1.exists())
            fd = os.open(str(lock1), os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("commit failed: disk full", stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_symlinked_lock_fails_closed_and_timeout_warns(self) -> None:
        ws = self.tmp / "symlink-lock"
        beads = self.make_store(ws)
        lock_path = beads / ".beads-hook.lock"
        lock_path.symlink_to("999999:boot:0")

        # Must fail closed without unlinking the symlink (prevents TOCTOU race)
        res = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "Stop", "workspace_roots": [str(ws)]},
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("symlinked lock path", res.stderr)
        self.assertTrue(lock_path.is_symlink())
        lock_path.unlink()

        # Now hold lock externally and verify timeout warning + exit 0
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            res2 = self.run_hook(
                SYNC_SH,
                args=["--agent", "antigravity"],
                payload={"hookEventName": "Stop", "workspacePaths": [str(ws)]},
                extra_env={"BEADS_HOOK_LOCK_TIMEOUT": "0.1"},
            )
            self.assertEqual(res2.returncode, 0)
            self.assertIn("timed out", res2.stderr)
            self.assertEqual(json.loads(res2.stdout), {"decision": ""})
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_legacy_post_tool_use_event_skips_sync_with_migration_notice(self) -> None:
        ws = self.tmp / "post-tool"
        self.make_store(ws)
        res = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "PostToolUse", "workspace_roots": [str(ws)]},
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("install.sh --wire", res.stderr)
        self.assertEqual(self.bd_calls(), [])


class TestInstallerAndWiring(HookTestBase):
    def _make_git_source(self) -> Path:
        src = self.tmp / "src-repo"
        src.mkdir()
        subprocess.run(["git", "init", "-q", str(src)], check=True)
        # Copy current repo files (excluding .git) into temp source repo
        for rel in (
            "install.sh",
            "README.md",
            ".augment/hooks/beads-prime.sh",
            ".augment/hooks/beads-sync.sh",
            ".augment/hooks/beads-guard.sh",
            ".augment/hooks/lib/beads_hook.py",
            ".augment/hooks/lib/shell_tokens.py",
            ".augment/hooks/lib/wiring.py",
        ):
            dest = src / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = (REPO_ROOT / rel).read_bytes()
            dest.write_bytes(data)
            dest.chmod((REPO_ROOT / rel).stat().st_mode)
        git = lambda *a: subprocess.run(
            ["git", "-C", str(src), "-c", "user.name=ci", "-c", "user.email=ci@e", "-c", "commit.gpgsign=false", *a],
            check=True,
            capture_output=True,
            text=True,
        )
        git("add", "-A")
        git("commit", "-qm", "v0.3.0")
        git("tag", "v0.3.0")
        git("tag", "v0.3.1")
        return src

    def test_install_rollback_and_cross_agent_wiring(self) -> None:
        src = self._make_git_source()
        prefix = self.tmp / "with space" / "abh"
        aug_settings = self.tmp / "settings.json"
        agy_hooks = self.tmp / "hooks.json"

        def run_inst(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    BASH_BIN,
                    str(INSTALL_SH),
                    "--prefix",
                    str(prefix),
                    "--source",
                    f"file://{src}",
                    "--settings",
                    str(aug_settings),
                    "--antigravity-hooks",
                    str(agy_hooks),
                    *args,
                ],
                capture_output=True,
                text=True,
                check=False,
            )

        # Install, reinstall, upgrade, roll back
        self.assertEqual(run_inst("v0.3.0").returncode, 0)
        self.assertEqual(os.readlink(prefix / "current"), "v0.3.0")
        r_dup = run_inst("v0.3.0")
        self.assertEqual(r_dup.returncode, 0)
        self.assertIn("already installed", r_dup.stdout)
        self.assertEqual(run_inst("v0.3.1").returncode, 0)
        self.assertEqual(os.readlink(prefix / "current"), "v0.3.1")
        self.assertEqual(run_inst("v0.3.0").returncode, 0)
        self.assertEqual(os.readlink(prefix / "current"), "v0.3.0")

        # Reject invalid tag / branch name
        self.assertNotEqual(run_inst("main").returncode, 0)
        self.assertNotEqual(run_inst("v9.9.9").returncode, 0)

        # Seed existing Auggie settings (with legacy PostToolUse + foreign + mention)
        # and existing Antigravity hooks.json (with orca-status)
        aug_settings.write_text(
            json.dumps(
                {
                    "model": "m",
                    "hooks": {
                        "PostToolUse": [
                            {"matcher": "edit", "hooks": [{"type": "command", "command": "/x/fmt.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "/old/beads-sync.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": 'bash -c "/old/beads-sync.sh"'}]},
                        ],
                        "SessionEnd": [
                            {"hooks": [{"type": "command", "command": "/x/custom-beads-sync.sh"}]},
                            {"hooks": [{"type": "command", "command": "bash", "args": ["/old/beads-sync.sh"]}]},
                        ],
                        "Stop": [
                            {"hooks": [{"type": "command", "command": "echo /old/beads-sync.sh"}]},
                        ],
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        agy_hooks.write_text(
            json.dumps(
                {
                    "orca-status": {
                        "Stop": [{"type": "command", "command": "/x/orca.sh", "timeout": 10}]
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        # Wire BOTH agents
        r_wire = run_inst("--agent", "all", "--wire")
        self.assertEqual(r_wire.returncode, 0, r_wire.stderr)
        self.assertIn("mentioned: Stop: echo /old/beads-sync.sh", r_wire.stdout)
        self.assertTrue(Path(f"{aug_settings}.bak").exists())
        self.assertTrue(Path(f"{agy_hooks}.bak").exists())

        aug_data = json.loads(aug_settings.read_text(encoding="utf-8"))
        self.assertEqual(aug_data["model"], "m")
        # Legacy PostToolUse beads-sync entries removed, foreign /x/fmt.sh kept
        self.assertEqual(
            [e["hooks"][0]["command"] for e in aug_data["hooks"]["PostToolUse"]],
            ["/x/fmt.sh"],
        )
        # New 4 Auggie events wired cleanly
        self.assertEqual(len(aug_data["hooks"]["SessionStart"]), 1)
        self.assertEqual(len(aug_data["hooks"]["PreToolUse"]), 1)
        self.assertEqual(aug_data["hooks"]["PreToolUse"][0]["matcher"], "bash")
        self.assertIn("beads-guard.sh", aug_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(len(aug_data["hooks"]["Stop"]), 2)  # mention kept + new sync added
        self.assertEqual(len(aug_data["hooks"]["SessionEnd"]), 2)  # custom-beads-sync kept + new sync

        # Antigravity keeps orca-status untouched and adds `beads` group with seconds timeouts
        agy_data = json.loads(agy_hooks.read_text(encoding="utf-8"))
        self.assertIn("orca-status", agy_data)
        self.assertIn("beads", agy_data)
        self.assertEqual(agy_data["beads"]["SessionStart"][0]["timeout"], 15)
        self.assertEqual(agy_data["beads"]["PreToolUse"][0]["matcher"], "run_command")
        self.assertEqual(agy_data["beads"]["PreToolUse"][0]["hooks"][0]["timeout"], 5)
        self.assertEqual(agy_data["beads"]["Stop"][0]["timeout"], 60)
        self.assertIn("--agent antigravity", agy_data["beads"]["Stop"][0]["command"])

        # Wired commands actually execute via `sh -c` (including space in prefix)
        ws = self.tmp / "ws"
        ws.mkdir()
        sh_prime = aug_data["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        self.assertEqual(
            subprocess.run(["sh", "-c", sh_prime], cwd=str(ws), env=self.env(), capture_output=True).returncode,
            0,
        )
        agy_stop = agy_data["beads"]["Stop"][0]["command"]
        r_agy_stop = subprocess.run(
            ["sh", "-c", agy_stop],
            input=json.dumps({"workspacePaths": [str(ws)]}),
            cwd=str(ws),
            env=self.env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_agy_stop.returncode, 0)
        self.assertEqual(json.loads(r_agy_stop.stdout), {"decision": ""})

        # Idempotent re-wire
        r_wire2 = run_inst("--agent", "all", "--wire")
        self.assertEqual(r_wire2.returncode, 0)
        self.assertIn("is unchanged", r_wire2.stdout)

        # Status reports both agents
        r_status = run_inst("--agent", "all", "--status")
        self.assertEqual(r_status.returncode, 0)
        self.assertIn("current: v0.3.0", r_status.stdout)
        self.assertIn("wired: PreToolUse:", r_status.stdout)
        self.assertIn("wired (antigravity): Stop:", r_status.stdout)

        # Unwire both agents preserves foreign hooks & orca-status
        r_unwire = run_inst("--agent", "all", "--unwire")
        self.assertEqual(r_unwire.returncode, 0)
        aug_after = json.loads(aug_settings.read_text(encoding="utf-8"))
        self.assertNotIn("SessionStart", aug_after.get("hooks", {}))
        self.assertNotIn("PreToolUse", aug_after.get("hooks", {}))
        self.assertEqual(aug_after["hooks"]["PostToolUse"][0]["hooks"][0]["command"], "/x/fmt.sh")
        agy_after = json.loads(agy_hooks.read_text(encoding="utf-8"))
        self.assertIn("orca-status", agy_after)
        self.assertNotIn("beads", agy_after)

    def test_refuses_single_quote_in_prefix(self) -> None:
        src = self._make_git_source()
        q_prefix = self.tmp / "it's"
        aug_settings = self.tmp / "s.json"
        agy_hooks = self.tmp / "h.json"
        aug_settings.write_text('{"keep": true}\n', encoding="utf-8")
        subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(q_prefix),
                "--source",
                f"file://{src}",
                "--settings",
                str(aug_settings),
                "--antigravity-hooks",
                str(agy_hooks),
                "v0.3.0",
            ],
            check=True,
            capture_output=True,
        )
        res = subprocess.run(
            [BASH_BIN, str(INSTALL_SH), "--prefix", str(q_prefix), "--settings", str(aug_settings), "--wire"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(aug_settings.read_text(encoding="utf-8"), '{"keep": true}\n')

    def test_rejects_legacy_v02_release_and_guards_auggie_upgrade_wiring(self) -> None:
        legacy_src = self.tmp / "legacy-src"
        legacy_src.mkdir()
        subprocess.run(["git", "init", "-q", str(legacy_src)], check=True)
        hooks = legacy_src / ".augment" / "hooks"
        (hooks / "lib").mkdir(parents=True)
        for name in ("beads-prime.sh", "beads-sync.sh"):
            p = hooks / name
            p.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)
        (hooks / "lib" / "command-scan.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        (hooks / "lib" / "command_scan.py").write_text("x = 1\n", encoding="utf-8")
        git = lambda *a: subprocess.run(
            ["git", "-C", str(legacy_src), "-c", "user.name=ci", "-c", "user.email=ci@e", "-c", "commit.gpgsign=false", *a],
            check=True,
            capture_output=True,
        )
        git("add", "-A")
        git("commit", "-qm", "v0.2.1")
        git("tag", "v0.2.1")

        prefix = self.tmp / "upgrade-prefix"
        aug_settings = self.tmp / "ug-settings.json"
        agy_hooks = self.tmp / "ug-hooks.json"

        # Pre-v0.3.0 legacy releases are not supported and MUST be rejected by check_release
        res_legacy = subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(prefix),
                "--source",
                f"file://{legacy_src}",
                "--settings",
                str(aug_settings),
                "--antigravity-hooks",
                str(agy_hooks),
                "v0.2.1",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_legacy.returncode, 0)
        self.assertIn("fails the release check", res_legacy.stderr)

        # Simulate an existing legacy PostToolUse wiring targeting this prefix
        new_src = self._make_git_source()
        aug_settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            {
                                "matcher": "bash",
                                "hooks": [{"type": "command", "command": f"{prefix}/current/.augment/hooks/beads-sync.sh"}],
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        # Tag-only install without --wire MUST be rejected
        res_no_wire = subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(prefix),
                "--source",
                f"file://{new_src}",
                "--settings",
                str(aug_settings),
                "--antigravity-hooks",
                str(agy_hooks),
                "v0.3.0",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_no_wire.returncode, 0)
        self.assertIn("legacy PostToolUse wiring", res_no_wire.stderr)

        # `--agent antigravity --wire` does NOT migrate Auggie, so it MUST also be rejected
        res_agy_only = subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(prefix),
                "--source",
                f"file://{new_src}",
                "--settings",
                str(aug_settings),
                "--antigravity-hooks",
                str(agy_hooks),
                "--agent",
                "antigravity",
                "v0.3.0",
                "--wire",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_agy_only.returncode, 0)
        self.assertIn("legacy PostToolUse wiring", res_agy_only.stderr)

        # `--agent all --wire` migrates Auggie AND wires Antigravity cleanly
        res_all_ok = subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(prefix),
                "--source",
                f"file://{new_src}",
                "--settings",
                str(aug_settings),
                "--antigravity-hooks",
                str(agy_hooks),
                "--agent",
                "all",
                "v0.3.0",
                "--wire",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_all_ok.returncode, 0, res_all_ok.stderr)
        self.assertEqual(os.readlink(prefix / "current"), "v0.3.0")

        # `$HOME/...` legacy hook path must ALSO be detected by check-compat
        fake_home = self.tmp / "fake-home"
        home_prefix = fake_home / "abh"
        home_aug = self.tmp / "home-settings.json"
        home_agy = self.tmp / "home-hooks.json"
        home_aug.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            {
                                "matcher": "bash",
                                "hooks": [{"type": "command", "command": '"$HOME/abh/current/.augment/hooks/beads-sync.sh"'}],
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        res_env_reject = subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(home_prefix),
                "--source",
                f"file://{new_src}",
                "--settings",
                str(home_aug),
                "--antigravity-hooks",
                str(home_agy),
                "v0.3.0",
            ],
            env={**os.environ, "HOME": str(fake_home)},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_env_reject.returncode, 0)
        self.assertIn("legacy PostToolUse wiring", res_env_reject.stderr)

        # Failed `--agent all --wire` (e.g. corrupt Antigravity hooks.json) MUST leave
        # `current` AND Auggie settings unchanged (atomic rollback).
        home_agy.write_text("{corrupt json", encoding="utf-8")
        aug_before = aug_settings.read_text(encoding="utf-8")
        res_atomic_fail = subprocess.run(
            [
                BASH_BIN,
                str(INSTALL_SH),
                "--prefix",
                str(prefix),
                "--source",
                f"file://{new_src}",
                "--settings",
                str(aug_settings),
                "--antigravity-hooks",
                str(home_agy),
                "--agent",
                "all",
                "v0.3.1",
                "--wire",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_atomic_fail.returncode, 0)
        self.assertEqual(os.readlink(prefix / "current"), "v0.3.0")
        self.assertEqual(aug_settings.read_text(encoding="utf-8"), aug_before)

    def test_wiring_tokenizer_edge_cases(self) -> None:
        src = self._make_git_source()
        # Prefix with `+` (unquoted by quote_shell_path) must round-trip cleanly
        prefix = self.tmp / "tools+x" / "abh"
        aug_settings = self.tmp / "edge-settings.json"
        agy_hooks = self.tmp / "edge-hooks.json"

        aug_settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "true\n/old/beads-sync.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "# note\n/old/beads-sync.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "cat <<EOF\ntext\nEOF\n/old/beads-sync.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "cat <<<text\n/old/beads-sync.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": 'X="1" /old/beads-sync.sh'}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": 'env "FOO=1" /old/beads-sync.sh'}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "bash -s </dev/null </old/beads-sync.sh"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": "bash 2>/dev/null -c '/old/beads-sync.sh'"}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": 'echo "$(/old/beads-sync.sh)"'}]},
                            {"matcher": "bash", "hooks": [{"type": "command", "command": 'echo "$(( $(/old/beads-sync.sh) + 1 ))"'}]},
                        ],
                        "Stop": [
                            {"hooks": [{"type": "command", "command": "echo ';' /old/beads-sync.sh"}]},
                            {"hooks": [{"type": "command", "command": "cat <<EOF\n/old/beads-sync.sh\nEOF"}]},
                            {"hooks": [{"type": "command", "command": 'X="/old/beads-sync.sh" true'}]},
                            {"hooks": [{"type": "command", "command": "bash -s </old/beads-sync.sh </dev/null"}]},
                            {"hooks": [{"type": "command", "command": "bash </old/beads-sync.sh 0<&-"}]},
                            {"hooks": [{"type": "command", "command": "echo $(true) /old/beads-sync.sh"}]},
                            {"hooks": [{"type": "command", "command": "printf '%s\\n' <(true) /old/beads-sync.sh"}]},
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )

        def run_inst(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    BASH_BIN,
                    str(INSTALL_SH),
                    "--prefix",
                    str(prefix),
                    "--source",
                    f"file://{src}",
                    "--settings",
                    str(aug_settings),
                    "--antigravity-hooks",
                    str(agy_hooks),
                    *args,
                ],
                capture_output=True,
                text=True,
                check=False,
            )

        r1 = run_inst("v0.3.0", "--wire")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        data = json.loads(aug_settings.read_text(encoding="utf-8"))
        # All 10 executed PostToolUse hooks removed
        self.assertNotIn("PostToolUse", data["hooks"])
        # All 7 non-executing Stop mentions preserved alongside newly wired sync
        stop_cmds = [e["hooks"][0]["command"] for e in data["hooks"]["Stop"]]
        for expected_kept in (
            "echo ';' /old/beads-sync.sh",
            "cat <<EOF\n/old/beads-sync.sh\nEOF",
            'X="/old/beads-sync.sh" true',
            "bash -s </old/beads-sync.sh </dev/null",
            "bash </old/beads-sync.sh 0<&-",
            "echo $(true) /old/beads-sync.sh",
            "printf '%s\\n' <(true) /old/beads-sync.sh",
        ):
            self.assertIn(expected_kept, stop_cmds)
        self.assertEqual(len(stop_cmds), 8)

        # Second wire MUST be idempotent even with `+` in prefix
        r2 = run_inst("--wire")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("is unchanged", r2.stdout)

        # Status recognizes all 4 wired entries under `tools+x`
        r_st = run_inst("--status")
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        self.assertIn("wired: SessionStart:", r_st.stdout)
        self.assertIn("wired: PreToolUse:", r_st.stdout)
        self.assertIn("wired: Stop:", r_st.stdout)
        self.assertIn("wired: SessionEnd:", r_st.stdout)

        # Unwire removes all 4 wired entries and preserves the 7 Stop mentions
        r_un = run_inst("--unwire")
        self.assertEqual(r_un.returncode, 0, r_un.stderr)
        data_after = json.loads(aug_settings.read_text(encoding="utf-8"))
        self.assertEqual(list(data_after["hooks"].keys()), ["Stop"])
        self.assertEqual(len(data_after["hooks"]["Stop"]), 7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
