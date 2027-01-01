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

if os.environ.get("BD_REQUIRE_NO_PERSONAL_REMOTES") == "1":
    if os.environ.get("BD_NO_PERSONAL_REMOTES") != "1":
        sys.stderr.write("missing BD_NO_PERSONAL_REMOTES=1\\n")
        sys.exit(2)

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

    def test_sets_bd_no_personal_remotes_for_prime_and_sync(self) -> None:
        ws = self.tmp / "local-repo"
        self.make_store(ws)
        res_prime = self.run_hook(
            PRIME_SH,
            payload={"workspace_roots": [str(ws)]},
            extra_env={
                "BD_REMOTE": "personal",
                "BD_NO_PERSONAL_REMOTES": "0",
                "BD_REQUIRE_NO_PERSONAL_REMOTES": "1",
            },
        )
        self.assertEqual(res_prime.returncode, 0)
        self.assertIn("PRIMED-CONTEXT", res_prime.stdout)
        self.assertNotIn("missing BD_NO_PERSONAL_REMOTES=1", res_prime.stdout)

        res_sync = self.run_hook(
            SYNC_SH,
            payload={"hook_event_name": "Stop", "workspace_roots": [str(ws)]},
            extra_env={
                "BD_REMOTE": "personal",
                "BD_NO_PERSONAL_REMOTES": "0",
                "BD_REQUIRE_NO_PERSONAL_REMOTES": "1",
            },
        )
        self.assertEqual(res_sync.returncode, 0)
        self.assertEqual(res_sync.stderr, "")


