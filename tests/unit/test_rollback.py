"""Unit and local git end-to-end tests for gitsmith.rollback."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gitsmith import rollback
from gitsmith.output import CliError


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _make_repo_with_origin(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create a bare origin and local clone with 2 commits + lightweight & annotated tags."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-q", str(bare))

    local = tmp_path / "app"
    _git(tmp_path, "clone", "-q", str(bare), str(local))
    _git(local, "config", "user.name", "Tester")
    _git(local, "config", "user.email", "tester@example.com")

    (local / "app.txt").write_text("v1\n", encoding="utf-8")
    _git(local, "add", "app.txt")
    _git(local, "commit", "-q", "-m", "release v1.0.0")
    sha1 = _git(local, "rev-parse", "HEAD")
    _git(local, "tag", "-a", "v1.0.0", "-m", "annotated v1.0.0")

    (local / "app.txt").write_text("v2\n", encoding="utf-8")
    _git(local, "add", "app.txt")
    _git(local, "commit", "-q", "-m", "release v2.0.0")
    sha2 = _git(local, "rev-parse", "HEAD")
    _git(local, "tag", "v2.0.0")

    _git(local, "push", "-q", "-u", "origin", "HEAD")
    _git(local, "push", "-q", "origin", "--tags")
    return local, bare, sha1, sha2


# ── URL / target parsing ─────────────────────────────────────────────────


def test_parse_github_and_gitlab_urls(tmp_path: Path, monkeypatch):
    t1 = rollback.parse_repo_target("https://github.com/ynsr/workagent.git")
    assert t1.provider == "github" and t1.host == "github.com" and t1.project_path == "ynsr/workagent"

    t2 = rollback.parse_repo_target("git@github.com:ynsr/workagent.git")
    assert t2.provider == "github" and t2.project_path == "ynsr/workagent"

    t3 = rollback.parse_repo_target("https://gitlab.com/group/sub/service/-/tree/main")
    assert t3.provider == "gitlab" and t3.project_path == "group/sub/service"

    t4 = rollback.parse_repo_target("ynsr/gitsmith")
    assert t4.provider == "github" and t4.project_path == "ynsr/gitsmith"

    # Self-hosted GitLab auto-detection from glab config.yml (hosts only, no tokens)
    cfg = tmp_path / "xdg"
    glab_cfg = cfg / "glab-cli" / "config.yml"
    glab_cfg.parent.mkdir(parents=True)
    glab_cfg.write_text("hosts:\n  git.company.internal:\n    api_protocol: https\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))

    t5 = rollback.parse_repo_target("https://git.company.internal/team/api.git")
    assert t5.provider == "gitlab" and t5.host == "git.company.internal" and t5.project_path == "team/api"

    # Unknown host without config requires --provider
    with pytest.raises(CliError) as exc:
        rollback.parse_repo_target("https://git.unknown.example/org/app")
    assert exc.value.status == 2

    t6 = rollback.parse_repo_target("https://git.unknown.example/org/app", provider="gitlab")
    assert t6.provider == "gitlab"


# ── Local repository e2e ─────────────────────────────────────────────────


def test_local_rollback_lifecycle_and_safety(tmp_path: Path):
    local, bare, sha1, sha2 = _make_repo_with_origin(tmp_path)
    orig_branch = _git(local, "rev-parse", "--abbrev-ref", "HEAD")

    # 1. Status before any rollback
    st0 = rollback.get_rollback_status(str(local))
    assert st0["provider"] == "local"
    assert st0["exists_remote"] is False

    # 2. List tags and commits
    tags = rollback.list_rollback_refs(str(local), kind="tags", limit=10)
    assert {t["ref"] for t in tags} == {"v1.0.0", "v2.0.0"}
    commits = rollback.list_rollback_refs(str(local), kind="commits", limit=10)
    assert len(commits) == 2

    # 3. First rollback to annotated tag v1.0.0 (peels to commit sha1, leaves HEAD untouched)
    target, resolved, state, actions = rollback.plan_rollback("v1.0.0", repo=str(local))
    assert resolved.sha == sha1
    res = rollback.execute_rollback(target, resolved, state, actions)
    assert res["status"] == "pushed"
    assert res["target_sha"] == sha1
    assert _git(local, "rev-parse", "--abbrev-ref", "HEAD") == orig_branch  # working tree untouched
    assert _git(bare, "rev-parse", "refs/heads/hotfix/rollback") == sha1

    # 4. Second rollback without --force MUST fail
    with pytest.raises(CliError) as exc:
        rollback.plan_rollback(sha2, repo=str(local))
    assert exc.value.status == 1
    assert "--force" in exc.value.hint

    # 5. Second rollback WITH --force succeeds and updates remote
    target2, resolved2, state2, actions2 = rollback.plan_rollback(sha2, repo=str(local), force=True)
    assert state2.remote_sha == sha1
    res2 = rollback.execute_rollback(target2, resolved2, state2, actions2, force=True)
    assert res2["previous_sha"] == sha1
    assert res2["target_sha"] == sha2
    assert _git(bare, "rev-parse", "refs/heads/hotfix/rollback") == sha2

    # 6. --checkout refuses dirty working tree
    (local / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
    with pytest.raises(CliError) as exc_dirty:
        rollback.plan_rollback("v1.0.0", repo=str(local), force=True, checkout=True)
    assert "dirty" in str(exc_dirty.value).lower()
    (local / "dirty.txt").unlink()

    # 7. --checkout on clean tree switches HEAD to hotfix/rollback
    t3, r3, s3, a3 = rollback.plan_rollback("v1.0.0", repo=str(local), force=True, checkout=True)
    rollback.execute_rollback(t3, r3, s3, a3, force=True, checkout=True)
    assert _git(local, "rev-parse", "--abbrev-ref", "HEAD") == "hotfix/rollback"
    assert _git(local, "rev-parse", "HEAD") == sha1


# ── Remote GitHub API (mocked gh) ────────────────────────────────────────


def test_github_api_create_and_force_update(monkeypatch):
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_run_cmd(name: str, *args: str, **kwargs):
        calls.append((name, args))
        endpoint = args[1]
        if endpoint.startswith("repos/ynsr/demo/commits/v1.0.0"):
            return json.dumps(
                {
                    "sha": "1111111111111111111111111111111111111111",
                    "commit": {
                        "message": "release v1.0.0\n\nbody",
                        "author": {"name": "Dev"},
                        "committer": {"date": "2026-12-01T10:00:00Z"},
                    },
                }
            )
        if endpoint == "repos/ynsr/demo/git/ref/heads/hotfix/rollback":
            raise CliError("gh failed: HTTP 404 Not Found", "error", "", 1)
        if endpoint == "repos/ynsr/demo/git/refs":
            return json.dumps({"ref": "refs/heads/hotfix/rollback"})
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(rollback, "_run_cmd", fake_run_cmd)
    t, r, s, a = rollback.plan_rollback("v1.0.0", repo="https://github.com/ynsr/demo")
    assert t.provider == "github" and not s.exists_remote
    out = rollback.execute_rollback(t, r, s, a)
    assert out["status"] == "pushed"
    assert out["branch_url"] == "https://github.com/ynsr/demo/tree/hotfix/rollback"
    assert any("-X" in c[1] and "POST" in c[1] for c in calls)

    # Now simulate branch existing -> force PATCH
    calls.clear()

    def fake_run_cmd_existing(name: str, *args: str, **kwargs):
        calls.append((name, args))
        endpoint = args[1]
        if endpoint.startswith("repos/ynsr/demo/commits/"):
            return json.dumps(
                {
                    "sha": "2222222222222222222222222222222222222222",
                    "commit": {
                        "message": "v2",
                        "author": {"name": "Dev"},
                        "committer": {"date": "2026-12-02T10:00:00Z"},
                    },
                }
            )
        if endpoint in (
            "repos/ynsr/demo/git/ref/heads/hotfix/rollback",
            "repos/ynsr/demo/git/refs/heads/hotfix/rollback",
        ):
            if "-X" in args and "PATCH" in args:
                return json.dumps({"ref": "refs/heads/hotfix/rollback"})
            return json.dumps({"object": {"sha": "1111111111111111111111111111111111111111"}})
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(rollback, "_run_cmd", fake_run_cmd_existing)
    with pytest.raises(CliError):
        rollback.plan_rollback("v2.0.0", repo="https://github.com/ynsr/demo", force=False)

    t2, r2, s2, a2 = rollback.plan_rollback("v2.0.0", repo="https://github.com/ynsr/demo", force=True)
    out2 = rollback.execute_rollback(t2, r2, s2, a2, force=True)
    assert out2["previous_sha"] == "1111111111111111111111111111111111111111"
    assert any("PATCH" in c[1] and "force=true" in c[1] for c in calls)


# ── Remote GitLab API (mocked glab) ──────────────────────────────────────


def test_gitlab_api_force_recreate_and_protected_refusal(monkeypatch):
    calls: list[tuple[str, tuple[str, ...]]] = []

    def make_fake(protected: bool):
        def fake_run_cmd(name: str, *args: str, **kwargs):
            calls.append((name, args))
            joined = " ".join(args)
            if "/repository/commits/v1.0.0" in joined:
                return json.dumps(
                    {
                        "id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "title": "release v1.0.0",
                        "author_name": "Dev",
                        "committed_date": "2026-12-01T10:00:00Z",
                    }
                )
            if "/repository/branches/hotfix%2Frollback" in joined:
                if "DELETE" in args:
                    return ""
                return json.dumps(
                    {
                        "name": "hotfix/rollback",
                        "protected": protected,
                        "commit": {"id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "title": "old rollback"},
                    }
                )
            if "/repository/branches" in joined and "POST" in args:
                return json.dumps({"name": "hotfix/rollback"})
            raise AssertionError(f"unexpected glab call: {args}")

        return fake_run_cmd

    # Protected branch MUST fail even with --force
    monkeypatch.setattr(rollback, "_run_cmd", make_fake(protected=True))
    with pytest.raises(CliError) as exc:
        rollback.plan_rollback("v1.0.0", repo="https://gitlab.com/group/sub/app", force=True)
    assert "protected" in str(exc.value).lower()

    # Unprotected branch with --force deletes then recreates
    calls.clear()
    monkeypatch.setattr(rollback, "_run_cmd", make_fake(protected=False))
    t, r, s, a = rollback.plan_rollback("v1.0.0", repo="https://gitlab.com/group/sub/app", force=True)
    out = rollback.execute_rollback(t, r, s, a, force=True)
    assert out["status"] == "pushed"
    assert out["branch_url"] == "https://gitlab.com/group/sub/app/-/tree/hotfix/rollback"
    methods = [c[1][c[1].index("-X") + 1] for c in calls if "-X" in c[1]]
    assert methods == ["DELETE", "POST"]
