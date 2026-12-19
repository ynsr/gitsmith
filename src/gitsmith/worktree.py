"""Worktree creation, finishing, removal, and branch naming."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .git_utils import (
    GitRepo,
    _parse_issue_id,
    _run_cmd,
    _run_git,
    detect_host_cli,
    validate_branch_name,
)
from .link_utils import (
    detect_tool_from_link,
    extract_issue_id,
    fetch_issue_title,
    parse_title_to_branch_components,
)
from .output import CliError

_INVALID_BRANCH_CHARS = re.compile(r"[^a-zA-Z0-9._/-]")
_COLLAPSE_DASHES = re.compile(r"-{2,}")


def _sanitize_branch_part(part: str) -> str:
    sanitized = _INVALID_BRANCH_CHARS.sub("-", part)
    sanitized = _COLLAPSE_DASHES.sub("-", sanitized)
    sanitized = sanitized.strip(".-")
    return sanitized or "unnamed"


def build_branch_name(
    branch: str | None = None,
    type_: str | None = None,
    issue: str | None = None,
    slug: str | None = None,
) -> str:
    """Build a branch name from components, or return the explicit name."""
    if branch:
        return branch
    parts: list[str] = []
    if type_:
        parts.append(_sanitize_branch_part(type_))
    if issue:
        parts.append(_sanitize_branch_part(issue))
    suffix = _sanitize_branch_part(slug) if slug else ""
    if suffix:
        joined = "/".join(parts) if parts else ""
        return f"{joined}--{suffix}" if joined else suffix
    return "/".join(parts)


def resolve_worktree_dir(repo: GitRepo, branch: str, ephemeral: bool = False) -> Path:
    """Return the worktree directory for a branch."""
    if ephemeral:
        safe_prefix = branch.replace("/", "-").replace("\\", "-")
        return Path(tempfile.mkdtemp(prefix=f"wt-{safe_prefix}-"))
    return Path.home() / "dev" / "worktrees" / repo.name / branch


def start_task(
    repo_path: str | Path | None = None,
    *,
    branch: str | None = None,
    type_: str | None = None,
    issue: str | None = None,
    slug: str | None = None,
    link: str | None = None,
    base: str | None = None,
    ephemeral: bool = False,
    resume: str | None = None,
    on_dirty: str | None = None,
    force: bool = False,
) -> dict:
    """Create or resume a worktree for a task."""
    repo = GitRepo(repo_path)
    _ = repo.root

    if resume:
        branch_name = validate_branch_name(resume)
        wt_path = resolve_worktree_dir(repo, branch_name, ephemeral)
        existing = repo.worktree_path_for_branch(branch_name)
        if existing:
            return {
                "worktree_path": Path(existing),
                "branch": branch_name,
                "base": base or "",
                "action": "resumed",
            }
        repo.fetch(f"{branch_name}:{branch_name}")
        if not repo.branch_exists(branch_name):
            raise CliError(
                f"branch '{branch_name}' not found locally or on origin — cannot resume",
                "error",
                "check the branch name or run `gitsmith wt list`",
                1,
            )
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        _run_git(repo.root, "worktree", "add", "--", str(wt_path), branch_name)
        return {
            "worktree_path": wt_path,
            "branch": branch_name,
            "base": base or "",
            "action": "recreated",
        }

    if link:
        tool = detect_tool_from_link(link)
        issue_id = extract_issue_id(link, tool)
        title = fetch_issue_title(link, tool)
        if not title:
            raise CliError(f"failed to fetch issue title from: {link}", "error", "", 1)
        parsed = parse_title_to_branch_components(title, issue_id)
        type_ = type_ or parsed["type_"]
        issue = issue or parsed["issue"]
        slug = slug or parsed["slug"]

    branch_name = build_branch_name(branch, type_, issue, slug)
    if not branch_name:
        raise CliError(
            "missing branch specification",
            "usage",
            "provide --branch, --type/--issue/--slug, --link, or --resume",
            2,
        )
    branch_name = validate_branch_name(branch_name)

    if not base:
        detected = repo.default_branch()
        if not detected:
            raise CliError(
                "could not detect default branch",
                "usage",
                "supply --base <branch> explicitly",
                2,
            )
        base = detected
    base = validate_branch_name(base)

    if repo.branch_exists(branch_name):
        if force:
            active_wt = repo.worktree_path_for_branch(branch_name)
            if active_wt:
                raise CliError(
                    f"branch '{branch_name}' is currently checked out at {active_wt}",
                    "error",
                    f"use --resume {branch_name} or clean up the worktree first",
                    1,
                )
            _run_git(repo.root, "branch", "-D", "--", branch_name)
        else:
            raise CliError(
                f"branch '{branch_name}' already exists locally",
                "error",
                f"use --resume {branch_name} or --force to re-create",
                1,
            )

    _handle_dirty_base(repo, base, on_dirty)
    repo.fetch(base)

    wt_path = resolve_worktree_dir(repo, branch_name, ephemeral)
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _run_git(repo.root, "worktree", "add", "-b", branch_name, "--", str(wt_path), f"origin/{base}")
    except CliError:
        if wt_path.exists() and not any(wt_path.iterdir()):
            wt_path.rmdir()
        raise

    _run_git(wt_path, "config", f"branch.{branch_name}.remote", "origin")
    _run_git(wt_path, "config", f"branch.{branch_name}.merge", f"refs/heads/{branch_name}")

    return {
        "worktree_path": wt_path,
        "branch": branch_name,
        "base": base,
        "action": "created",
    }


def cleanup_task(
    repo_path: str | Path | None = None,
    *,
    branch: str,
    force: bool = False,
    delete_branch: bool = False,
    dry_run: bool = False,
    confirm: bool | Callable[[str], bool] | None = None,
) -> dict:
    """Remove a worktree and optionally delete its branch."""
    branch = validate_branch_name(branch)
    repo = GitRepo(repo_path)
    _ = repo.root
    actions: list[str] = []
    wt_path_str = repo.worktree_path_for_branch(branch)

    if dry_run:
        if wt_path_str:
            actions.append(f"would remove worktree {wt_path_str}")
        else:
            stale = resolve_worktree_dir(repo, branch)
            if stale.exists():
                actions.append(f"would remove stale directory {stale}")
        if delete_branch:
            actions.append(f"would delete local branch {branch}")
            actions.append(f"would delete remote branch origin/{branch}")
        return {"worktree_path": wt_path_str, "branch": branch, "actions": actions, "dry_run": True}

    if wt_path_str:
        if not force:
            state = _check_pr_state(repo.root, branch)
            if state and state not in ("MERGED", "CLOSED", "closed", "merged"):
                if confirm is True:
                    pass
                elif callable(confirm):
                    if not confirm(f"PR/MR for '{branch}' is {state} — remove the worktree anyway?"):
                        raise CliError("aborted — worktree not removed", "aborted", "", 1)
                else:
                    raise CliError(
                        f"PR/MR for '{branch}' is {state}",
                        "error",
                        "pass --force or --yes to remove anyway",
                        1,
                    )

        try:
            _run_git(repo.root, "worktree", "remove", wt_path_str)
        except CliError:
            _run_git(repo.root, "worktree", "remove", "--force", wt_path_str)
        actions.append(f"removed worktree {wt_path_str}")
    else:
        stale = resolve_worktree_dir(repo, branch)
        if stale.exists():
            if not force:
                raise CliError(
                    f"stale worktree directory exists at {stale} with no git worktree record",
                    "error",
                    "pass --force to remove it",
                    1,
                )
            shutil.rmtree(stale)
            actions.append(f"removed stale directory {stale}")

    if delete_branch:
        try:
            _run_git(repo.root, "branch", "-D", "--", branch)
            actions.append(f"deleted local branch {branch}")
        except CliError:
            pass
        try:
            _run_git(repo.root, "push", "origin", "--delete", "--", branch)
            actions.append(f"deleted remote branch origin/{branch}")
        except CliError:
            pass

    return {"worktree_path": wt_path_str, "branch": branch, "actions": actions, "dry_run": False}


def finish_task(
    worktree_path: str | Path,
    *,
    base: str | None = None,
    title: str | None = None,
    skip_tests: bool = False,
) -> dict:
    """Run tests (if any), push branch, and create a draft PR/MR."""
    wt = Path(worktree_path).resolve()
    repo = GitRepo(wt)
    _ = repo.root

    branch = repo.current_branch()
    if not base:
        detected = repo.default_branch()
        if not detected:
            raise CliError("could not detect default branch", "usage", "supply --base <branch> explicitly", 2)
        base = detected

    test_results = None if skip_tests else _run_tests(wt)
    _run_git(wt, "push", "-u", "--", "origin", branch)

    cli = detect_host_cli(repo.root)
    issue_id = _parse_issue_id(branch)
    pr_title = title or _title_from_branch(branch)
    body = f"Automated PR for branch `{branch}`."
    if issue_id:
        body += f"\n\nCloses #{issue_id}"

    pr_url: str | None = None
    if cli == "gh":
        out = _run_cmd(
            "gh",
            "pr",
            "create",
            "--base",
            base,
            "--head",
            branch,
            "--title",
            pr_title,
            "--body",
            body,
            "--draft",
            cwd=repo.root,
            timeout=60,
        )
        if out:
            urls = re.findall(r"https://[^\s]+", out)
            pr_url = urls[-1] if urls else "created"
    elif cli == "glab":
        out = _run_cmd(
            "glab",
            "mr",
            "create",
            "--target-branch",
            base,
            "--source-branch",
            branch,
            "--title",
            pr_title,
            "--description",
            body,
            "--draft",
            cwd=repo.root,
            timeout=60,
        )
        if out:
            urls = re.findall(r"https://[^\s]+", out)
            pr_url = urls[-1] if urls else "created"
    else:
        pr_url = "none"

    return {
        "branch": branch,
        "pushed": True,
        "pr_url": pr_url or "none",
        "tests_ran": test_results,
    }


def _handle_dirty_base(repo: GitRepo, base: str, on_dirty: str | None) -> None:
    wt_path = repo.worktree_path_for_branch(base)
    if not wt_path or not repo.is_dirty(wt_path):
        return
    if on_dirty is None:
        raise CliError(
            f"'{base}' is checked out at {wt_path} with uncommitted changes",
            "usage",
            "pass --on-dirty <stash|commit|push|ignore> to handle it automatically",
            2,
        )
    if on_dirty == "stash":
        repo.stash(wt_path)
    elif on_dirty == "commit":
        repo.commit_worktree(wt_path)
    elif on_dirty == "push":
        repo.commit_worktree(wt_path, push=True)
    elif on_dirty == "ignore":
        pass
    else:
        raise CliError(f"unknown --on-dirty choice: {on_dirty}", "usage", "valid: stash|commit|push|ignore", 2)


def _check_pr_state(repo_root: Path, branch: str) -> str | None:
    cli = detect_host_cli(repo_root)
    if cli == "gh":
        out = _run_cmd(
            "gh", "pr", "view", branch, "--json", "state", "-q", ".state", cwd=repo_root, check=False, timeout=30
        )
        return out.strip() if out else None
    if cli == "glab":
        out = _run_cmd("glab", "mr", "view", branch, "-F", "json", cwd=repo_root, check=False, timeout=30)
        if out:
            m = re.search(r'"state"\s*:\s*"([^"]+)"', out)
            return m.group(1) if m else None
    return None


def _run_tests(worktree_path: Path) -> dict | None:
    has = {p.name: True for p in worktree_path.iterdir()}
    if "pom.xml" in has:
        return _run_test_cmd(worktree_path, "mvn -q test", "maven")
    if has.get("build.gradle") or has.get("build.gradle.kts"):
        return _run_test_cmd(worktree_path, "./gradlew test", "gradle")
    if "go.mod" in has:
        return _run_test_cmd(worktree_path, "go test ./...", "go")
    if "Cargo.toml" in has:
        return _run_test_cmd(worktree_path, "cargo test", "cargo")
    if "pyproject.toml" in has or "setup.py" in has or "requirements.txt" in has:
        return _run_test_cmd(worktree_path, "pytest", "python")
    if "package.json" in has:
        return _run_test_cmd(worktree_path, "npm test", "node")
    return None


def _run_test_cmd(worktree_path: Path, cmd_str: str, runner: str) -> dict:
    try:
        result = subprocess.run(
            shlex.split(cmd_str),
            cwd=str(worktree_path),
            capture_output=True,
            text=True,
            timeout=600,
        )
    except FileNotFoundError:
        return {"runner": runner, "success": False, "error": f"command not found: {cmd_str.split()[0]}"}
    except subprocess.TimeoutExpired:
        return {"runner": runner, "success": False, "error": "timed out after 600s"}
    return {
        "runner": runner,
        "success": result.returncode == 0,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def _title_from_branch(branch: str) -> str:
    name = branch.split("/", 1)[-1] if "/" in branch else branch
    name = name.replace("-", " ").replace("_", " ")
    return " ".join(w.capitalize() for w in name.split())