class TestGuardHook(HookTestBase):
    BLOCKED_COMMANDS = [
        "bd edit abh-1",
        "bd edit",
        "bd -C /tmp/repo edit abh-1 --title",
        "bd -qC /tmp/repo edit abh-1",
        "bd -qC/tmp/repo edit abh-1",
        "bd --db=/tmp/x edit abh-1",
        "bd --directory /tmp/x --quiet edit abh-1",
        "bd edit -- --help",
        "/opt/homebrew/bin/bd edit abh-1",
        "BEADS_DIR=/tmp/.beads bd edit abh-1",
        'EDITOR="vim" bd edit abh-1',
        'env "EDITOR=vim" bd edit abh-1',
        "env FOO=1 -u BAR bd edit abh-1",
        "env -- FOO=1 bd edit abh-1",
        'env -- "EDITOR=vim" bd edit abh-1',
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
        # Globbed executable & find -exec
        "b? edit abh-1",
        r"find . -exec bd edit abh-1 \;",
        # Round-9 edit regressions: time -p, -h=false, redir between flag and value
        "time -p bd edit abh-1",
        "bd edit -h=false",
        "bd -qC >/dev/null . edit abh-1",
        # Round-10 edit regressions: function keyword, env -, exec -la, GNU time -f
        "function f { bd edit abh-1; }; f",
        "env - /path/to/bd edit abh-1",
        "exec -la probe bd edit abh-1",
        "/usr/bin/time -f %e bd edit abh-1",
        # bd 1.5+ global -R / --remote value flag
        "bd -R personal edit abh-1",
        "bd -Rpersonal edit abh-1",
        "bd -qR personal edit abh-1",
        "bd -qRpersonal edit abh-1",
        "bd -qRh edit abh-1",
        "bd --remote personal edit abh-1",
        "bd --remote=personal edit abh-1",
        "bd -qR >/dev/null personal edit abh-1",
        'bd -R "$rem" edit abh-1',
        'bd --remote "$rem" edit abh-1',
        'bd --remote="$rem" edit abh-1',
        "bd edit -R $rem --help",
        'bd edit -R"$rem" --help',
        "bd edit -R {p,--} --help",
        "bd edit $x --help",
        'bd edit "$opt" --help abh-1',
        'bd edit --"$flag" --help abh-1',
        'bd edit -"$f" --help abh-1',
        "bd edit -R $- --help",
        'bd edit -R"$-" --help',
        "bd -qR edit personal abh-1",
        "bd -qC edit /tmp abh-1",
        "bd -qR edit --help",
        "bd -qC edit --help abh-1",
        "bd -qC --help edit abh-1",
        "bd -qC -h edit abh-1",
        "bd -qC --actor abh-1 edit --actor --help -C .",
        'bd -qC "$dir" edit abh-1',
        "bd edit -h -h=false abh-1",
        "bd edit --help --help=false abh-1",
        "bd --help --help=false edit abh-1",
        "bd -hh=false edit abh-1",
        'bd edit --help "$flag" abh-1',
        "bd edit --help=$opt --help abh-1",
    ]

    BLOCKED_AMBIGUOUS_FLAG_COMMANDS = [
        # Pre-subcommand dynamic/argc-changing global flags emit a dedicated quoting/simplification warning
        "bd -R {personal,edit} abh-1",
        "bd --remote {personal,edit} abh-1",
        "bd -qR {personal,edit} abh-1",
        "bd -R $rem abh-1",
        "bd --remote $rem abh-1",
        "bd -qR $rem abh-1",
        "bd -R $- personal edit abh-1",
        'bd -R"$-" personal edit abh-1',
        "bd -R$rem abh-1",
        "bd -R{personal,edit} abh-1",
        "bd --remote=$rem abh-1",
        "bd --remote={personal,edit} abh-1",
        "bd --force=$x",
        "bd --force={1,migrate}",
        "bd --help=$opt",
        "bd --help={false,migrate,schema}",
        'bd -R "$@" abh-1',
        'bd -R "${remotes[@]}" abh-1',
        'bd -R "${!ref}" abh-1',
        'bd -R"$rem" personal edit abh-1',
        'bd -qR"$rem" personal edit abh-1',
        'bd -R"$rem" edit abh-1',
        "bd -C $dir status",
        "bd --actor $USER list",
        "bd -${h:-q} migrate schema",
        'bd -q"${h:-h}" migrate schema',
        'bd -"$f" personal edit abh-1',
        'bd --"$flag" personal edit abh-1',
        "find . -exec bd -C {} status +",
        "xargs -J{} bd -C {} status",
        "xargs bd -C",
    ]

    BLOCKED_GROUPED_VALUE_FLAG_COMMANDS = [
        # Grouped short flags with separate dynamic values emit a split-cluster message
        'bd -qC "$dir" list',
        'bd -qR "$rem" status',
        'bd -qR "$rem" --help',
        'bd migrate -qR "$rem" --inspect',
        'bd migrate -qC "$dir" --inspect',
        'bd migrate -qR "$rem" --help',
    ]

    BLOCKED_MIGRATE_COMMANDS = [
        # Direct `bd migrate schema` and `bd migrate ... --force`
        "bd migrate schema",
        "bd migrate --force",
        "bd migrate --force=true",
        "bd migrate --force=1",
        "bd migrate -- schema",
        "bd migrate --force -- --help",
        "bd migrate schema -- --help",
        "bd -C /tmp/repo migrate schema",
        "bd -qC /tmp/repo migrate schema",
        "bd -qC/tmp/repo migrate schema",
        "bd migrate -qC /tmp/repo schema",
        "bd migrate -qCh schema",
        "bd --db=/tmp/x migrate schema",
        "bd --directory /tmp/x --quiet migrate --force",
        "/opt/homebrew/bin/bd migrate schema",
        "b''d migrate schema",
        '"bd" "migrate" "schema"',
        # Unresolved/dynamic/glob/brace `bd` subcommand or `bd migrate` arguments (fail-closed)
        'bd migrate "$action"',
        "bd migrate sch?ma",
        "bd migrate [s]chema",
        "bd migrate {schema,hooks}",
        'bd "$sub"',
        "bd {migrate,schema}",
        "bd mig* schema",
        "b? migrate schema",
        "b? mig* schema",
        '"$cmd" migrate schema',
        # Wrappers and launchers
        "env bd migrate schema",
        "env -S 'bd migrate schema'",
        "env -S 'bd migrate' schema",
        "command bd migrate schema",
        "exec bd migrate schema",
        "sudo -u root bd migrate schema",
        "doas -u root bd migrate schema",
        "stdbuf -oL bd migrate schema",
        "timeout --signal=TERM 10s bd migrate schema",
        "nohup bd migrate schema",
        "nice -n 5 bd migrate schema",
        "xargs bd migrate",
        "echo schema | xargs bd migrate",
        "xargs -I{} bd migrate {} <<< schema",
        r"printf '%s\n' hooks schema | xargs -n 1 bd migrate",
        r"printf '%s\n' migrate schema | xargs bd",
        r"find . -maxdepth 0 -exec bd migrate schema \;",
        "find . -execdir bd migrate {} +",
        r"""find . -exec bash -c 'bd migrate "$1"' _ {} \;""",
        # Nested shells, eval, here-strings, heredocs, command substitutions
        'bash -c "bd migrate schema"',
        'bash -euo pipefail -c "bd migrate schema"',
        'sh -lc "bd migrate schema"',
        'eval "bd migrate schema"',
        'eval "BD_ALLOW_MIGRATE=1" "bd status"',
        "bash <<< 'bd migrate schema'",
        "bash <<'EOF'\nbd migrate schema\nEOF",
        'echo "$(bd migrate schema)"',
        "cat <<EOF\n$(bd migrate schema)\nEOF",
        "(((bd migrate schema)))",
        # Consent env overrides (inline, builtins, wrappers, arithmetic, parameter assignment)
        "BD_ALLOW_MIGRATE=1 bd status",
        "BD_ALLOW_REMOTE_MIGRATE=1 bd prime",
        "BD_ALLOW_MIGRATE=1",
        "BD_ALLOW_MIGRATE=true bd status",
        "BD_ALLOW_MIGRATE=0 bd status",
        "export BD_ALLOW_MIGRATE=1 && bd status",
        "export BD_ALLOW_MIGRATE=1",
        "export BD_ALLOW_MIGRATE",
        "export BD_ALLOW_{MIGRATE,X}=1; bd status",
        "builtin export BD_ALLOW_MIGRATE=1",
        "declare -x BD_ALLOW_MIGRATE=1; bd status",
        "typeset -x BD_ALLOW_MIGRATE=1; bd status",
        "local -x BD_ALLOW_MIGRATE=1",
        "env BD_ALLOW_MIGRATE=1 bd status",
        'env -- "BD_ALLOW_MIGRATE=1" bd status',
        "env -S 'BD_ALLOW_MIGRATE=1 bd status'",
        "env BD_ALLOW_{MIGRATE,X}=1 bd status",
        "sudo BD_ALLOW_MIGRATE=1 bd status",
        'sudo -- "BD_ALLOW_MIGRATE=1" bd status',
        # Fail-closed: never trusts a later `unset` to cancel an earlier consent assignment
        "export BD_ALLOW_MIGRATE=1; unset BD_ALLOW_MIGRATE; bd status",
        "export BD_ALLOW_MIGRATE=1; { unset BD_ALLOW_MIGRATE; } </dev/null/not-a-file; bd status",
        "set +e; readonly -Z BD_ALLOW_MIGRATE; export BD_ALLOW_MIGRATE=1; bd status",
        # Parameter-expansion assignments, arithmetic assignments, read, printf -v, let
        ": ${BD_ALLOW_MIGRATE:=1}",
        'echo "${BD_ALLOW_MIGRATE=1}"',
        r'echo "\\${BD_ALLOW_MIGRATE:=1}"',
        "((BD_ALLOW_MIGRATE=1))",
        "((BD_ALLOW_MIGRATE++))",
        "(((BD_ALLOW_MIGRATE=1)))",
        "if ((BD_ALLOW_MIGRATE=1)); then bd status; fi",
        "for ((BD_ALLOW_MIGRATE=1; BD_ALLOW_MIGRATE; BD_ALLOW_MIGRATE=0)); do bd status; done",
        "let 'BD_ALLOW_MIGRATE=1'",
        "read -r BD_ALLOW_MIGRATE <<< 1",
        "printf -v BD_ALLOW_MIGRATE %s 1",
        # Round-9 migration regressions: time -p, quoted param-default assign, -h=false / --help=false,
        # readonly assign, xargs/find placeholder preserving script, bash -c -- / -oc pipefail,
        # redir between flag and value, dynamic exe + unresolved migrate arg, unquoted heredoc assign,
        # bash -s stdin, env -S with substitution
        "time -p bd migrate schema",
        "set -a; : ${BD_ALLOW_MIGRATE:='1'}; bd status",
        'set -a; : ${BD_ALLOW_MIGRATE:="1"}; bd status',
        "bd -h=false migrate schema",
        "bd migrate schema -h=false",
        "bd -qh=false migrate schema",
        "bd migrate schema --help=false",
        "set -a; readonly BD_ALLOW_MIGRATE=1; bd status",
        "set -a; readonly BD_ALLOW_REMOTE_MIGRATE=1; bd status",
        "xargs -I{} bash -c 'bd migrate schema; echo {}' <<< marker",
        r"find . -exec bash -c 'bd migrate schema; echo {}' \;",
        "xargs -I{} bd migrate 'sch{}' <<< ema",
        "bash -c -- 'bd migrate schema'",
        "bash -oc pipefail 'bd migrate schema'",
        "bash -euo pipefail -c -- 'bd migrate schema'",
        "bd -qC >/dev/null . migrate schema",
        "bd migrate -qC >/dev/null . schema",
        'cmd=bd; action=schema; "$cmd" migrate "$action"',
        "cat <<EOF\n${BD_ALLOW_MIGRATE:=1}\nEOF",
        "cat <<EOF\n$((BD_ALLOW_MIGRATE=1))\nEOF",
        "bash -s <<< 'bd migrate schema'",
        "env -S '$(bd migrate schema)'",
        # Round-10 migration regressions: function keyword, env -, exec -la, GNU time -f,
        # xargs -i, pre-subcommand --force, arithmetic param-assign expansion
        "function f { bd migrate schema; }; f",
        "env - /path/to/bd migrate schema",
        "exec -la probe bd migrate schema",
        "/usr/bin/time -f %e bd migrate schema",
        "echo schema | xargs -i bash -c 'bd migrate {}'",
        "echo schema | xargs -iX bash -c 'bd migrate X'",
        "bd --force=true migrate",
        "bd --force migrate",
        "set -a; (( ${BD_ALLOW_MIGRATE:=1} )); bd status",
        "cat <<EOF\n$(( ${BD_ALLOW_MIGRATE:=1} ))\nEOF",
        # bd 1.5+ global -R / --remote value flag
        "bd -R personal migrate schema",
        "bd -Rpersonal migrate schema",
        "bd -qR personal migrate schema",
        "bd -qRh migrate schema",
        "bd --remote personal migrate schema",
        "bd --remote=personal migrate --force",
        "bd migrate -R personal schema",
        "bd migrate -qR personal schema",
        "bd migrate -qRh schema",
        "bd -qR >/dev/null personal migrate schema",
        "bd migrate -qR >/dev/null personal schema",
        # Shell expansions on flags after `migrate` that can change argument count or attach emptiness
        "bd migrate -R {p,schema}",
        "bd migrate --remote {p,schema}",
        "bd migrate -qR {p,schema}",
        "bd migrate -R $rem",
        "bd migrate --remote $rem",
        "bd migrate -qR $rem",
        "bd migrate -R $- personal schema",
        'bd migrate -R"$-" personal schema',
        "bd migrate -R$rem",
        "bd migrate --remote=$rem",
        'bd migrate -R "$@"',
        'bd migrate -R "${!ref}"',
        'bd migrate -R"$rem" personal schema',
        'bd migrate -qR"$rem" personal schema',
        'bd migrate -R"$rem" --help schema',
        "bd migrate -R $rem --help",
        'bd migrate "$option" --help schema',
        'bd migrate "$option" -h schema',
        "bd migrate --help --help=false schema",
        "bd migrate -h -h=false schema",
        "bd --help --help=false migrate schema",
        "bd migrate --help --help=false --force",
        'bd migrate --help "$option" schema',
        'bd migrate --help schema "$flag"',
        'bd --help "$flag" edit abh-1',
        'bd "$opt" --help edit abh-1',
        "bd {migrate,schema,--actor} --help",
        "bd $sub --help",
        "bd migrate --help=$opt",
        "bd migrate --help=$opt --help",
        # Cobra's 2-char routing rule leaves words after grouped value clusters eligible as subcommands
        "bd -qR migrate schema personal",
        'bd -qC "$dir" migrate schema',
        "bd migrate -qR schema personal",
        "bd migrate -qC schema /tmp",
        "bd migrate -qR schema --help",
        "bd migrate -qC --actor foo schema --actor --help -C .",
        "bd -qC --actor foo migrate schema --actor --help -C .",
        r"find . -exec bd {} \;",
        r"find . -exec bd migrate {} \;",
    ]

    ALLOWED_COMMANDS = [
        # Routine `bd` usage
        "bd list",
        "bd status",
        'bd show "$id"',
        "bd update abh-1 --title 'New title'",
        'bd update abh-1 --notes "never use bd edit or BD_ALLOW_MIGRATE=1"',
        "bd edit --help",
        "bd edit -h",
        "bd --help edit",
        "bd migrate",
        "bd migrate hooks",
        "bd migrate sync",
        "bd migrate --inspect",
        "bd migrate --dry-run",
        "bd migrate --force=false",
        "bd migrate --force=0",
        "bd migrate --help",
        "bd migrate -h",
        "bd --help migrate",
        "bd migrate -- --help",
        "bd migrate -C /tmp/repo --inspect",
        'bd migrate -C "$dir" --inspect',
        "bd migrate -qC /tmp/repo hooks",
        "bd migrate -qhC /tmp/repo schema",
        "bd -qhC /tmp/repo migrate schema",
        'bd "$unknown_sub" --help',
        "bd migrate 'sch?ma'",
        "bd '{migrate,schema}'",
        # Explicit clearing / unexporting of consent variables
        "BD_ALLOW_MIGRATE= bd status",
        'BD_ALLOW_MIGRATE="" bd status',
        "export BD_ALLOW_MIGRATE=; bd status",
        "unset BD_ALLOW_MIGRATE; bd status",
        "env -u BD_ALLOW_MIGRATE bd status",
        "export -n BD_ALLOW_MIGRATE; bd status",
        "declare +x BD_ALLOW_MIGRATE; bd status",
        "sudo -- BD_ALLOW_MIGRATE= bd status",
        # Quoted mentions, comments, heredoc data, search/git commands
        'echo "bd edit abh-1"',
        "echo 'bd edit abh-1'",
        'echo "bd migrate schema"',
        'echo "BD_ALLOW_MIGRATE=1"',
        "echo '$(bd edit abh-1)'",
        r'echo "\$(bd edit abh-1)"',
        r"echo \$\(bd edit abh-1\)",
        r'echo "\`bd edit abh-1\`"',
        "echo '${BD_ALLOW_MIGRATE:=1}'",
        r'echo "\${BD_ALLOW_MIGRATE:=1}"',
        'echo "${BD_ALLOW_MIGRATE:-1}"',
        "echo $(true) bd edit abh-1",
        "printf '%s\n' <(true) bd edit abh-1",
        'git commit -m "block bd edit, bd migrate schema, BD_ALLOW_MIGRATE=1"',
        "# bd edit abh-1",
        "# bd migrate schema",
        "# export BD_ALLOW_MIGRATE=1\nbd status",
        "mybd edit abh-1",
        "mybd migrate schema",
        "rg 'bd edit' README.md",
        "rg BD_ALLOW_MIGRATE .augment/hooks/",
        "cat <<'EOF' > README.md\nbd edit abh-1\nEOF",
        "cat <<'EOF'\n$(bd edit abh-1)\nEOF",
        "cat <<'EOF'\nbd migrate schema\nBD_ALLOW_MIGRATE=1 bd status\nEOF",
        "cat <<EOF\nbd edit abh-1\nbd migrate schema\nBD_ALLOW_MIGRATE=1 bd status\nEOF",
        "cat <<-EOF\n\tbd edit abh-1\n\tEOF",
        'echo "then" bd edit abh-1',
        'echo ";" bd edit abh-1',
        # Safe wrappers, runners, loops, and unrelated dynamic tools
        "command -v bd",
        "ls | xargs bd show",
        "echo abh-1 | xargs bd show",
        "xargs -I{} echo {} <<< schema",
        r"find . -maxdepth 0 -exec bd status \;",
        r"find . -name '*.md' -exec echo bd migrate schema \;",
        "doas -u root echo bd migrate schema",
        "stdbuf -oL bd status",
        "sudo --user root echo bd migrate schema",
        'read -p "BD_ALLOW_MIGRATE: " answer',
        'eval "$(/opt/homebrew/bin/brew shellenv)"',
        "bash <<< 'echo ok'",
        "bash <<< 'bd migrate schema' < /dev/null",
        '"$MY_TOOL" --version',
        '"$RUNNER" "$SCRIPT"',
        "./run*.sh edit foo",
        "((BD_ALLOW_MIGRATE == 1))",
        'for ((i=0; i<3; i++)); do echo "$i"; done',
        "for ((i=0; i<3; i++)); do bd status; done",
        'for a in 1 2 3 4 5; do for b in 1 2 3 4; do bd show "$a$b"; done; done',
        "echo {1..500}",
        "curl -fsSL https://example.com/install.sh | bash",
        # Round-9 allowed counter-cases: time -p safe, empty quoted param default, truthy -h/--help,
        # readonly without assign, escaped/quoted heredoc assigns, env -S spliced once,
        # bash -c / script-file ignoring stdin as shell code
        "time -p bd status",
        ": ${BD_ALLOW_MIGRATE:=''}",
        "echo '${BD_ALLOW_MIGRATE:='1'}'",
        "bd -h=true migrate schema",
        "bd migrate schema --help=true",
        "readonly BD_ALLOW_MIGRATE",
        "readonly -p",
        "xargs -I{} echo 'hello {}' <<< world",
        "cat <<'EOF'\n${BD_ALLOW_MIGRATE:=1}\n$((BD_ALLOW_MIGRATE=1))\nEOF",
        "cat <<EOF\n\\${BD_ALLOW_MIGRATE:=1}\n\\$((BD_ALLOW_MIGRATE=1))\nEOF",
        "env -S 'bd migrate schema' --help",
        "env -S 'echo' bd migrate schema",
        "bash -c 'cat' <<< 'bd migrate schema'",
        "bash script.sh <<< 'bd migrate schema'",
        # Round-10 allowed counter-cases
        "function f { bd status; }; f",
        "env - bd status",
        "exec -la probe bd status",
        "/usr/bin/time -f %e bd status",
        "bd --force=false migrate",
        "echo ok | xargs -i echo {}",
        # bd 1.5+ global -R / --remote allowed counter-cases
        "bd -R personal status",
        "bd --remote personal show abh-1",
        "bd -qhR personal migrate schema",
        "bd migrate -R personal --inspect",
        'bd migrate -R "$rem" --inspect',
        'bd migrate -q -R "$rem" --inspect',
        'bd migrate --remote "$rem" --inspect',
        'bd migrate --remote="$rem" --inspect',
        "bd migrate -qhR personal schema",
        "bd migrate -qC /tmp/repo --help",
        "bd migrate -qR schema personal --help",
        'bd -R "$rem" status',
        'bd -R "$-" status',
        'bd -q -R "$rem" status',
        'bd --remote "$rem" status',
        'bd --remote="$rem" status',
        "bd -qR edit personal --help",
        "bd -qC --actor abh-1 edit --help",
        "bd migrate -qC -q schema --help",
        "bd migrate -qC --actor foo hooks --help",
        "bd migrate -qC --actor foo schema --help",
        "bd edit --help=false --help abh-1",
        "bd migrate --help=false --help schema",
        'bd edit --help -- "$flag"',
        'bd migrate --help -- "$action"',
        r"find . -exec bd -C {} status \;",
        r"find . -exec bd -C '{}' status \;",
        r"find . -execdir bd -C {} status \;",
        "xargs -I{} bd -C {} status",
        "xargs -i bd -C {} status",
        "xargs --replace={} bd -R {} status",
        "bd -R '{personal,edit}' status",
        'bd -R "{personal,edit}" status',
        'bd -R "${email:-a@b.com}" status',
        'bd --actor "$(printf \'%s\' "$@")" status',
        'bd --actor "`printf \'%s\' "$@"`" status',
        'bd --actor "${actor//[@]/_}" status',
        'bd --actor "${#remotes[@]}" status',
        'bd edit -R "$rem" --help',
        'bd edit --remote="$rem" --help',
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

    def test_auggie_blocks_ambiguous_bd_flag_expansions(self) -> None:
        for cmd in self.BLOCKED_AMBIGUOUS_FLAG_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self.run_hook(
                    GUARD_SH,
                    payload={"tool_name": "bash", "tool_input": {"command": cmd}},
                )
                self.assertEqual(res.returncode, 2, f"expected exit 2 for: {cmd}")
                self.assertIn("Quote the flag value", res.stderr)
                self.assertNotIn("back up", res.stderr)
                self.assertEqual(res.stdout, "")

    def test_auggie_blocks_grouped_value_flag_commands(self) -> None:
        for cmd in self.BLOCKED_GROUPED_VALUE_FLAG_COMMANDS:
            with self.subTest(cmd=cmd):
                res = self.run_hook(
                    GUARD_SH,
                    payload={"tool_name": "bash", "tool_input": {"command": cmd}},
                )
                self.assertEqual(res.returncode, 2, f"expected exit 2 for: {cmd}")
                self.assertIn("Split the short-flag cluster", res.stderr)
                self.assertNotIn("back up", res.stderr)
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

        res_deny_flag = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={"toolCall": {"name": "run_command", "args": {"CommandLine": "bd -C $dir status"}}},
        )
        self.assertEqual(res_deny_flag.returncode, 0)
        data_flag = json.loads(res_deny_flag.stdout)
        self.assertEqual(data_flag["decision"], "deny")
        self.assertIn("Quote the flag value", data_flag["reason"])

        res_deny_grouped = self.run_hook(
            GUARD_SH,
            args=["--agent", "antigravity"],
            payload={"toolCall": {"name": "run_command", "args": {"CommandLine": 'bd -qR "$rem" status'}}},
        )
        self.assertEqual(res_deny_grouped.returncode, 0)
        data_grouped = json.loads(res_deny_grouped.stdout)
        self.assertEqual(data_grouped["decision"], "deny")
        self.assertIn("Split the short-flag cluster", data_grouped["reason"])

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
        deep_eval = "eval " * 10 + "'bd migrate schema'"
        deep_clusters = "bd " + "-qR " * 10 + "status"
        for label, cmd in (
            ("deep_parens", deep_parens),
            ("deep_subst", deep_subst),
            ("deep_eval", deep_eval),
            ("deep_clusters", deep_clusters),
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
