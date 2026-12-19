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
    t = rollback.parse_repo_target("https://gitlab.com/group/sub/app")
    assert t.provider == "gitlab" and t.project_path == "group/sub/app"
    t, r, s, a = rollback.plan_rollback("v1.0.0", repo="https://gitlab.com/group/sub/app", force=True)
    out = rollback.execute_rollback(t, r, s, a, force=True)
    assert out["status"] == "pushed"
    assert out["branch_url"] == "https://gitlab.com/group/sub/app/-/tree/hotfix/rollback"
    methods = [c[1][c[1].index("-X") + 1] for c in calls if "-X" in c[1]]
    assert methods == ["DELETE", "POST"]


def test_url_parsing_edge_cases_and_self_hosted_configs(tmp_path: Path, monkeypatch):
    # ssh:// with custom port
    t_ssh = rollback.parse_repo_target("ssh://git@gitlab.example.com:2222/group/sub/repo.git")
    assert t_ssh.provider == "gitlab" and t_ssh.host == "gitlab.example.com" and t_ssh.project_path == "group/sub/repo"

    # Repo literally named 'releases' or 'tags' must not be truncated
    t_rel = rollback.parse_repo_target("https://github.com/org/releases/tree/main")
    assert t_rel.provider == "github" and t_rel.project_path == "org/releases"
    t_tags = rollback.parse_repo_target("https://github.com/org/tags")
    assert t_tags.provider == "github" and t_tags.project_path == "org/tags"

    # 4-space indented glab config with inline comments + GHE hosts.yml
    cfg = tmp_path / "xdg"
    glab_cfg = cfg / "glab-cli" / "config.yml"
    glab_cfg.parent.mkdir(parents=True)
    glab_cfg.write_text("hosts: # self-hosted\n    git.fourspace.internal: # corp\n        api_protocol: https\n")
    gh_cfg = cfg / "gh" / "hosts.yml"
    gh_cfg.parent.mkdir(parents=True)
    gh_cfg.write_text("ghe.corp.internal:\n    user: dev\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    monkeypatch.delenv("GLAB_CONFIG_DIR", raising=False)
    monkeypatch.delenv("GH_CONFIG_DIR", raising=False)

    assert rollback.parse_repo_target("https://git.fourspace.internal/team/app").provider == "gitlab"
    assert rollback.parse_repo_target("https://ghe.corp.internal/org/app").provider == "github"

    # Explicit --provider with shorthand beats incidental local directory of same name
    incidental = tmp_path / "org" / "app"
    incidental.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    t_short = rollback.parse_repo_target("org/app", provider="gitlab")
    assert t_short.provider == "gitlab" and t_short.host == "gitlab.com" and t_short.project_path == "org/app"

    # --provider on explicit local path fails with exit 2
    with pytest.raises(CliError) as exc_prov:
        rollback.parse_repo_target("./org/app", provider="github")
    assert exc_prov.value.status == 2

    # --checkout on remote URL fails with exit 2
    with pytest.raises(CliError) as exc_co:
        rollback.plan_rollback("v1.0.0", repo="https://github.com/org/app", checkout=True)
    assert exc_co.value.status == 2


def test_argument_injection_rejected(tmp_path: Path):
    local, _, _, _ = _make_repo_with_origin(tmp_path)
    for kwargs in (
        {"ref": "-v", "repo": str(local)},
        {"ref": "v1.0.0", "repo": str(local), "branch": "-D"},
        {"ref": "v1.0.0", "repo": str(local), "remote": "--upload-pack=id"},
    ):
        with pytest.raises(CliError) as exc:
            rollback.plan_rollback(**kwargs)  # type: ignore[arg-type]
        assert exc.value.status == 2


def test_local_rollback_checked_out_in_head_and_other_worktree(tmp_path: Path):
    local, _, sha1, _ = _make_repo_with_origin(tmp_path)
    # Create hotfix/rollback in a second worktree
    wt2 = tmp_path / "wt-rollback"
    _git(local, "worktree", "add", "-b", "hotfix/rollback", str(wt2), sha1)

    # Checked out in another worktree -> fails in plan_rollback (even with --checkout and --dry-run)
    with pytest.raises(CliError) as exc_other:
        rollback.plan_rollback("v1.0.0", repo=str(local), checkout=True, dry_run=True)
    assert "another worktree" in str(exc_other.value).lower()

    _git(local, "worktree", "remove", "--force", str(wt2))
    _git(local, "checkout", "hotfix/rollback")

    # Checked out as HEAD without --checkout -> fails upfront in plan_rollback (including --dry-run)
    with pytest.raises(CliError) as exc_head:
        rollback.plan_rollback("v1.0.0", repo=str(local), checkout=False, dry_run=True)
    assert "currently checked out" in str(exc_head.value).lower()

    # UTC timestamp format on local refs
    tags = rollback.list_rollback_refs(str(local), kind="tags", limit=5)
    assert tags and str(tags[0]["date"]).endswith("Z")


def test_remote_404_classification_and_branch_encoding(monkeypatch):
    # Nonexistent ref -> exit 2 (usage), not exit 1
    def fake_404(name: str, *args: str, **kwargs):
        raise CliError("gh failed: HTTP 404 Not Found", "error", "", 1)

    monkeypatch.setattr(rollback, "_run_cmd", fake_404)
    with pytest.raises(CliError) as exc_ref:
        rollback.plan_rollback("v9.9.9", repo="https://github.com/ynsr/demo")
    assert exc_ref.value.status == 2 and exc_ref.value.code == "usage"

    # Error containing '40412' (not HTTP 404) must NOT be swallowed by allow_404
    def fake_500_with_404_digits(name: str, *args: str, **kwargs):
        raise CliError("gh failed: HTTP 500 error id 40412", "error", "", 1)

    monkeypatch.setattr(rollback, "_run_cmd", fake_500_with_404_digits)
    with pytest.raises(CliError) as exc_500:
        rollback.get_rollback_status("https://github.com/ynsr/demo")
    assert exc_500.value.status == 1

    # Branch with '+' is URL-encoded in GitHub git/ref path, and repo existence is verified on 404
    seen: list[str] = []

    def fake_status_gh(name: str, *args: str, **kwargs):
        endpoint = args[1]
        seen.append(endpoint)
        if endpoint == "repos/ynsr/demo/git/ref/heads/hotfix/rollback%2B1":
            raise CliError("gh failed: HTTP 404 Not Found", "error", "", 1)
        if endpoint == "repos/ynsr/demo":
            return json.dumps({"full_name": "ynsr/demo"})
        raise AssertionError(f"unexpected: {args}")

    monkeypatch.setattr(rollback, "_run_cmd", fake_status_gh)
    st = rollback.get_rollback_status("https://github.com/ynsr/demo", branch="hotfix/rollback+1")
    assert st["exists_remote"] is False
    assert "repos/ynsr/demo" in seen


def test_gitlab_force_delete_then_post_failure_recovers_with_exit_4(monkeypatch):
    post_attempts: list[tuple[str, ...]] = []

    def fake_glab(name: str, *args: str, **kwargs):
        joined = " ".join(args)
        if "/repository/commits/v1.0.0" in joined:
            return json.dumps({"id": "1111111111111111111111111111111111111111", "title": "v1"})
        if "/repository/branches/hotfix%2Frollback" in joined:
            if "DELETE" in args:
                return ""
            return json.dumps(
                {
                    "name": "hotfix/rollback",
                    "protected": False,
                    "commit": {"id": "2222222222222222222222222222222222222222", "title": "old"},
                }
            )
        if "/repository/branches" in joined and "POST" in args:
            post_attempts.append(args)
            if f"ref={'1111111111111111111111111111111111111111'}" in args:
                raise CliError("glab failed: HTTP 500 Internal Server Error", "error", "", 1)
            return json.dumps({"name": "hotfix/rollback"})
        raise AssertionError(f"unexpected glab call: {args}")

    monkeypatch.setattr(rollback, "_run_cmd", fake_glab)
    t, r, s, a = rollback.plan_rollback("v1.0.0", repo="https://gitlab.com/group/app", force=True)
    with pytest.raises(CliError) as exc:
        rollback.execute_rollback(t, r, s, a, force=True)
    assert exc.value.status == 4 and exc.value.code == "partial"
    assert "restored previous branch" in str(exc.value)
    assert "2222222222222222222222222222222222222222" in exc.value.hint
    assert len(post_attempts) == 2


# ── CI skip detection & explicit trigger ─────────────────────────────────


def test_detect_skip_ci_directives():
    # GitLab
    assert rollback.detect_skip_ci("chore: release [skip ci]", "gitlab") == "[skip ci]"
    assert rollback.detect_skip_ci("title\n\nbody [CI SKIP]", "gitlab") == "[CI SKIP]"
    assert rollback.detect_skip_ci("chore: [no ci]", "gitlab") is None
    assert rollback.detect_skip_ci("title\n\nskip-checks: true", "gitlab") is None

    # GitHub
    for msg, expected in (
        ("fix [skip ci]", "[skip ci]"),
        ("fix [ci skip]", "[ci skip]"),
        ("fix [NO CI]", "[NO CI]"),
        ("fix [skip actions]", "[skip actions]"),
        ("fix [actions skip]", "[actions skip]"),
        ("fix\n\nskip-checks: true", "skip-checks: true"),
        ("fix\n\nskip-checks:true", "skip-checks:true"),
        ("fix\n\nSkip-Checks: True  ", "Skip-Checks: True"),
    ):
        assert rollback.detect_skip_ci(msg, "github") == expected

    assert rollback.detect_skip_ci("normal release commit", "github") is None
    assert rollback.detect_skip_ci("mention skip-checks: true in middle of line", "github") is None


def test_local_full_message_and_same_sha_ci_trigger(tmp_path: Path, monkeypatch):
    local, bare, sha1, _ = _make_repo_with_origin(tmp_path)
    (local / "app.txt").write_text("v3\n", encoding="utf-8")
    _git(local, "add", "app.txt")
    _git(local, "commit", "-q", "-m", "release v3.0.0", "-m", "details\n\n[skip ci]")
    sha3 = _git(local, "rev-parse", "HEAD")

    # Full message fetched locally including body
    plan = rollback.plan_rollback_full(sha3, repo=str(local), fetch=False)
    assert "[skip ci]" in plan.resolved.message
    assert plan.ci_plan.should_trigger is True
    assert plan.ci_plan.reason == "[skip ci]"
    # Bare local path remote cannot be resolved -> execute pushes branch and returns partial
    res = rollback.execute_rollback(
        plan.target, plan.resolved, plan.state, plan.actions, ci_plan=plan.ci_plan
    )
    assert res["status"] == "partial"
    assert res["branch_pushed"] is True
    assert _git(bare, "rev-parse", "refs/heads/hotfix/rollback") == sha3

    # --ci never skips triggering and succeeds
    plan_never = rollback.plan_rollback_full(sha3, repo=str(local), force=True, fetch=False, ci_mode="never")
    assert plan_never.ci_plan.should_trigger is False
    res_never = rollback.execute_rollback(
        plan_never.target,
        plan_never.resolved,
        plan_never.state,
        plan_never.actions,
        force=True,
        ci_plan=plan_never.ci_plan,
    )
    assert res_never["status"] == "pushed"

    # Same-SHA forced rollback triggers CI under auto (even without [skip ci])
    p1 = rollback.plan_rollback_full(sha1, repo=str(local), force=True, fetch=False)
    rollback.execute_rollback(p1.target, p1.resolved, p1.state, p1.actions, force=True, ci_plan=p1.ci_plan)
    p_same = rollback.plan_rollback_full(sha1, repo=str(local), force=True, fetch=False, ci_mode="auto")
    assert p_same.ci_plan.should_trigger is True
    assert p_same.ci_plan.reason == "same_sha"

    # --ci always triggers even on normal commit
    p_always = rollback.plan_rollback_full(sha1, repo=str(local), branch="hotfix/other", fetch=False, ci_mode="always")
    assert p_always.ci_plan.should_trigger is True
    assert p_always.ci_plan.reason == "always"

    # Local repo with GitLab remote URL triggers glab api POST /pipeline
    monkeypatch.setattr(rollback.GitRepo, "remote_url", lambda self, r="origin": "https://gitlab.com/team/app.git")
    glab_calls: list[tuple[str, ...]] = []

    def fake_glab(name: str, *args: str, **kwargs):
        glab_calls.append(args)
        return json.dumps({"id": 99, "status": "created", "web_url": "https://gitlab.com/team/app/-/pipelines/99"})

    monkeypatch.setattr(rollback, "_run_cmd", fake_glab)
    p_local_gl = rollback.plan_rollback_full(sha3, repo=str(local), force=True, fetch=False)
    assert any("/pipeline" in a for a in p_local_gl.actions)
    res_gl = rollback.execute_rollback(
        p_local_gl.target,
        p_local_gl.resolved,
        p_local_gl.state,
        p_local_gl.actions,
        force=True,
        ci_plan=p_local_gl.ci_plan,
    )
    assert res_gl["status"] == "pushed"
    assert res_gl["ci_triggered"] is True
    assert res_gl["ci"]["pipeline_id"] == 99  # type: ignore[index]
    assert len(glab_calls) == 1


def test_gitlab_ci_trigger_success_and_400_partial(monkeypatch):
    def make_fake(pipeline_status: int):
        def fake_glab(name: str, *args: str, **kwargs):
            joined = " ".join(args)
            if "/repository/commits/v1.0.0" in joined:
                return json.dumps(
                    {
                        "id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "title": "release v1.0.0",
                        "message": "release v1.0.0\n\n[skip ci]",
                        "author_name": "Dev",
                        "committed_date": "2026-12-01T10:00:00Z",
                    }
                )
            if "/repository/branches/hotfix%2Frollback" in joined:
                raise CliError("glab failed: HTTP 404 Not Found", "error", "", 1)
            if "/repository/branches" in joined and "POST" in args:
                return json.dumps({"name": "hotfix/rollback"})
            if "/pipeline" in joined and "POST" in args:
                if pipeline_status == 400:
                    raise CliError("glab failed: HTTP 400 Bad Request", "error", "", 1)
                return json.dumps({"id": 42, "status": "pending", "web_url": "https://gitlab.com/g/a/-/pipelines/42"})
            raise AssertionError(f"unexpected glab call: {args}")

        return fake_glab

    # --workflow rejected on GitLab
    monkeypatch.setattr(rollback, "_run_cmd", make_fake(201))
    with pytest.raises(CliError) as exc_wf:
        rollback.plan_rollback_full("v1.0.0", repo="https://gitlab.com/g/a", workflows=["ci.yml"])
    assert exc_wf.value.status == 2

    # Success
    plan = rollback.plan_rollback_full("v1.0.0", repo="https://gitlab.com/g/a")
    assert plan.ci_plan.reason == "[skip ci]"
    res = rollback.execute_rollback(plan.target, plan.resolved, plan.state, plan.actions, ci_plan=plan.ci_plan)
    assert res["status"] == "pushed"
    assert res["ci_triggered"] is True
    assert res["ci"]["web_url"] == "https://gitlab.com/g/a/-/pipelines/42"  # type: ignore[index]

    # HTTP 400 partial failure
    monkeypatch.setattr(rollback, "_run_cmd", make_fake(400))
    res400 = rollback.execute_rollback(plan.target, plan.resolved, plan.state, plan.actions, ci_plan=plan.ci_plan)
    assert res400["status"] == "partial"
    assert res400["branch_pushed"] is True
    assert "CI_PIPELINE_SOURCE" in str(res400["ci_hint"])


def test_github_workflow_dispatch_autodiscovery_and_422(monkeypatch):
    import base64

    def b64(text: str) -> str:
        return base64.b64encode(text.encode("utf-8")).decode("ascii")

    dispatched: list[str] = []

    def fake_gh(name: str, *args: str, **kwargs):
        endpoint = args[1]
        if endpoint.startswith("repos/org/app/commits/v1.0.0"):
            return json.dumps(
                {
                    "sha": "1111111111111111111111111111111111111111",
                    "commit": {
                        "message": "release v1.0.0\n\nskip-checks: true",
                        "author": {"name": "Dev"},
                        "committer": {"date": "2026-12-01T10:00:00Z"},
                    },
                }
            )
        if endpoint == "repos/org/app/git/ref/heads/hotfix/rollback":
            raise CliError("gh failed: HTTP 404 Not Found", "error", "", 1)
        if endpoint == "repos/org/app/git/refs":
            return json.dumps({"ref": "refs/heads/hotfix/rollback"})
        if endpoint.startswith("repos/org/app/actions/workflows?"):
            return json.dumps(
                {
                    "workflows": [
                        {"id": 1, "state": "active", "path": ".github/workflows/deploy.yml"},
                        {"id": 2, "state": "active", "path": ".github/workflows/push-only.yml"},
                        {"id": 3, "state": "active", "path": ".github/workflows/commented.yml"},
                        {"id": 4, "state": "disabled_manually", "path": ".github/workflows/old.yml"},
                    ]
                }
            )
        if endpoint.startswith("repos/org/app/contents/.github/workflows/deploy.yml"):
            return json.dumps({"encoding": "base64", "content": b64("on:\n  push:\n  workflow_dispatch:\n")})
        if endpoint.startswith("repos/org/app/contents/.github/workflows/push-only.yml"):
            return json.dumps({"encoding": "base64", "content": b64("on: [push, pull_request]\n")})
        if endpoint.startswith("repos/org/app/contents/.github/workflows/commented.yml"):
            return json.dumps({"encoding": "base64", "content": b64("on:\n  push:\n  # workflow_dispatch:\n")})
        if endpoint.endswith("/dispatches") and "POST" in args:
            if "broken.yml" in endpoint:
                raise CliError("gh failed: HTTP 422 Unprocessable Entity", "error", "", 1)
            dispatched.append(endpoint)
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(rollback, "_run_cmd", fake_gh)
    plan = rollback.plan_rollback_full("v1.0.0", repo="https://github.com/org/app")
    assert plan.ci_plan.reason == "skip-checks: true"
    assert plan.ci_plan.workflows == ("deploy.yml",)

    res = rollback.execute_rollback(plan.target, plan.resolved, plan.state, plan.actions, ci_plan=plan.ci_plan)
    assert res["status"] == "pushed"
    assert res["ci_triggered"] is True
    assert res["ci"]["dispatched"] == ["deploy.yml"]  # type: ignore[index]
    assert len(dispatched) == 1

    # Explicit --workflow with HTTP 422 -> partial
    dispatched.clear()
    plan_exp = rollback.plan_rollback_full(
        "v1.0.0", repo="https://github.com/org/app", workflows=["deploy.yml", "broken.yml"]
    )
    res_exp = rollback.execute_rollback(
        plan_exp.target, plan_exp.resolved, plan_exp.state, plan_exp.actions, ci_plan=plan_exp.ci_plan
    )
    assert res_exp["status"] == "partial"
    assert res_exp["branch_pushed"] is True
    assert "422" in str(res_exp["ci_hint"])
    assert "gh workflow run broken.yml" in str(res_exp["ci_hint"])


def test_list_rollback_refs_skip_ci_flag(tmp_path: Path, monkeypatch):
    local, _, _, _ = _make_repo_with_origin(tmp_path)
    (local / "app.txt").write_text("v3\n", encoding="utf-8")
    _git(local, "add", "app.txt")
    _git(local, "commit", "-q", "-m", "release v3.0.0", "-m", "notes\n\n[skip ci]")
    _git(local, "tag", "-a", "v3.0.0", "-m", "annotated tag without marker")

    tags = {t["ref"]: t for t in rollback.list_rollback_refs(str(local), kind="tags", limit=10)}
    assert tags["v3.0.0"]["skip_ci"] is True
    assert tags["v1.0.0"]["skip_ci"] is False

    commits = rollback.list_rollback_refs(str(local), kind="commits", limit=10)
    assert commits[0]["skip_ci"] is True
    assert commits[1]["skip_ci"] is False

    # GitHub commits
    def fake_gh(name: str, *args: str, **kwargs):
        return json.dumps(
            [
                {
                    "sha": "111111111111",
                    "commit": {"message": "fix\n\nskip-checks: true", "committer": {}, "author": {}},
                },
                {"sha": "222222222222", "commit": {"message": "normal", "committer": {}, "author": {}}},
            ]
        )

    monkeypatch.setattr(rollback, "_run_cmd", fake_gh)
    gh_commits = rollback.list_rollback_refs("https://github.com/org/app", kind="commits", limit=5)
    assert [c["skip_ci"] for c in gh_commits] == [True, False]

    # GitLab tags
    def fake_glab(name: str, *args: str, **kwargs):
        return json.dumps(
            [
                {"name": "v2", "commit": {"id": "aaaa", "title": "v2", "message": "v2\n\n[ci skip]"}},
                {"name": "v1", "commit": {"id": "bbbb", "title": "v1", "message": "v1 [no ci]"}},
            ]
        )

    monkeypatch.setattr(rollback, "_run_cmd", fake_glab)
    gl_tags = rollback.list_rollback_refs("https://gitlab.com/g/a", kind="tags", limit=5)
    assert [t["skip_ci"] for t in gl_tags] == [True, False]


def test_yaml_has_workflow_dispatch_formats_and_false_positives():
    # Positive cases: mapping, block list, zero-indent block list, inline, flow list, quoted "on":/'on':
    for yaml_text in (
        "on:\n  push:\n  workflow_dispatch:\n",
        "on:\n  - push\n  - workflow_dispatch\n",
        "on:\n- push\n- workflow_dispatch\n",
        "on: workflow_dispatch\n",
        '"on": workflow_dispatch\n',
        "'on': [push, workflow_dispatch]\n",
        '"on": ["push", "workflow_dispatch"]\n',
        "on: {push: {}, workflow_dispatch: {}}\n",
        "'on':\n  'workflow_dispatch':\n",
    ):
        assert rollback._yaml_has_workflow_dispatch(yaml_text) is True, yaml_text

    # Negative cases: commented out, push-only, or appearing inside jobs:/run:
    for yaml_text in (
        "on:\n  push:\n  # workflow_dispatch:\n",
        "on: [push] # workflow_dispatch\n",
        "on:\n  push:\njobs:\n  workflow_dispatch:\n    runs-on: ubuntu-latest\n",
        "on: push\njobs:\n  build:\n    steps:\n      - run: |\n          workflow_dispatch:\n",
    ):
        assert rollback._yaml_has_workflow_dispatch(yaml_text) is False, yaml_text


def test_workflow_validation_normalization_and_ghe_hint(monkeypatch):
    # Empty or invalid --workflow rejected with usage error (exit 2)
    for bad in ("", "   ", "-flag.yml", "dir/deploy.yml", "deploy yml"):
        with pytest.raises(CliError) as exc:
            rollback._normalize_workflow_name(bad)
        assert exc.value.status == 2

    # .github/workflows/ prefix stripped cleanly
    assert rollback._normalize_workflow_name(".github/workflows/deploy.yml") == "deploy.yml"
    assert rollback._normalize_workflow_name("123456") == "123456"

    # Self-hosted GitHub Enterprise hint includes host in --repo and deduplicates workflows
    def fake_ghe(name: str, *args: str, **kwargs):
        endpoint = args[args.index("api") + 3] if "--hostname" in args else args[1]
        if endpoint.startswith("repos/org/app/commits/v1.0.0"):
            return json.dumps(
                {
                    "sha": "1111111111111111111111111111111111111111",
                    "commit": {
                        "message": "release [skip ci]",
                        "author": {"name": "Dev"},
                        "committer": {"date": "2026-12-01T10:00:00Z"},
                    },
                }
            )
        if endpoint == "repos/org/app/git/ref/heads/hotfix/rollback":
            raise CliError("gh failed: HTTP 404 Not Found", "error", "", 1)
        if endpoint == "repos/org/app/git/refs":
            return json.dumps({"ref": "refs/heads/hotfix/rollback"})
        if endpoint.endswith("/dispatches"):
            raise CliError("gh failed: HTTP 422 Unprocessable Entity", "error", "", 1)
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(rollback, "_run_cmd", fake_ghe)
    plan = rollback.plan_rollback_full(
        "v1.0.0",
        repo="https://ghe.example.com/org/app",
        provider="github",
        workflows=[".github/workflows/deploy.yml", "deploy.yml"],
    )
    assert plan.ci_plan.workflows == ("deploy.yml",)
    res = rollback.execute_rollback(plan.target, plan.resolved, plan.state, plan.actions, ci_plan=plan.ci_plan)
    assert res["status"] == "partial"
    assert "--repo ghe.example.com/org/app" in str(res["ci_hint"])
