"""End-to-end via the real entry point (main()): envelope shape, exit codes, purity, non-block."""

from __future__ import annotations

import json
import os
import pty
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(sys.executable).parent / "gitsmith"
pytestmark = pytest.mark.skipif(not BIN.is_file(), reason=".venv/bin/gitsmith missing (run: uv sync)")


def _init_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo, check=True)
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    return repo


def run(*args: str, tmp_path: Path | None = None, env_extra: dict[str, str] | None = None, timeout: int = 10):
    env = dict(os.environ)
    if tmp_path is not None:
        env["GITSMITH_CONFIG_DIR"] = str(tmp_path / "cfg")
    for var in (
        "GITSMITH_OUTPUT",
        "GITSMITH_VERBOSE",
        "GITSMITH_QUIET",
        "GITSMITH_NO_INPUT",
        "NO_COLOR",
        "CI",
    ):
        env.pop(var, None)
    env.update(env_extra or {})
    return subprocess.run(
        [str(BIN), *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        env=env,
    )


def test_bad_subcommand_envelope_and_exit(tmp_path: Path):
    proc = run("__nope__", tmp_path=tmp_path)
    assert proc.returncode == 2
    assert proc.stdout == ""
    env = json.loads(proc.stderr)
    assert env["error"]["code"] == "usage"
    assert env["error"]["message"] and env["error"]["hint"]


def test_help_documents_exit_codes_and_version(tmp_path: Path):
    help_out = run("--help", tmp_path=tmp_path)
    assert help_out.returncode == 0 and "exit code" in help_out.stdout.lower()
    version = run("--version", tmp_path=tmp_path)
    assert version.returncode == 0 and version.stdout.startswith("gitsmith ")


def test_bare_invocation_is_usage_error(tmp_path: Path):
    proc = run(tmp_path=tmp_path)
    assert proc.returncode == 2
    assert json.loads(proc.stderr)["error"]["code"] == "usage"


def test_stdout_purity_and_output_matrix(tmp_path: Path):
    repo = _init_sample_repo(tmp_path)
    proc = run("rollback", "refs", "--repo", str(repo), tmp_path=tmp_path)
    assert proc.returncode == 0 and "v1.0.0" in proc.stdout
    assert not any(c in proc.stdout for c in "╭╰│├└") and "\x1b" not in proc.stdout

    data = run("rollback", "refs", "--repo", str(repo), "--output", "json", tmp_path=tmp_path)
    assert data.returncode == 0
    rows = json.loads(data.stdout)
    assert rows[0]["ref"] == "v1.0.0"

    for fmt, delim in (("csv", ","), ("tsv", "\t")):
        p = run("rollback", "refs", "--repo", str(repo), "-o", fmt, tmp_path=tmp_path)
        assert p.returncode == 0
        assert delim in p.stdout.splitlines()[0]


def test_rollback_apply_dry_run_and_non_tty_gate(tmp_path: Path):
    repo = _init_sample_repo(tmp_path)
    # Missing --yes in non-TTY fails fast with exit 2
    no_yes = run("rollback", "apply", "v1.0.0", "--repo", str(repo), "--no-fetch", tmp_path=tmp_path)
    assert no_yes.returncode == 2
    assert json.loads(no_yes.stderr)["error"]["code"] == "usage"

    # --dry-run succeeds without --yes and prints plan
    dry = run(
        "rollback", "apply", "v1.0.0", "--repo", str(repo), "--no-fetch", "--dry-run", "--json", tmp_path=tmp_path
    )
    assert dry.returncode == 0
    payload = json.loads(dry.stdout)
    assert payload["dry_run"] is True
    assert payload["branch"] == "hotfix/rollback"
    assert payload["actions"]


def test_completion_bash_via_real_entry(tmp_path: Path):
    proc = run("completions", "show", "bash", tmp_path=tmp_path)
    assert proc.returncode == 0 and "_gitsmith_completion" in proc.stdout


def test_unknown_output_format_subprocess(tmp_path: Path):
    repo = _init_sample_repo(tmp_path)
    proc = run("rollback", "refs", "--repo", str(repo), "--output", "yaml", tmp_path=tmp_path)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert json.loads(proc.stderr)["error"]["code"] == "usage"


def test_json_output_signals_drive_envelope_on_tty_stderr(tmp_path: Path):
    repo = _init_sample_repo(tmp_path)
    master, slave = pty.openpty()
    env = dict(os.environ)
    env["GITSMITH_CONFIG_DIR"] = str(tmp_path / "cfg")
    try:
        proc = subprocess.run(
            [str(BIN), "rollback", "refs", "--repo", str(repo), "-o", "yaml"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=slave,
            env=env,
            timeout=10,
        )
        err = os.read(master, 65536).decode()
    finally:
        os.close(master)
        os.close(slave)
    assert proc.returncode == 2
    assert "error[usage]:" in err and '"error"' not in err


def test_rollback_apply_partial_ci_failure_subprocess_envelope(tmp_path: Path):
    """Partial CI failure via main() emits JSON record on stdout, JSON error envelope on stderr, and exits 4."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)

    local = tmp_path / "app"
    subprocess.run(["git", "clone", "-q", str(bare), str(local)], check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=local, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=local, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "release v1.0.0\n\n[skip ci]"], cwd=local, check=True)
    subprocess.run(["git", "tag", "v1.0.0"], cwd=local, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "HEAD"], cwd=local, check=True)

    proc = run("rollback", "apply", "v1.0.0", "--repo", str(local), "--no-fetch", "--yes", "--json", tmp_path=tmp_path)
    assert proc.returncode == 4, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "partial"
    assert payload["branch_pushed"] is True
    assert payload["ci_skip_reason"] == "[skip ci]"
    err_env = json.loads(proc.stderr)
    assert err_env["error"]["code"] == "partial"
    assert err_env["error"]["message"] and err_env["error"]["hint"]
