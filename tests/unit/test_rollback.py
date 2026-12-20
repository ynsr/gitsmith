"""Unit tests for gitsmith branchless rollback pipeline engine."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

from gitsmith import rollback as rb
from gitsmith.output import CliError


def _init_git_repo(
    tmp_path: Path,
    *,
    default_branch: str = "develop",
    release_branches: tuple[str, ...] = ("master",),
    remote_url: str = "https://gitlab.example.com/server/projectx.git",
    tags: tuple[str, ...] = ("v3.2.229",),
) -> Path:
    repo = tmp_path / "app"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", default_branch], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo, check=True)
    for tag in tags:
        subprocess.run(["git", "tag", tag], cwd=repo, check=True)
    for br in release_branches:
        if br != default_branch:
            subprocess.run(["git", "branch", br], cwd=repo, check=True)
    if remote_url:
        subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=repo, check=True)
    return repo


# ── URL / target parsing & provider detection ────────────────────────────


def test_parse_repo_target_urls_and_shorthand(tmp_path: Path, monkeypatch):
    gh = rb.parse_repo_target("https://github.com/org/app.git")
    assert gh.provider == "github" and gh.host == "github.com" and gh.project_path == "org/app"

    gl = rb.parse_repo_target("https://gitlab.com/group/sub/app/-/tree/master")
    assert gl.provider == "gitlab" and gl.host == "gitlab.com" and gl.project_path == "group/sub/app"

    ssh = rb.parse_repo_target("git@gitlab.company.io:server/projectx.git")
    assert ssh.provider == "gitlab" and ssh.host == "gitlab.company.io" and ssh.project_path == "server/projectx"

    # Self-hosted GitLab detected via glab config.yml
    cfg_dir = tmp_path / "glab-cli"
    cfg_dir.mkdir()
    (cfg_dir / "config.yml").write_text("hosts:\n  git.jibit.cloud:\n    api_protocol: https\n", encoding="utf-8")
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(cfg_dir))
    custom = rb.parse_repo_target("https://git.jibit.cloud/server/projectx.git")
    assert custom.provider == "gitlab" and custom.host == "git.jibit.cloud" and custom.project_path == "server/projectx"


def test_validate_var_name():
    assert rb.validate_var_name("ROLLBACK_VERSION") == "ROLLBACK_VERSION"
    with pytest.raises(CliError) as exc:
        rb.validate_var_name("bad-var")
    assert exc.value.status == 2


# ── Release branch auto-detection (default branch = develop!) ────────────


def test_detect_release_branch_local_with_develop_default(tmp_path: Path):
    repo_master = _init_git_repo(tmp_path / "m", default_branch="develop", release_branches=("master",))
    t = rb.parse_repo_target(str(repo_master))
    rt = rb._resolve_remote_target(t)
    assert rb.detect_release_branch(t, rt) == "master"

    repo_main = _init_git_repo(tmp_path / "n", default_branch="develop", release_branches=("main",))
    t2 = rb.parse_repo_target(str(repo_main))
    rt2 = rb._resolve_remote_target(t2)
    assert rb.detect_release_branch(t2, rt2) == "main"


def test_detect_release_branch_both_master_and_main_fails_exit_2(tmp_path: Path):
    repo = _init_git_repo(tmp_path, default_branch="develop", release_branches=("master", "main"))
    t = rb.parse_repo_target(str(repo))
    rt = rb._resolve_remote_target(t)
    with pytest.raises(CliError) as exc:
        rb.detect_release_branch(t, rt)
    assert exc.value.status == 2
    assert "--branch" in exc.value.hint
    # Explicit override succeeds
    assert rb.detect_release_branch(t, rt, branch="main") == "main"


def test_detect_release_branch_gitlab_api_skips_develop_default(monkeypatch):
    def fake_glab(target, endpoint, *extra, allow_404=False, input_text=None):
        if endpoint.endswith("/branches/master"):
            return {"name": "master"}
        if endpoint.endswith("/branches/main"):
            return None
        return {"default_branch": "develop"}

    monkeypatch.setattr(rb, "_glab_api_json", fake_glab)
    t = rb.parse_repo_target("https://gitlab.com/server/projectx")
    assert rb.detect_release_branch(t, t) == "master"


def test_detect_release_branch_neither_master_nor_main_with_develop_default_fails(monkeypatch):
    def fake_glab(target, endpoint, *extra, allow_404=False, input_text=None):
        if "/branches/" in endpoint:
            return None
        return {"default_branch": "develop"}

    monkeypatch.setattr(rb, "_glab_api_json", fake_glab)
    t = rb.parse_repo_target("https://gitlab.com/server/projectx")
    with pytest.raises(CliError) as exc:
        rb.detect_release_branch(t, t)
    assert exc.value.status == 2
    assert "--branch" in exc.value.hint


# ── GitLab pipeline planning & execution ─────────────────────────────────


def test_gitlab_plan_and_execute_uses_stdin_json(monkeypatch):
    calls: list[tuple[str, tuple[str, ...], str | None]] = []

    def fake_glab(target, endpoint, *extra, allow_404=False, input_text=None):
        calls.append((endpoint, extra, input_text))
        if endpoint.endswith("/branches/master"):
            return {"name": "master"}
        if endpoint.endswith("/branches/main"):
            return None
        if "/repository/commits/" in endpoint:
            return {
                "id": "abcdef1234567890",
                "title": "chore(release): v3.2.229 [skip ci]",
                "author_name": "ci",
                "committed_date": "2026-12-18T10:00:00Z",
            }
        if endpoint.endswith("/pipeline"):
            return {
                "id": 98765,
                "status": "created",
                "web_url": "https://gitlab.com/server/projectx/-/pipelines/98765",
            }
        return None

    monkeypatch.setattr(rb, "_glab_api_json", fake_glab)
    plan = rb.plan_rollback_pipeline("v3.2.229", repo="https://gitlab.com/server/projectx")
    assert plan.release_branch == "master"
    assert plan.payload == {
        "ref": "master",
        "variables": [{"key": "ROLLBACK_VERSION", "value": "v3.2.229"}],
    }
    assert "--input -" in plan.actions[0]

    dry = rb.execute_rollback_pipeline(plan, dry_run=True)
    assert dry["status"] == "dry_run" and dry["dry_run"] is True
    assert not any(ep.endswith("/pipeline") for ep, _, _ in calls)

    res = rb.execute_rollback_pipeline(plan, dry_run=False)
    assert res["status"] == "triggered"
    assert res["pipeline_id"] == 98765
    assert res["web_url"] == "https://gitlab.com/server/projectx/-/pipelines/98765"

    post_calls = [(ep, extra, body) for ep, extra, body in calls if ep.endswith("/pipeline")]
    assert len(post_calls) == 1
    ep, extra, body = post_calls[0]
    assert ep == "projects/server%2Fprojectx/pipeline"
    assert "--method" in extra and "POST" in extra
    assert "--input" in extra and "-" in extra
    assert "Content-Type: application/json" in extra
    assert json.loads(body or "") == {
        "ref": "master",
        "variables": [{"key": "ROLLBACK_VERSION", "value": "v3.2.229"}],
    }


def test_gitlab_raw_image_tag_passthrough(tmp_path: Path):
    repo = _init_git_repo(tmp_path, default_branch="develop", release_branches=("master",))
    # Without --raw, explicit Harbor tag fails with helpful --raw hint
    with pytest.raises(CliError) as exc:
        rb.plan_rollback_pipeline("3.2.229-4e05ccb4", repo=str(repo))
    assert exc.value.status == 2
    assert "--raw" in exc.value.hint

    # With --raw, passes straight through
    plan = rb.plan_rollback_pipeline("3.2.229-4e05ccb4", repo=str(repo), raw=True)
    assert plan.resolved.raw_passthrough is True
    assert plan.resolved.ref == "3.2.229-4e05ccb4"
    assert plan.payload == {
        "ref": "master",
        "variables": [{"key": "ROLLBACK_VERSION", "value": "3.2.229-4e05ccb4"}],
    }


def test_gitlab_rejects_workflow_flag(tmp_path: Path):
    repo = _init_git_repo(tmp_path)
    with pytest.raises(CliError) as exc:
        rb.plan_rollback_pipeline("v3.2.229", repo=str(repo), workflows=["deploy.yml"])
    assert exc.value.status == 2


# ── GitHub workflow_dispatch planning & execution ────────────────────────


def test_github_plan_auto_discovers_workflow_and_dispatches(monkeypatch):
    calls: list[tuple[str, tuple[str, ...], str | None]] = []
    wf_yaml = base64.b64encode(
        b"name: Rollback\non:\n  workflow_dispatch:\n    inputs:\n      ROLLBACK_VERSION:\n"
    ).decode()

    def fake_gh(target, endpoint, *extra, allow_404=False, input_text=None):
        calls.append((endpoint, extra, input_text))
        if endpoint.endswith("/branches/main"):
            return {"name": "main"}
        if endpoint.endswith("/branches/master"):
            return None
        if "/commits/" in endpoint:
            return {
                "sha": "1122334455667788",
                "commit": {
                    "message": "release v1.2.3",
                    "author": {"name": "bot"},
                    "committer": {"date": "2026-12-18Z"},
                },
            }
        if endpoint.endswith("/actions/workflows?per_page=100"):
            return {"workflows": [{"state": "active", "path": ".github/workflows/rollback.yml"}]}
        if "/contents/.github/workflows/rollback.yml" in endpoint:
            return {"encoding": "base64", "content": wf_yaml}
        if endpoint.endswith("/dispatches"):
            return None
        return None

    monkeypatch.setattr(rb, "_gh_api_json", fake_gh)
    plan = rb.plan_rollback_pipeline("v1.2.3", repo="https://github.com/org/app")
    assert plan.release_branch == "main"
    assert plan.workflows == ("rollback.yml",)
    assert plan.payload == {"ref": "main", "inputs": {"ROLLBACK_VERSION": "v1.2.3"}}

    res = rb.execute_rollback_pipeline(plan, dry_run=False)
    assert res["status"] == "triggered"
    assert res["dispatched"] == ["rollback.yml"]
    dispatch_calls = [(ep, body) for ep, _, body in calls if ep.endswith("/dispatches")]
    assert len(dispatch_calls) == 1
    assert json.loads(dispatch_calls[0][1] or "") == {"ref": "main", "inputs": {"ROLLBACK_VERSION": "v1.2.3"}}


# ── Rollback status inspection (API + Web UI) ────────────────────────────


def test_gitlab_status_includes_both_api_and_web_rollback_pipelines(monkeypatch):
    def fake_glab(target, endpoint, *extra, allow_404=False, input_text=None):
        if endpoint.endswith("/branches/master"):
            return {"name": "master"}
        if endpoint.endswith("/branches/main"):
            return None
        if "/pipelines?ref=master" in endpoint:
            # Must NOT filter by source=api so web UI rollbacks are also returned
            assert "source=" not in endpoint
            return [
                {
                    "id": 103,
                    "status": "success",
                    "source": "push",
                    "ref": "master",
                    "created_at": "2026-12-19T12:00:00Z",
                    "web_url": "u/103",
                },
                {
                    "id": 102,
                    "status": "running",
                    "source": "web",
                    "ref": "master",
                    "created_at": "2026-12-19T11:00:00Z",
                    "web_url": "u/102",
                },
                {
                    "id": 101,
                    "status": "success",
                    "source": "api",
                    "ref": "master",
                    "created_at": "2026-12-19T10:00:00Z",
                    "web_url": "u/101",
                },
            ]
        if endpoint.endswith("/pipelines/103/variables"):
            return []
        if endpoint.endswith("/pipelines/102/variables"):
            return [{"key": "ROLLBACK_VERSION", "value": "v3.2.229"}]
        if endpoint.endswith("/pipelines/101/variables"):
            return [{"key": "ROLLBACK_VERSION", "value": "v3.2.228"}]
        return None

    monkeypatch.setattr(rb, "_glab_api_json", fake_glab)
    rows = rb.get_rollback_status("https://gitlab.com/server/projectx", limit=5)
    assert len(rows) == 2
    assert rows[0]["pipeline_id"] == 102 and rows[0]["source"] == "web" and rows[0]["rollback_version"] == "v3.2.229"
    assert rows[1]["pipeline_id"] == 101 and rows[1]["source"] == "api" and rows[1]["rollback_version"] == "v3.2.228"


def test_list_rollback_refs_local_omits_skip_ci(tmp_path: Path):
    repo = _init_git_repo(tmp_path, tags=("v3.2.229",))
    rows = rb.list_rollback_refs(str(repo), kind="tags", limit=5)
    assert len(rows) == 1
    assert rows[0]["ref"] == "v3.2.229"
    assert "skip_ci" not in rows[0]


def test_api_args_always_pass_hostname():
    gl = rb.parse_repo_target("https://gitlab.com/org/app")
    assert rb._glab_api_args(gl, "projects/org%2Fapp/pipeline") == [
        "api",
        "--hostname",
        "gitlab.com",
        "projects/org%2Fapp/pipeline",
    ]
    assert rb._glab_env(gl) == {"GITLAB_HOST": "gitlab.com"}

    gh = rb.parse_repo_target("https://github.com/org/app")
    assert rb._gh_api_args(gh, "repos/org/app/actions/runs") == [
        "api",
        "--hostname",
        "github.com",
        "repos/org/app/actions/runs",
    ]


def test_github_status_uses_display_title_and_falls_back_to_name(monkeypatch):
    def fake_gh(target, endpoint, *extra, allow_404=False, input_text=None):
        if endpoint.endswith("/branches/main"):
            return {"name": "main"}
        if endpoint.endswith("/branches/master"):
            return None
        if "/actions/runs?" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "id": 501,
                        "status": "completed",
                        "conclusion": "success",
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "name": "Rollback",
                        "display_title": "Rollback v1.2.3",
                        "created_at": "2026-12-19T12:00:00+03:30",
                        "html_url": "https://github.com/org/app/actions/runs/501",
                    },
                    {
                        "id": 500,
                        "status": "in_progress",
                        "conclusion": None,
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "name": "Deploy",
                        "created_at": "2026-12-19T08:00:00Z",
                        "html_url": "https://github.com/org/app/actions/runs/500",
                    },
                ]
            }
        return None

    monkeypatch.setattr(rb, "_gh_api_json", fake_gh)
    rows = rb.get_rollback_status("https://github.com/org/app", limit=5)
    assert len(rows) == 2
    assert rows[0]["pipeline_id"] == 501
    assert rows[0]["rollback_version"] == "Rollback v1.2.3"
    assert rows[0]["created_at"] == "2026-12-19T08:30:00Z"
    assert rows[1]["status"] == "in_progress"
    assert rows[1]["rollback_version"] == "Deploy"


def test_github_multi_workflow_partial_failure_reports_dispatched(monkeypatch):
    def fake_gh(target, endpoint, *extra, allow_404=False, input_text=None):
        if endpoint.endswith("/branches/main"):
            return {"name": "main"}
        if endpoint.endswith("/branches/master"):
            return None
        if "/commits/" in endpoint:
            return {"sha": "11223344", "commit": {"message": "v1.0.0"}}
        if endpoint.endswith("/wf2.yml/dispatches"):
            raise CliError("gh failed: HTTP 422", "error", "", 1)
        return None

    monkeypatch.setattr(rb, "_gh_api_json", fake_gh)
    plan = rb.plan_rollback_pipeline("v1.0.0", repo="https://github.com/org/app", workflows=["wf1.yml", "wf2.yml"])
    with pytest.raises(CliError) as exc:
        rb.execute_rollback_pipeline(plan, dry_run=False)
    assert "wf1.yml" in str(exc.value)
    assert "wf2.yml" in str(exc.value)


def test_raw_invalid_tag_and_status_invalid_limit(tmp_path: Path):
    repo = _init_git_repo(tmp_path)
    with pytest.raises(CliError) as exc:
        rb.plan_rollback_pipeline("bad/tag!", repo=str(repo), raw=True)
    assert exc.value.status == 2

    with pytest.raises(CliError) as exc2:
        rb.get_rollback_status(str(repo), limit=0)
    assert exc2.value.status == 2


def test_gitlab_list_refs_normalizes_utc_timestamps(monkeypatch):
    def fake_glab(target, endpoint, *extra, allow_404=False, input_text=None):
        return [
            {
                "name": "v3.2.229",
                "commit": {
                    "id": "abcdef1234567890",
                    "committed_date": "2026-12-19T15:30:00+03:30",
                    "title": "release",
                },
            }
        ]

    monkeypatch.setattr(rb, "_glab_api_json", fake_glab)
    rows = rb.list_rollback_refs("https://gitlab.com/org/app", kind="tags", limit=5)
    assert rows[0]["date"] == "2026-12-19T12:00:00Z"


def test_detect_release_branch_rejects_dev_and_accepts_production_default(monkeypatch):
    default_holder = {"branch": "dev"}

    def fake_glab(target, endpoint, *extra, allow_404=False, input_text=None):
        if "/branches/" in endpoint:
            return None
        return {"default_branch": default_holder["branch"]}

    monkeypatch.setattr(rb, "_glab_api_json", fake_glab)
    t = rb.parse_repo_target("https://gitlab.com/server/projectx")
    with pytest.raises(CliError) as exc:
        rb.detect_release_branch(t, t)
    assert exc.value.status == 2

    default_holder["branch"] = "production"
    assert rb.detect_release_branch(t, t) == "production"
