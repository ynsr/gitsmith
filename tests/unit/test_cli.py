"""Unit tests for gitsmith CLI surface, help contract, schema, and completions."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gitsmith import __version__
from gitsmith import cli as cli_mod
from gitsmith.cli import app
from gitsmith.cli_help import _CATALOG, ALLOWED_SAFETY_TAGS
from gitsmith.completions import install_completion
from gitsmith.output import CliError

runner = CliRunner()
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def test_version():
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0
    assert res.stdout.strip() == f"gitsmith {__version__}"


def test_root_help_full_and_compact_and_json():
    full = runner.invoke(app, ["--help"])
    assert full.exit_code == 0
    assert "NAME:" in full.stdout and "WORKFLOWS" in full.stdout and "COMMANDS" in full.stdout
    assert "Exit codes:" in full.stdout
    assert not ANSI_RE.search(full.stdout)
    assert len(full.stdout.splitlines()) <= 120
    assert len(full.stdout) <= 12000

    short_h = runner.invoke(app, ["-h"])
    assert short_h.exit_code == 0
    assert short_h.stdout == full.stdout

    compact = runner.invoke(app, ["--help-compact"])
    assert compact.exit_code == 0
    assert "Tip: pass --help (or -h)" in compact.stdout

    hc = runner.invoke(app, ["-hc"])
    assert hc.exit_code == 0
    assert hc.stdout == compact.stdout

    hj = runner.invoke(app, ["--help-json"])
    assert hj.exit_code == 0
    payload = json.loads(hj.stdout)
    assert payload["name"] == "gitsmith"
    names = {c["name"] for c in payload.get("commands", [])}
    assert {"rollback", "wt", "completions", "doctor", "schema"}.issubset(names)


def test_group_and_leaf_help_budgets():
    for group in ("rollback", "wt", "completions"):
        res = runner.invoke(app, [group, "--help"])
        assert res.exit_code == 0, res.output
        assert "NAME:" in res.stdout and "SUBCOMMANDS" in res.stdout
        assert not ANSI_RE.search(res.stdout)
        assert len(res.stdout.splitlines()) <= 80
        assert len(res.stdout) <= 6500

        res_j = runner.invoke(app, [group, "--help-json"])
        assert res_j.exit_code == 0
        assert json.loads(res_j.stdout)

    for leaf in (
        ["rollback", "apply"],
        ["rollback", "status"],
        ["rollback", "refs"],
        ["wt", "start"],
        ["wt", "finish"],
        ["wt", "cleanup"],
        ["wt", "list"],
        ["completions", "show"],
        ["completions", "install"],
        ["doctor"],
        ["schema"],
    ):
        res = runner.invoke(app, [*leaf, "--help"])
        assert res.exit_code == 0, f"{leaf}: {res.output}"
        assert "NAME:" in res.stdout and "USAGE:" in res.stdout and "SAFETY:" in res.stdout
        assert not ANSI_RE.search(res.stdout)
        assert len(res.stdout.splitlines()) <= 55
        assert len(res.stdout) <= 4500


def test_schema_command():
    res = runner.invoke(app, ["schema"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["name"] == "gitsmith"
    assert "rollback apply" in data["commands"]
    assert "wt start" in data["commands"]

    # Option names must match real CLI flags (never Python parameter names like --as-json / --type-)
    doctor_opts = {p["option"] for p in data["commands"]["doctor"]}
    assert "--json" in doctor_opts and "--as-json" not in doctor_opts
    wt_start_opts = {p["option"] for p in data["commands"]["wt start"]}
    assert "--type" in wt_start_opts and "--type-" not in wt_start_opts
    wt_list_opts = {p["option"] for p in data["commands"]["wt list"]}
    assert "--csv" in wt_list_opts and "--as-csv" not in wt_list_opts


def test_group_subcommands_completeness_and_safety_tags():
    for group in ("rollback", "wt", "completions"):
        full = runner.invoke(app, [group, "--help"])
        hj = runner.invoke(app, [group, "--help-json"])
        assert full.exit_code == 0 and hj.exit_code == 0
        payload = json.loads(hj.stdout)
        for sub in payload["subcommands"]:
            assert f"  {sub['name']} " in full.stdout

    help_meta = _CATALOG["help_meta"]
    assert isinstance(help_meta, dict)
    for name, meta in help_meta.items():
        tags = set(meta.safety)
        assert tags.issubset(ALLOWED_SAFETY_TAGS), f"invalid safety tags on {name}: {tags}"
        assert not ({"read-only", "idempotent"}.issubset(tags)), f"mutually exclusive tags on {name}"


def test_help_env_override_and_output_precedence(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GITSMITH_HELP", "compact")
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0 and "Tip: pass --help (or -h)" in res.stdout
    monkeypatch.delenv("GITSMITH_HELP", raising=False)

    # Explicit --json must override GITSMITH_OUTPUT=table
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "init"], cwd=repo, check=True)

    monkeypatch.setenv("GITSMITH_OUTPUT", "table")
    res_json = runner.invoke(app, ["wt", "list", "--repo", str(repo), "--json", "-q"])
    assert res_json.exit_code == 0, res_json.output
    rows = json.loads(res_json.stdout)
    assert len(rows) == 1
    assert len(rows[0]["head"]) == 40
    assert "detached" in rows[0]

    # wt list --csv preserves 2-column git-wt parity
    monkeypatch.delenv("GITSMITH_OUTPUT", raising=False)
    res_csv = runner.invoke(app, ["wt", "list", "--repo", str(repo), "--csv"])
    assert res_csv.exit_code == 0
    assert res_csv.stdout.splitlines()[0] == "branch,path"


def test_confirm_tty_stdout_purity_and_ctrl_c(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda: "y")
    assert cli_mod._confirm_tty("Proceed?") is True
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Proceed?" in captured.err and "[y/N]" in captured.err

    def raise_interrupt():
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", raise_interrupt)
    with pytest.raises(KeyboardInterrupt):
        cli_mod._confirm_tty("Proceed?")


def test_completions_show_and_install(tmp_path: Path):
    res = runner.invoke(app, ["completions", "show", "bash"])
    assert res.exit_code == 0
    assert "_gitsmith_completion" in res.stdout

    target = tmp_path / "gitsmith.bash"
    path, changed = install_completion("bash", dest=target)
    assert path == target and changed is True
    assert target.is_file()
    # Idempotent second run
    path2, changed2 = install_completion("bash", dest=target)
    assert path2 == target and changed2 is False


def test_rollback_apply_dry_run_via_cli_runner(tmp_path: Path):
    """Rollback apply --dry-run emits valid JSON plan with detected release branch and payload."""
    repo = tmp_path / "app"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "develop"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-q", "-m", "release v1.0.0"], cwd=repo, check=True)
    subprocess.run(["git", "tag", "v1.0.0"], cwd=repo, check=True)
    subprocess.run(["git", "branch", "master"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://gitlab.com/org/app.git"], cwd=repo, check=True)

    res = runner.invoke(app, ["rollback", "apply", "v1.0.0", "--repo", str(repo), "--dry-run", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["status"] == "dry_run"
    assert payload["release_branch"] == "master"
    assert payload["var_name"] == "ROLLBACK_VERSION"
    assert payload["payload"] == {"ref": "master", "variables": [{"key": "ROLLBACK_VERSION", "value": "v1.0.0"}]}
    assert payload["dry_run"] is True
    assert "branch_pushed" not in payload
    assert payload["provider"] == "gitlab"

    # CSV output serializes dict payload as compact JSON (not Python repr)
    csv_res = runner.invoke(app, ["rollback", "apply", "v1.0.0", "--repo", str(repo), "--dry-run", "-o", "csv"])
    assert csv_res.exit_code == 0, csv_res.output
    assert '""ref"":""master""' in csv_res.stdout

    # --raw without <ref> raises usage CliError (exit 2 via main())
    raw_missing = runner.invoke(app, ["rollback", "apply", "--raw", "--repo", str(repo), "--yes"])
    assert isinstance(raw_missing.exception, CliError)
    assert raw_missing.exception.status == 2
