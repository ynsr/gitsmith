"""Unit and local git tests for gitsmith worktree & link utilities (migrated from git-wt)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gitsmith import link_utils, worktree
from gitsmith.git_utils import GitRepo
from gitsmith.link_utils import (
    detect_tool_from_link,
    extract_issue_id,
    parse_title_to_branch_components,
)
from gitsmith.output import CliError
from gitsmith.worktree import build_branch_name, cleanup_task, finish_task, start_task


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def test_build_branch_name():
    assert build_branch_name(branch="custom/name") == "custom/name"
    assert build_branch_name(type_="feat", issue="42", slug="add login") == "feat/42--add-login"
    assert build_branch_name(type_="fix", issue="99") == "fix/99"


def test_link_detection_and_title_parsing():
    assert detect_tool_from_link("https://github.com/ynsr/workagent/issues/22") == "gh"
    assert extract_issue_id("https://github.com/ynsr/workagent/issues/22", "gh") == "22"

    assert detect_tool_from_link("https://gitlab.com/org/repo/-/issues/430") == "glab"
    assert extract_issue_id("https://gitlab.com/org/repo/-/issues/430", "glab") == "430"

    assert detect_tool_from_link("https://company.atlassian.net/browse/PROJ2-123") == "jira-cli"
    assert extract_issue_id("https://company.atlassian.net/browse/PROJ2-123", "jira-cli") == "PROJ2-123"

    parsed = parse_title_to_branch_components("[API] chore: Migrate git-wt to gitsmith!", "101")
    assert parsed == {"type_": "chor", "issue": "101", "slug": "migrate-git-wt-to-gitsmith"}


def test_gitlab_nested_subgroup_link_fallback(monkeypatch):
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_run_cmd(name: str, *args: str, **kwargs):
        calls.append((name, args))
        if len(calls) == 1:
            return None  # direct URL fails -> triggers -R fallback
        return "Feat: Support nested groups\n"

    monkeypatch.setattr(link_utils, "_run_cmd", fake_run_cmd)
    title = link_utils.fetch_issue_title("https://gitlab.com/org/sub/service/-/issues/42", "glab")
    assert title == "Feat: Support nested groups"
    assert calls[1][1] == ("issue", "view", "42", "-R", "org/sub/service")


def test_worktree_start_list_and_cleanup(tmp_path: Path):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-q", str(bare))

    repo = tmp_path / "demo"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init")
    default_br = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "push", "-q", "-u", "origin", default_br)

    created = start_task(repo, type_="feat", issue="7", slug="test-wt", base=default_br, ephemeral=True)
    wt_path = Path(created["worktree_path"])
    assert created["action"] == "created"
    assert created["branch"] == "feat/7--test-wt"
    assert wt_path.is_dir()

    wts = GitRepo(repo).worktree_paths()
    assert any(w["branch"] == "feat/7--test-wt" for w in wts)

    # Dry run cleanup does not remove worktree
    dry = cleanup_task(repo, branch="feat/7--test-wt", delete_branch=True, dry_run=True)
    assert dry["dry_run"] is True and wt_path.is_dir()

    # Real cleanup removes worktree and local branch
    cleaned = cleanup_task(repo, branch="feat/7--test-wt", force=True, delete_branch=True)
    assert not wt_path.exists()
    assert any("removed worktree" in a for a in cleaned["actions"])


def test_worktree_start_force_resume_dirty_and_finish(tmp_path: Path, monkeypatch):
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-q", str(bare))

    repo = tmp_path / "demo"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init")
    default_br = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "push", "-q", "-u", "origin", default_br)

    # Leading '-' branch rejected
    with pytest.raises(CliError) as exc_bad:
        start_task(repo, branch="-D", base=default_br, ephemeral=True)
    assert exc_bad.value.status == 2

    # Create local branch without worktree, then recreate with --force
    _git(repo, "branch", "feat/force-me")
    with pytest.raises(CliError):
        start_task(repo, branch="feat/force-me", base=default_br, ephemeral=True, force=False)
    recreated = start_task(repo, branch="feat/force-me", base=default_br, ephemeral=True, force=True)
    wt_force = Path(recreated["worktree_path"])
    assert recreated["action"] == "created" and wt_force.is_dir()

    # --resume on existing worktree returns resumed
    resumed = start_task(repo, resume="feat/force-me", base=default_br, ephemeral=True)
    assert resumed["action"] == "resumed" and Path(resumed["worktree_path"]).resolve() == wt_force.resolve()

    # Dirty base refuses without --on-dirty, succeeds with --on-dirty stash
    (repo / "dirty.txt").write_text("wip\n", encoding="utf-8")
    with pytest.raises(CliError) as exc_dirty:
        start_task(repo, branch="feat/dirty-test", base=default_br, ephemeral=True)
    assert exc_dirty.value.status == 2
    stashed = start_task(repo, branch="feat/dirty-test", base=default_br, ephemeral=True, on_dirty="stash")
    wt_dirty = Path(stashed["worktree_path"])
    assert wt_dirty.is_dir()

    # finish_task pushes branch and opens draft PR via mocked gh
    monkeypatch.setattr(worktree, "detect_host_cli", lambda _root: "gh")
    monkeypatch.setattr(worktree, "_run_cmd", lambda name, *args, **kw: "https://github.com/ynsr/demo/pull/9\n")
    fin = finish_task(wt_force, base=default_br, skip_tests=True)
    assert fin["pushed"] is True and fin["pr_url"] == "https://github.com/ynsr/demo/pull/9"

    # cleanup open-PR gate refuses non-TTY without confirm, succeeds with confirm=True
    monkeypatch.setattr(worktree, "_check_pr_state", lambda _root, _br: "OPEN")
    with pytest.raises(CliError) as exc_pr:
        cleanup_task(repo, branch="feat/force-me", force=False, confirm=None)
    assert "OPEN" in str(exc_pr.value)
    cleanup_task(repo, branch="feat/force-me", force=False, confirm=True, delete_branch=True)
    cleanup_task(repo, branch="feat/dirty-test", force=True, delete_branch=True)
