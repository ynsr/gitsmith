"""Unit tests for gitsmith CLI surface, help contract, schema, and completions."""

from __future__ import annotations

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from gitsmith import __version__
from gitsmith.cli import app
from gitsmith.completions import install_completion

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
