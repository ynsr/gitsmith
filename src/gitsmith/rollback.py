"""Release rollback engine: create/update a rollback branch (default: hotfix/rollback)
at a target tag or commit SHA for either a local git repository or a remote GitHub/GitLab URL
(via `gh api` / `glab api` without cloning).
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse

from .git_utils import (
    GitRepo,
    _run_cmd,
    _run_git,
    validate_branch_name,
    validate_ref_name,
    validate_remote_name,
)
from .output import CliError

DEFAULT_ROLLBACK_BRANCH = "hotfix/rollback"
DEFAULT_REMOTE = "origin"

Provider = Literal["local", "github", "gitlab"]
RemoteProvider = Literal["github", "gitlab"]
CiMode = Literal["auto", "always", "never"]

_SSH_SCP_RE = re.compile(r"^[^@\s]+@(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*):(?P<path>.+)$")
_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_HTTP_404_RE = re.compile(
    r"\bHTTP\s+404\b|\b404\s+(?:Branch\s+|Project\s+)?Not\s+Found\b|\bBranch\s+Not\s+Found\b|\bNot\s+Found\s*\(HTTP\s+404\)",
    re.IGNORECASE,
)
_GITLAB_SKIP_CI_RE = re.compile(r"\[(skip ci|ci skip)\]", re.IGNORECASE)
_GITHUB_SKIP_CI_RE = re.compile(
    r"\[(skip ci|ci skip|no ci|skip actions|actions skip)\]",
    re.IGNORECASE,
)
_GITHUB_SKIP_CHECKS_RE = re.compile(r"(?mi)^skip-checks:\s*true\s*$")
_ON_KEY_RE = re.compile(r"^['\"]?on['\"]?\s*:(.*)$")
_WF_DISPATCH_INLINE_RE = re.compile(r"^['\"]?workflow_dispatch['\"]?$")
_WF_DISPATCH_FLOW_RE = re.compile(
    r"(?:^\[.*(?:\b|['\"])workflow_dispatch(?:\b|['\"]).*\]$|^\{.*(?:\b|['\"])workflow_dispatch(?:\b|['\"])\s*:.*\}$)"
)
_WF_DISPATCH_BLOCK_RE = re.compile(r"^(?:-\s*['\"]?workflow_dispatch['\"]?\s*$|['\"]?workflow_dispatch['\"]?\s*:)")


def _is_404_error(exc: CliError) -> bool:
    return bool(_HTTP_404_RE.search(str(exc)))


def _to_utc_iso(ts: str) -> str:
    """Normalize an ISO-8601 timestamp string to UTC (Z); return original on parse failure."""
    raw = ts.strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return raw
        return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


@dataclass(frozen=True)
class RepoTarget:
    """Normalized target repository (local path or remote GitHub/GitLab project)."""

    provider: Provider
    raw: str
    local_path: Path | None = None
    host: str = ""
    project_path: str = ""  # owner/repo or group/subgroup/repo

    @property
    def display(self) -> str:
        if self.provider == "local" and self.local_path is not None:
            return str(self.local_path)
        return f"{self.host}/{self.project_path}" if self.host else self.project_path


@dataclass(frozen=True)
class ResolvedCommit:
    """Commit metadata resolved from a tag, commit SHA, or branch ref."""

    ref: str
    sha: str
    subject: str = ""
    author: str = ""
    date: str = ""
    message: str = ""

    @property
    def short_sha(self) -> str:
        return self.sha[:12]


@dataclass(frozen=True)
class CiPlan:
    """Planned explicit CI trigger action after a rollback push/update."""

    mode: CiMode = "auto"
    should_trigger: bool = False
    reason: str | None = None
    remote_target: RepoTarget | None = None
    workflows: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    error: str = ""
    hint: str = ""


@dataclass(frozen=True)
class RollbackPlan:
    """Complete validated rollback plan including optional CI trigger plan."""

    target: RepoTarget
    resolved: ResolvedCommit
    state: BranchState
    actions: list[str]
    ci_plan: CiPlan = field(default_factory=CiPlan)


@dataclass(frozen=True)
class BranchState:
    """Existing state of the rollback branch on remote (and locally if local mode)."""

    branch: str
    exists_remote: bool
    remote_sha: str | None = None
    exists_local: bool = False
    local_sha: str | None = None
    protected: bool = False
    commit_subject: str = ""
    commit_date: str = ""
    branch_url: str = ""


def _configured_hosts(config_path: Path, section: str | None = None) -> set[str]:
    """Extract only top-level host keys from gh/glab YAML configs (never reads tokens)."""
    if not config_path.is_file():
        return set()
    try:
        lines = config_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return set()

    hosts: set[str] = set()
    if section is None:
        # gh hosts.yml: top-level keys like `github.com:`
        for line in lines:
            if line and not line.startswith((" ", "\t", "#")):
                key = line.split(":", 1)[0].strip().strip("'\"")
                if "." in key:
                    hosts.add(key.lower())
        return hosts

    # glab config.yml: keys under `hosts:` (supports arbitrary child indentation & inline comments)
    in_section = False
    section_indent: int | None = None
    for line in lines:
        expanded = line.replace("\t", "  ")
        stripped = expanded.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not expanded.startswith(" "):
            head = stripped.split("#", 1)[0].strip()
            in_section = head.rstrip(":") == section and head.endswith(":")
            section_indent = None
            continue
        if in_section:
            indent = len(expanded) - len(expanded.lstrip(" "))
            if section_indent is None:
                section_indent = indent
            if indent == section_indent and ":" in stripped:
                key_part = stripped.split("#", 1)[0].strip()
                key = key_part.split(":", 1)[0].strip().strip("'\"")
                if "." in key:
                    hosts.add(key.lower())
    return hosts


def detect_provider_for_host(host: str, explicit_provider: str | None = None) -> Literal["github", "gitlab"]:
    """Detect github vs gitlab for a remote hostname."""
    if explicit_provider:
        val = explicit_provider.strip().lower()
        if val in ("github", "gitlab"):
            return val  # type: ignore[return-value]
        raise CliError(f"unsupported provider: {explicit_provider}", "usage", "valid: github|gitlab", 2)

    lower = host.lower().strip()
    if lower == "github.com" or lower.endswith(".github.com"):
        return "github"
    if lower == "gitlab.com" or "gitlab" in lower:
        return "gitlab"

    cfg_root = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    glab_cfg_dir = Path(os.environ["GLAB_CONFIG_DIR"]) if os.environ.get("GLAB_CONFIG_DIR") else cfg_root / "glab-cli"
    gh_cfg_dir = Path(os.environ["GH_CONFIG_DIR"]) if os.environ.get("GH_CONFIG_DIR") else cfg_root / "gh"

    glab_hosts = _configured_hosts(glab_cfg_dir / "config.yml", section="hosts")
    if lower in glab_hosts:
        return "gitlab"
    gh_hosts = _configured_hosts(gh_cfg_dir / "hosts.yml", section=None)
    if lower in gh_hosts:
        return "github"

    raise CliError(
        f"cannot infer git host provider for '{host}'",
        "usage",
        "pass --provider github or --provider gitlab explicitly",
        2,
    )


def _strip_git_suffix(path: str) -> str:
    cleaned = path.strip().strip("/")
    # Strip GitLab /-/... marker anywhere (supports nested subgroups)
    if "/-/" in cleaned:
        cleaned = cleaned.split("/-/", 1)[0]
    # Strip GitHub web suffixes only after the first two segments (owner/repo/...)
    parts = cleaned.split("/")
    if len(parts) > 2 and parts[2] in ("tree", "commit", "releases", "tags", "blob"):
        cleaned = "/".join(parts[:2])
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.strip("/")


def parse_repo_target(repo: str | None = None, provider: str | None = None) -> RepoTarget:
    """Resolve `--repo` into a local path or a remote GitHub/GitLab target."""
    raw = (repo or ".").strip()

    # 1. Explicit URL (https://, http://, ssh://)
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").strip()
        project_path = _strip_git_suffix(parsed.path)
        if not host or host.startswith("-") or "/" not in project_path:
            raise CliError(f"invalid repository URL: {raw}", "usage", "expected https://host/owner/repo", 2)
        detected = detect_provider_for_host(host, provider)
        return RepoTarget(provider=detected, raw=raw, host=host, project_path=project_path)

    # 2. SCP-style SSH URL (git@host:owner/repo.git)
    ssh_match = _SSH_SCP_RE.match(raw)
    if ssh_match and not Path(raw).expanduser().exists():
        host = ssh_match.group("host").strip()
        project_path = _strip_git_suffix(ssh_match.group("path"))
        if "/" not in project_path:
            raise CliError(f"invalid SSH repository URL: {raw}", "usage", "expected git@host:owner/repo.git", 2)
        detected = detect_provider_for_host(host, provider)
        return RepoTarget(provider=detected, raw=raw, host=host, project_path=project_path)

    # 3. Explicit --provider with owner/repo shorthand takes precedence over incidental local dir
    explicit_local = raw in (".", "..") or raw.startswith(("./", "../", "/", "~"))
    if provider and not explicit_local and _SHORTHAND_RE.match(raw):
        cleaned = _strip_git_suffix(raw)
        prov = provider.strip().lower()
        if prov not in ("github", "gitlab"):
            raise CliError(f"unsupported provider: {provider}", "usage", "valid: github|gitlab", 2)
        host = "github.com" if prov == "github" else "gitlab.com"
        return RepoTarget(provider=prov, raw=raw, host=host, project_path=cleaned)  # type: ignore[arg-type]

    # 4. Existing local path (or explicitly path-like: `.`, `..`, `./`, `/`, `~`)
    candidate = Path(raw).expanduser()
    if candidate.exists() or explicit_local:
        if provider:
            raise CliError(
                "--provider applies only to remote repository URLs",
                "usage",
                "omit --provider for local repository paths",
                2,
            )
        git_repo = GitRepo(candidate)
        return RepoTarget(provider="local", raw=raw, local_path=git_repo.root)

    # 5. owner/repo shorthand (when not an existing local path)
    if _SHORTHAND_RE.match(raw):
        cleaned = _strip_git_suffix(raw)
        prov = (provider or "github").strip().lower()
        if prov not in ("github", "gitlab"):
            raise CliError(f"unsupported provider: {provider}", "usage", "valid: github|gitlab", 2)
        host = "github.com" if prov == "github" else "gitlab.com"
        return RepoTarget(provider=prov, raw=raw, host=host, project_path=cleaned)  # type: ignore[arg-type]

    raise CliError(
        f"repository not found: {raw}",
        "usage",
        "pass an existing local git repo path, a GitHub/GitLab URL, or owner/repo",
        2,
    )


def _branch_url_from_remote(remote_url: str | None, branch: str) -> str:
    if not remote_url:
        return ""
    try:
        target = parse_repo_target(remote_url)
    except CliError:
        return ""
    if target.provider == "github":
        return f"https://{target.host}/{target.project_path}/tree/{branch}"
    if target.provider == "gitlab":
        return f"https://{target.host}/{target.project_path}/-/tree/{branch}"
    return ""


# ── Local repository operations ──────────────────────────────────────────


def _resolve_ref_local(repo: GitRepo, ref: str, remote: str = DEFAULT_REMOTE) -> ResolvedCommit:
    ref = validate_ref_name(ref)
    remote = validate_remote_name(remote)
    sha_out = _run_git(repo.root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if not sha_out:
        # Try remote-prefixed ref if user passed a branch name not fetched locally
        sha_out = _run_git(
            repo.root, "rev-parse", "--verify", f"refs/remotes/{remote}/{ref}^{{commit}}", check=False
        )
    if not sha_out:
        raise CliError(
            f"ref '{ref}' not found in local repo {repo.root}",
            "usage",
            "pass a valid tag or commit SHA (run `gitsmith rollback refs` to list candidates)",
            2,
        )
    sha = sha_out.strip()
    meta = _run_git(repo.root, "show", "-s", "--format=%an%x1f%cI%x1f%B", sha, check=False) or ""
    parts = meta.split("\x1f", 2)
    author = parts[0] if len(parts) > 0 else ""
    date = _to_utc_iso(parts[1]) if len(parts) > 1 else ""
    full_msg = parts[2].rstrip("\n") if len(parts) > 2 else ""
    subject = full_msg.splitlines()[0] if full_msg else ""
    return ResolvedCommit(
        ref=ref,
        sha=sha,
        subject=subject,
        author=author,
        date=date,
        message=full_msg,
    )


def _inspect_branch_local(repo: GitRepo, remote: str, branch: str) -> BranchState:
    remote = validate_remote_name(remote)
    branch = validate_branch_name(branch)
    remote_sha: str | None = None
    ls_out = _run_git(repo.root, "ls-remote", "--heads", "--", remote, f"refs/heads/{branch}", check=False)
    if ls_out and ls_out.strip():
        remote_sha = ls_out.strip().splitlines()[0].split()[0]

    local_sha_out = _run_git(repo.root, "rev-parse", "--verify", f"refs/heads/{branch}", check=False)
    local_sha = local_sha_out.strip() if local_sha_out else None

    subject, date = "", ""
    inspect_sha = remote_sha or local_sha
    if inspect_sha:
        meta = _run_git(repo.root, "show", "-s", "--format=%s%n%cI", inspect_sha, check=False) or ""
        lines = meta.splitlines()
        subject = lines[0] if len(lines) > 0 else ""
        date = _to_utc_iso(lines[1]) if len(lines) > 1 else ""

    return BranchState(
        branch=branch,
        exists_remote=remote_sha is not None,
        remote_sha=remote_sha,
        exists_local=local_sha is not None,
        local_sha=local_sha,
        commit_subject=subject,
        commit_date=date,
        branch_url=_branch_url_from_remote(repo.remote_url(remote), branch),
    )


def _list_refs_local(
    repo: GitRepo, kind: str, limit: int, remote_provider: RemoteProvider | None = None
) -> list[dict[str, object]]:
    if kind == "tags":
        out = (
            _run_git(
                repo.root,
                "for-each-ref",
                "--sort=-creatordate",
                f"--count={limit}",
                "--format=%(refname:short)%09%(*objectname)%09%(objectname)%09%(creatordate:iso-strict)%09%(subject)%09%(*objecttype)%09%(objecttype)",
                "refs/tags",
                check=False,
            )
            or ""
        )
        parsed: list[tuple[str, str, str, str, bool]] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            tag, peeled, obj, date, subject, peeled_type, obj_type = parts[:7]
            is_commit = (peeled_type or obj_type) == "commit"
            parsed.append((tag, peeled or obj, date, subject, is_commit))

        msg_by_sha: dict[str, str] = {}
        shas = list(dict.fromkeys(sha for _, sha, _, _, is_commit in parsed if sha and is_commit))
        if shas:
            log_out = _run_git(repo.root, "log", "--no-walk", "--format=%H%x1f%B%x1e", *shas, check=False) or ""
            for rec in log_out.split("\x1e"):
                rec = rec.strip("\n")
                if "\x1f" not in rec:
                    continue
                c_sha, c_msg = rec.split("\x1f", 1)
                msg_by_sha[c_sha.strip()] = c_msg

        rows: list[dict[str, object]] = []
        for tag, sha, date, subject, _ in parsed:
            full_msg = msg_by_sha.get(sha, subject)
            rows.append(
                {
                    "kind": "tag",
                    "ref": tag,
                    "sha": sha[:12],
                    "date": _to_utc_iso(date),
                    "skip_ci": bool(detect_skip_ci(full_msg, remote_provider)),
                    "subject": subject,
                }
            )
        return rows

    out = (
        _run_git(
            repo.root,
            "log",
            f"-n{limit}",
            "--format=%H%x1f%cI%x1f%an%x1f%s%x1f%B%x1e",
            check=False,
        )
        or ""
    )
    rows = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        parts = rec.split("\x1f", 4)
        if len(parts) < 5:
            continue
        sha, date, author, subject, full_msg = parts
        rows.append(
            {
                "kind": "commit",
                "ref": sha[:12],
                "sha": sha[:12],
                "date": _to_utc_iso(date),
                "author": author,
                "skip_ci": bool(detect_skip_ci(full_msg, remote_provider)),
                "subject": subject,
            }
        )
    return rows


# ── GitHub API operations (via `gh api`) ─────────────────────────────────


def _gh_api_args(target: RepoTarget, endpoint: str, *extra: str) -> list[str]:
    args = ["api"]
    if target.host and target.host.lower() != "github.com":
        args.extend(["--hostname", target.host])
    args.append(endpoint)
    args.extend(extra)
    return args


def _gh_api_json(target: RepoTarget, endpoint: str, *extra: str, allow_404: bool = False) -> dict | list | None:
    try:
        out = _run_cmd("gh", *_gh_api_args(target, endpoint, *extra), check=True, timeout=30)
    except CliError as exc:
        if allow_404 and _is_404_error(exc):
            return None
        raise
    if not out or not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid JSON from gh api: {exc}", "error", "", 1) from None


def _resolve_ref_github(target: RepoTarget, ref: str) -> ResolvedCommit:
    encoded = quote(ref, safe="")
    data = _gh_api_json(target, f"repos/{target.project_path}/commits/{encoded}", allow_404=True)
    if not isinstance(data, dict) or not data.get("sha"):
        raise CliError(
            f"ref '{ref}' not found on GitHub repo {target.project_path}",
            "usage",
            "verify the tag or commit SHA via `gitsmith rollback refs --repo <url>`",
            2,
        )
    commit = data.get("commit") or {}
    author = (commit.get("author") or {}).get("name") or ""
    committer_date = (commit.get("committer") or {}).get("date") or (commit.get("author") or {}).get("date") or ""
    full_msg = str(commit.get("message") or "")
    subject = full_msg.splitlines()[0] if full_msg else ""
    return ResolvedCommit(
        ref=ref,
        sha=str(data["sha"]),
        subject=subject,
        author=str(author),
        date=str(committer_date),
        message=full_msg,
    )


def _inspect_branch_github(target: RepoTarget, branch: str, *, verify_repo: bool = False) -> BranchState:
    br_enc = quote(branch, safe="/")
    data = _gh_api_json(target, f"repos/{target.project_path}/git/ref/heads/{br_enc}", allow_404=True)
    url = f"https://{target.host}/{target.project_path}/tree/{br_enc}"
    if data is None and verify_repo:
        # Distinguish nonexistent branch from nonexistent/inaccessible repository
        _gh_api_json(target, f"repos/{target.project_path}", allow_404=False)
    if not isinstance(data, dict):
        return BranchState(branch=branch, exists_remote=False, branch_url=url)
    sha = str((data.get("object") or {}).get("sha") or "") or None
    subject, date = "", ""
    if sha:
        c = _gh_api_json(target, f"repos/{target.project_path}/commits/{sha}", allow_404=True)
        if isinstance(c, dict):
            commit = c.get("commit") or {}
            msg = str(commit.get("message") or "")
            subject = msg.splitlines()[0] if msg else ""
            date = str((commit.get("committer") or {}).get("date") or "")
    return BranchState(
        branch=branch,
        exists_remote=sha is not None,
        remote_sha=sha,
        commit_subject=subject,
        commit_date=date,
        branch_url=url,
    )


def _list_refs_github(target: RepoTarget, kind: str, limit: int) -> list[dict[str, object]]:
    per_page = max(1, min(limit, 100))
    if kind == "tags":
        data = _gh_api_json(target, f"repos/{target.project_path}/tags?per_page={per_page}")
        if not isinstance(data, list):
            return []
        return [
            {
                "kind": "tag",
                "ref": str(item.get("name", "")),
                "sha": str((item.get("commit") or {}).get("sha", ""))[:12],
                "date": "",
                "skip_ci": False,
                "subject": "",
            }
            for item in data[:limit]
            if isinstance(item, dict)
        ]

    data = _gh_api_json(target, f"repos/{target.project_path}/commits?per_page={per_page}")
    if not isinstance(data, list):
        return []
    rows: list[dict[str, object]] = []
    for item in data[:limit]:
        if not isinstance(item, dict):
            continue
        commit = item.get("commit") or {}
        msg = str(commit.get("message") or "")
        rows.append(
            {
                "kind": "commit",
                "ref": str(item.get("sha", ""))[:12],
                "sha": str(item.get("sha", ""))[:12],
                "date": str((commit.get("committer") or {}).get("date") or ""),
                "author": str((commit.get("author") or {}).get("name") or ""),
                "skip_ci": bool(detect_skip_ci(msg, "github")),
                "subject": msg.splitlines()[0] if msg else "",
            }
        )
    return rows


# ── GitLab API operations (via `glab api`) ───────────────────────────────


def _glab_env(target: RepoTarget) -> dict[str, str] | None:
    if target.host and target.host.lower() != "gitlab.com":
        return {"GITLAB_HOST": target.host}
    return None


def _glab_api_args(target: RepoTarget, endpoint: str, *extra: str) -> list[str]:
    args = ["api"]
    if target.host and target.host.lower() != "gitlab.com":
        args.extend(["--hostname", target.host])
    args.append(endpoint)
    args.extend(extra)
    return args


def _glab_api_json(target: RepoTarget, endpoint: str, *extra: str, allow_404: bool = False) -> dict | list | None:
    try:
        out = _run_cmd(
            "glab",
            *_glab_api_args(target, endpoint, *extra),
            check=True,
            timeout=30,
            env=_glab_env(target),
        )
    except CliError as exc:
        if allow_404 and _is_404_error(exc):
            return None
        raise
    if not out or not out.strip():
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise CliError(f"invalid JSON from glab api: {exc}", "error", "", 1) from None


def _resolve_ref_gitlab(target: RepoTarget, ref: str) -> ResolvedCommit:
    proj = quote(target.project_path, safe="")
    ref_enc = quote(ref, safe="")
    data = _glab_api_json(target, f"projects/{proj}/repository/commits/{ref_enc}", allow_404=True)
    if not isinstance(data, dict) or not data.get("id"):
        raise CliError(
            f"ref '{ref}' not found on GitLab project {target.project_path}",
            "usage",
            "verify the tag or commit SHA via `gitsmith rollback refs --repo <url>`",
            2,
        )
    title = str(data.get("title") or "")
    full_msg = str(data.get("message") or title)
    subject = title or (full_msg.splitlines()[0] if full_msg else "")
    return ResolvedCommit(
        ref=ref,
        sha=str(data["id"]),
        subject=subject,
        author=str(data.get("author_name") or ""),
        date=str(data.get("committed_date") or data.get("created_at") or ""),
        message=full_msg,
    )


def _inspect_branch_gitlab(target: RepoTarget, branch: str, *, verify_repo: bool = False) -> BranchState:
    proj = quote(target.project_path, safe="")
    br_enc = quote(branch, safe="")
    data = _glab_api_json(target, f"projects/{proj}/repository/branches/{br_enc}", allow_404=True)
    url = f"https://{target.host}/{target.project_path}/-/tree/{quote(branch, safe='/')}"
    if data is None and verify_repo:
        # Distinguish nonexistent branch from nonexistent/inaccessible project
        _glab_api_json(target, f"projects/{proj}", allow_404=False)
    if not isinstance(data, dict):
        return BranchState(branch=branch, exists_remote=False, branch_url=url)
    commit = data.get("commit") or {}
    sha = str(commit.get("id") or "") or None
    return BranchState(
        branch=branch,
        exists_remote=sha is not None,
        remote_sha=sha,
        protected=bool(data.get("protected", False)),
        commit_subject=str(commit.get("title") or ""),
        commit_date=str(commit.get("committed_date") or commit.get("created_at") or ""),
        branch_url=url,
    )


def _list_refs_gitlab(target: RepoTarget, kind: str, limit: int) -> list[dict[str, object]]:
    proj = quote(target.project_path, safe="")
    per_page = max(1, min(limit, 100))
    if kind == "tags":
        data = _glab_api_json(target, f"projects/{proj}/repository/tags?per_page={per_page}")
        if not isinstance(data, list):
            return []
        rows: list[dict[str, object]] = []
        for item in data[:limit]:
            if not isinstance(item, dict):
                continue
            commit = item.get("commit") or {}
            msg = str(commit.get("message") or commit.get("title") or "")
            rows.append(
                {
                    "kind": "tag",
                    "ref": str(item.get("name", "")),
                    "sha": str(commit.get("id", ""))[:12],
                    "date": str(commit.get("committed_date") or commit.get("created_at") or ""),
                    "skip_ci": bool(detect_skip_ci(msg, "gitlab")),
                    "subject": str(commit.get("title") or ""),
                }
            )
        return rows

    data = _glab_api_json(target, f"projects/{proj}/repository/commits?per_page={per_page}")
    if not isinstance(data, list):
        return []
    return [
        {
            "kind": "commit",
            "ref": str(item.get("id", ""))[:12],
            "sha": str(item.get("id", ""))[:12],
            "date": str(item.get("committed_date") or item.get("created_at") or ""),
            "author": str(item.get("author_name") or ""),
            "skip_ci": bool(detect_skip_ci(str(item.get("message") or item.get("title") or ""), "gitlab")),
            "subject": str(item.get("title") or ""),
        }
        for item in data[:limit]
        if isinstance(item, dict)
    ]


# ── CI skip detection & explicit trigger ─────────────────────────────────


def detect_skip_ci(message: str, provider: RemoteProvider | None = None) -> str | None:
    """Return the matched skip-CI directive in a full commit message, or None."""
    if not message:
        return None
    if provider == "gitlab":
        m = _GITLAB_SKIP_CI_RE.search(message)
        return m.group(0) if m else None
    if provider == "github":
        m = _GITHUB_SKIP_CI_RE.search(message)
        if m:
            return m.group(0)
        m2 = _GITHUB_SKIP_CHECKS_RE.search(message)
        return m2.group(0).strip() if m2 else None
    # Unknown provider (e.g., local repo with unrecognized remote): check union of directives
    m = _GITHUB_SKIP_CI_RE.search(message)
    if m:
        return m.group(0)
    m2 = _GITHUB_SKIP_CHECKS_RE.search(message)
    return m2.group(0).strip() if m2 else None


def _resolve_remote_target_for_ci(target: RepoTarget, remote: str) -> tuple[RepoTarget | None, str]:
    """Resolve the remote GitHub/GitLab RepoTarget for CI triggering."""
    if target.provider in ("github", "gitlab"):
        return target, ""
    if target.local_path is None:
        return None, ""
    remote_url = GitRepo(target.local_path).remote_url(remote)
    if not remote_url:
        return None, ""
    try:
        resolved = parse_repo_target(remote_url)
    except CliError:
        return None, remote_url
    if resolved.provider in ("github", "gitlab"):
        return resolved, remote_url
    return None, remote_url


def _yaml_has_workflow_dispatch(yaml_text: str) -> bool:
    """Return True if a GitHub Actions workflow YAML declares a workflow_dispatch trigger under top-level `on:`."""
    in_on = False
    child_indent: int | None = None
    for raw_line in yaml_text.splitlines():
        expanded = raw_line.replace("\t", "  ")
        no_comment = re.sub(r"#.*$", "", expanded)
        stripped = no_comment.strip()
        if not stripped:
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        if not in_on:
            if indent == 0:
                m = _ON_KEY_RE.match(stripped)
                if m:
                    rest = m.group(1).strip()
                    if rest:
                        if _WF_DISPATCH_INLINE_RE.match(rest) or _WF_DISPATCH_FLOW_RE.match(rest):
                            return True
                    else:
                        in_on = True
                        child_indent = None
            continue

        if indent == 0 and not stripped.startswith("-"):
            in_on = False
            continue
        if child_indent is None:
            child_indent = indent
        if indent == child_indent and _WF_DISPATCH_BLOCK_RE.match(stripped):
            return True
    return False


def _normalize_workflow_name(workflow: str) -> str:
    """Validate and normalize a GitHub workflow file name or numeric ID."""
    val = workflow.strip()
    if val.startswith(".github/workflows/"):
        val = val[len(".github/workflows/") :]
    if (
        not val
        or val.startswith("-")
        or "/" in val
        or "\\" in val
        or ".." in val
        or any(c.isspace() or ord(c) < 32 for c in val)
    ):
        raise CliError(
            f"invalid --workflow value: {workflow!r}",
            "usage",
            "pass a GitHub workflow file name (e.g. deploy.yml) or numeric workflow ID",
            2,
        )
    return val


def _gh_repo_arg(target: RepoTarget) -> str:
    """Format `--repo` argument for `gh workflow run` (includes host for GitHub Enterprise)."""
    if target.host and target.host.lower() != "github.com":
        return f"{target.host}/{target.project_path}"
    return target.project_path


def _discover_github_dispatch_workflows(remote_target: RepoTarget, ref_sha: str) -> list[str]:
    """List active GitHub Actions workflows whose YAML declares workflow_dispatch."""
    data = _gh_api_json(remote_target, f"repos/{remote_target.project_path}/actions/workflows?per_page=100")
    if not isinstance(data, dict):
        return []
    workflows = data.get("workflows")
    if not isinstance(workflows, list):
        return []
    matched: list[str] = []
    for wf in workflows:
        if not isinstance(wf, dict) or wf.get("state") != "active":
            continue
        path = str(wf.get("path") or "").strip()
        if not path:
            continue
        path_enc = quote(path, safe="/")
        content_data = _gh_api_json(
            remote_target,
            f"repos/{remote_target.project_path}/contents/{path_enc}?ref={quote(ref_sha, safe='')}",
            allow_404=True,
        )
        if not isinstance(content_data, dict):
            continue
        raw_content = str(content_data.get("content") or "")
        encoding = str(content_data.get("encoding") or "").lower()
        if not raw_content:
            continue
        if encoding == "base64":
            try:
                yaml_text = base64.b64decode(raw_content).decode("utf-8", errors="ignore")
            except (ValueError, OSError):
                continue
        else:
            yaml_text = raw_content
        if _yaml_has_workflow_dispatch(yaml_text):
            wf_name = Path(path).name
            matched.append(wf_name)
    return matched


def plan_ci_trigger(
    target: RepoTarget,
    resolved: ResolvedCommit,
    state: BranchState,
    *,
    branch: str = DEFAULT_ROLLBACK_BRANCH,
    remote: str = DEFAULT_REMOTE,
    ci_mode: CiMode = "auto",
    workflows: Sequence[str] | None = None,
) -> CiPlan:
    """Determine whether CI should be explicitly triggered after rollback and build its actions."""
    if ci_mode not in ("auto", "always", "never"):
        raise CliError(f"invalid --ci mode: {ci_mode}", "usage", "valid values: auto|always|never", 2)

    wf_list = list(dict.fromkeys(_normalize_workflow_name(w) for w in (workflows or ())))
    remote_target, remote_url = _resolve_remote_target_for_ci(target, remote)
    remote_provider: RemoteProvider | None = (
        remote_target.provider if remote_target and remote_target.provider in ("github", "gitlab") else None
    )

    if wf_list and remote_provider == "gitlab":
        raise CliError(
            "--workflow is only supported for GitHub repositories",
            "usage",
            "omit --workflow when targeting a GitLab repository",
            2,
        )

    if ci_mode == "never":
        return CiPlan(mode=ci_mode, should_trigger=False, remote_target=remote_target, workflows=tuple(wf_list))

    reason: str | None = None
    if ci_mode == "always":
        reason = "always"
    else:
        skip_match = detect_skip_ci(resolved.message or resolved.subject, remote_provider)
        if skip_match:
            reason = skip_match
        elif state.exists_remote and state.remote_sha and state.remote_sha == resolved.sha:
            reason = "same_sha"

    if not reason:
        return CiPlan(mode=ci_mode, should_trigger=False, remote_target=remote_target, workflows=tuple(wf_list))

    if remote_target is None or remote_provider is None:
        loc = f"'{remote_url}'" if remote_url else f"remote '{remote}'"
        return CiPlan(
            mode=ci_mode,
            should_trigger=True,
            reason=reason,
            remote_target=None,
            workflows=tuple(wf_list),
            error=f"cannot resolve a GitHub or GitLab host from {loc} to trigger CI ({reason})",
            hint=f"trigger the pipeline/workflow manually for branch '{branch}' on your git host",
        )

    if remote_provider == "gitlab":
        proj = quote(remote_target.project_path, safe="")
        host_flag = f" --hostname {remote_target.host}" if remote_target.host.lower() != "gitlab.com" else ""
        cmd = f"glab api{host_flag} -X POST projects/{proj}/pipeline -f ref={branch}"
        return CiPlan(
            mode=ci_mode,
            should_trigger=True,
            reason=reason,
            remote_target=remote_target,
            actions=(cmd,),
        )

    # GitHub
    gh_repo = _gh_repo_arg(remote_target)
    selected_wfs = wf_list
    if not selected_wfs:
        try:
            selected_wfs = _discover_github_dispatch_workflows(remote_target, resolved.sha)
        except CliError as exc:
            return CiPlan(
                mode=ci_mode,
                should_trigger=True,
                reason=reason,
                remote_target=remote_target,
                error=f"failed to discover GitHub workflows ({exc})",
                hint=f"dispatch manually: gh workflow run <workflow.yml> --repo {gh_repo} --ref {branch}",
            )
        if not selected_wfs:
            return CiPlan(
                mode=ci_mode,
                should_trigger=True,
                reason=reason,
                remote_target=remote_target,
                error=f"no active GitHub workflows with workflow_dispatch found on {remote_target.project_path}",
                hint=(
                    f"add `on: workflow_dispatch` or pass --workflow <file|id>, or run: "
                    f"gh workflow run <workflow.yml> --repo {gh_repo} --ref {branch}"
                ),
            )

    host_flag = f" --hostname {remote_target.host}" if remote_target.host.lower() != "github.com" else ""
    cmds = tuple(
        f"gh api{host_flag} -X POST repos/{remote_target.project_path}/"
        f"actions/workflows/{quote(wf, safe='')}/dispatches "
        f"-f ref={branch}"
        for wf in selected_wfs
    )
    return CiPlan(
        mode=ci_mode,
        should_trigger=True,
        reason=reason,
        remote_target=remote_target,
        workflows=tuple(selected_wfs),
        actions=cmds,
    )


def _trigger_ci(ci_plan: CiPlan, *, branch: str) -> dict[str, object]:
    """Execute a planned CI trigger; never raises (returns structured result with optional error/hint)."""
    if ci_plan.error or ci_plan.remote_target is None:
        return {
            "triggered": False,
            "reason": ci_plan.reason or "",
            "provider": ci_plan.remote_target.provider if ci_plan.remote_target else "",
            "error": ci_plan.error or "unable to trigger CI: missing remote target",
            "hint": ci_plan.hint,
        }

    remote_target = ci_plan.remote_target
    if remote_target.provider == "gitlab":
        proj = quote(remote_target.project_path, safe="")
        host_flag = f" --hostname {remote_target.host}" if remote_target.host.lower() != "gitlab.com" else ""
        retry_cmd = (
            ci_plan.actions[0]
            if ci_plan.actions
            else f"glab api{host_flag} -X POST projects/{proj}/pipeline -f ref={branch}"
        )
        try:
            data = _glab_api_json(
                remote_target,
                f"projects/{proj}/pipeline",
                "-X",
                "POST",
                "-f",
                f"ref={branch}",
            )
        except CliError as exc:
            err_str = str(exc)
            if "400" in err_str:
                hint = (
                    "GitLab returned HTTP 400 (check workflow:rules/job rules — API pipelines use "
                    f"CI_PIPELINE_SOURCE == \"api\", not \"push\"); retry: {retry_cmd}"
                )
            else:
                hint = f"retry manually: {retry_cmd}"
            return {
                "triggered": False,
                "reason": ci_plan.reason or "",
                "provider": "gitlab",
                "error": f"failed to trigger GitLab pipeline: {err_str}",
                "hint": hint,
            }
        info = data if isinstance(data, dict) else {}
        return {
            "triggered": True,
            "reason": ci_plan.reason or "",
            "provider": "gitlab",
            "pipeline_id": info.get("id"),
            "status": str(info.get("status") or ""),
            "web_url": str(info.get("web_url") or ""),
        }

    # GitHub
    gh_repo = _gh_repo_arg(remote_target)
    dispatched: list[str] = []
    failed: list[dict[str, str]] = []
    hints: list[str] = []
    for wf in ci_plan.workflows:
        wf_enc = quote(wf, safe="")
        try:
            _gh_api_json(
                remote_target,
                f"repos/{remote_target.project_path}/actions/workflows/{wf_enc}/dispatches",
                "-X",
                "POST",
                "-f",
                f"ref={branch}",
            )
            dispatched.append(wf)
        except CliError as exc:
            err_str = str(exc)
            failed.append({"workflow": wf, "error": err_str})
            if "422" in err_str:
                hints.append(
                    f"workflow '{wf}' returned HTTP 422 (missing workflow_dispatch trigger or required inputs): "
                    f"gh workflow run {wf} --repo {gh_repo} --ref {branch}"
                )
            else:
                hints.append(f"gh workflow run {wf} --repo {gh_repo} --ref {branch}")

    if failed:
        failed_names = ", ".join(f["workflow"] for f in failed)
        return {
            "triggered": len(dispatched) > 0,
            "reason": ci_plan.reason or "",
            "provider": "github",
            "dispatched": dispatched,
            "failed": failed,
            "error": f"failed to dispatch GitHub workflow(s): {failed_names}",
            "hint": "; ".join(hints),
        }

    return {
        "triggered": True,
        "reason": ci_plan.reason or "",
        "provider": "github",
        "dispatched": dispatched,
        "failed": [],
    }


# ── High-level public API ────────────────────────────────────────────────


def get_rollback_status(
    repo: str | None = None,
    *,
    branch: str = DEFAULT_ROLLBACK_BRANCH,
    remote: str = DEFAULT_REMOTE,
    provider: str | None = None,
) -> dict[str, object]:
    """Read-only inspection of the rollback branch on a local or remote repository."""
    branch = validate_branch_name(branch)
    remote = validate_remote_name(remote)
    target = parse_repo_target(repo, provider=provider)
    if target.provider == "local":
        assert target.local_path is not None
        git_repo = GitRepo(target.local_path)
        state = _inspect_branch_local(git_repo, remote, branch)
    elif target.provider == "github":
        state = _inspect_branch_github(target, branch, verify_repo=True)
    else:
        state = _inspect_branch_gitlab(target, branch, verify_repo=True)

    return {
        "repo": target.display,
        "provider": target.provider,
        "branch": state.branch,
        "exists_remote": state.exists_remote,
        "remote_sha": state.remote_sha or "",
        "exists_local": state.exists_local,
        "local_sha": state.local_sha or "",
        "protected": state.protected,
        "commit_subject": state.commit_subject,
        "commit_date": state.commit_date,
        "branch_url": state.branch_url,
    }


def list_rollback_refs(
    repo: str | None = None,
    *,
    kind: str = "tags",
    limit: int = 20,
    provider: str | None = None,
) -> list[dict[str, object]]:
    """List recent tags or commits available as rollback targets."""
    if kind not in ("tags", "commits"):
        raise CliError(f"invalid --kind: {kind}", "usage", "valid values: tags|commits", 2)
    target = parse_repo_target(repo, provider=provider)
    if target.provider == "local":
        assert target.local_path is not None
        remote_target, _ = _resolve_remote_target_for_ci(target, DEFAULT_REMOTE)
        remote_provider: RemoteProvider | None = (
            remote_target.provider if remote_target and remote_target.provider in ("github", "gitlab") else None
        )
        return _list_refs_local(GitRepo(target.local_path), kind, limit, remote_provider=remote_provider)
    if target.provider == "github":
        return _list_refs_github(target, kind, limit)
    return _list_refs_gitlab(target, kind, limit)


def plan_rollback_full(
    ref: str,
    *,
    repo: str | None = None,
    branch: str = DEFAULT_ROLLBACK_BRANCH,
    remote: str = DEFAULT_REMOTE,
    provider: str | None = None,
    force: bool = False,
    checkout: bool = False,
    fetch: bool = True,
    dry_run: bool = False,
    ci_mode: CiMode = "auto",
    workflows: Sequence[str] | None = None,
) -> RollbackPlan:
    """Validate inputs, resolve target commit, inspect existing branch, and build exact action + CI plan."""
    ref = validate_ref_name(ref)
    branch = validate_branch_name(branch)
    remote = validate_remote_name(remote)
    if ci_mode not in ("auto", "always", "never"):
        raise CliError(f"invalid --ci mode: {ci_mode}", "usage", "valid values: auto|always|never", 2)
    target = parse_repo_target(repo, provider=provider)

    if target.provider != "local" and checkout:
        raise CliError(
            "--checkout is only supported for local repositories",
            "usage",
            "omit --checkout when targeting a remote GitHub/GitLab URL",
            2,
        )

    if target.provider == "local":
        assert target.local_path is not None
        git_repo = GitRepo(target.local_path)
        if checkout and git_repo.is_dirty():
            raise CliError(
                f"working tree is dirty at {git_repo.root} — refusing --checkout",
                "error",
                "commit or stash your changes first, or omit --checkout to leave working tree untouched",
                1,
            )
        wt_for_branch = git_repo.worktree_path_for_branch(branch)
        if wt_for_branch:
            if Path(wt_for_branch).resolve() != git_repo.root.resolve():
                raise CliError(
                    f"'{branch}' is currently checked out in another worktree at {wt_for_branch}",
                    "error",
                    "switch that worktree to another branch or remove it before rolling back",
                    1,
                )
            if not checkout:
                raise CliError(
                    f"'{branch}' is currently checked out in {git_repo.root}",
                    "error",
                    "pass --checkout to update the checked-out branch, or switch to another branch first",
                    1,
                )
        if fetch and not dry_run:
            git_repo.fetch(remote=remote, tags=True)
        resolved = _resolve_ref_local(git_repo, ref, remote=remote)
        state = _inspect_branch_local(git_repo, remote, branch)
        if state.exists_remote and not force:
            raise CliError(
                f"remote branch '{remote}/{branch}' already exists at {(state.remote_sha or '')[:12]}",
                "error",
                "pass --force to overwrite it, or --branch <name> to use a different branch",
                1,
            )
        actions: list[str] = []
        if checkout:
            actions.append(f"git checkout -B {branch} {resolved.sha}")
        else:
            actions.append(f"git branch -f {branch} {resolved.sha}")
        push_cmd = f"git push --force {remote} {branch}" if force else f"git push -u {remote} {branch}"
        actions.append(push_cmd)
    elif target.provider == "github":
        resolved = _resolve_ref_github(target, ref)
        state = _inspect_branch_github(target, branch)
        if state.exists_remote and not force:
            raise CliError(
                f"remote branch '{branch}' already exists on {target.display} at {(state.remote_sha or '')[:12]}",
                "error",
                "pass --force to force-update it, or --branch <name> to use a different branch",
                1,
            )
        br_enc = quote(branch, safe="/")
        if state.exists_remote:
            actions = [
                f"gh api -X PATCH repos/{target.project_path}/git/refs/heads/{br_enc} "
                f"-f sha={resolved.sha} -F force=true"
            ]
        else:
            actions = [
                f"gh api -X POST repos/{target.project_path}/git/refs -f ref=refs/heads/{branch} -f sha={resolved.sha}"
            ]
    else:
        # GitLab
        resolved = _resolve_ref_gitlab(target, ref)
        state = _inspect_branch_gitlab(target, branch)
        if state.exists_remote and not force:
            raise CliError(
                f"remote branch '{branch}' already exists on {target.display} at {(state.remote_sha or '')[:12]}",
                "error",
                "pass --force to delete & recreate it, or --branch <name> to use a different branch",
                1,
            )
        if state.exists_remote and state.protected:
            raise CliError(
                f"remote branch '{branch}' is protected on GitLab ({target.display})",
                "error",
                (
                    "unprotect the branch in GitLab settings first (gitsmith never auto-unprotects branches), "
                    "or use --branch <name>"
                ),
                1,
            )
        proj = quote(target.project_path, safe="")
        br_enc = quote(branch, safe="")
        actions = []
        if state.exists_remote:
            actions.append(f"glab api -X DELETE projects/{proj}/repository/branches/{br_enc}")
        actions.append(f"glab api -X POST projects/{proj}/repository/branches -f branch={branch} -f ref={resolved.sha}")

    ci_plan = plan_ci_trigger(
        target,
        resolved,
        state,
        branch=branch,
        remote=remote,
        ci_mode=ci_mode,
        workflows=workflows,
    )
    if ci_plan.actions:
        actions.extend(ci_plan.actions)

    return RollbackPlan(target=target, resolved=resolved, state=state, actions=actions, ci_plan=ci_plan)


def plan_rollback(
    ref: str,
    *,
    repo: str | None = None,
    branch: str = DEFAULT_ROLLBACK_BRANCH,
    remote: str = DEFAULT_REMOTE,
    provider: str | None = None,
    force: bool = False,
    checkout: bool = False,
    fetch: bool = True,
    dry_run: bool = False,
    ci_mode: CiMode = "auto",
    workflows: Sequence[str] | None = None,
) -> tuple[RepoTarget, ResolvedCommit, BranchState, list[str]]:
    """Validate inputs, resolve target commit, inspect existing branch, and build exact action plan."""
    plan = plan_rollback_full(
        ref,
        repo=repo,
        branch=branch,
        remote=remote,
        provider=provider,
        force=force,
        checkout=checkout,
        fetch=fetch,
        dry_run=dry_run,
        ci_mode=ci_mode,
        workflows=workflows,
    )
    return plan.target, plan.resolved, plan.state, plan.actions


def execute_rollback(
    target: RepoTarget,
    resolved: ResolvedCommit,
    state: BranchState,
    actions: list[str],
    *,
    branch: str = DEFAULT_ROLLBACK_BRANCH,
    remote: str = DEFAULT_REMOTE,
    force: bool = False,
    checkout: bool = False,
    dry_run: bool = False,
    ci_mode: CiMode = "auto",
    workflows: Sequence[str] | None = None,
    ci_plan: CiPlan | None = None,
) -> dict[str, object]:
    """Execute a pre-validated rollback plan (or return dry-run result without mutating)."""
    branch = validate_branch_name(branch)
    remote = validate_remote_name(remote)
    if ci_plan is None:
        ci_plan = plan_ci_trigger(
            target,
            resolved,
            state,
            branch=branch,
            remote=remote,
            ci_mode=ci_mode,
            workflows=workflows,
        )
    if not dry_run:
        if target.provider == "local":
            assert target.local_path is not None
            git_repo = GitRepo(target.local_path)
            if checkout:
                _run_git(git_repo.root, "checkout", "-B", branch, resolved.sha)
            else:
                # Defense-in-depth: refuse to reset working tree if branch is checked out as HEAD
                if git_repo.current_branch() == branch:
                    raise CliError(
                        f"'{branch}' is currently checked out in {git_repo.root}",
                        "error",
                        "pass --checkout to update the checked-out branch, or switch to another branch first",
                        1,
                    )
                _run_git(git_repo.root, "branch", "-f", branch, resolved.sha)
            if force:
                _run_git(git_repo.root, "push", "--force", remote, branch)
            else:
                _run_git(git_repo.root, "push", "-u", remote, branch)
        elif target.provider == "github":
            br_enc = quote(branch, safe="/")
            if state.exists_remote:
                _gh_api_json(
                    target,
                    f"repos/{target.project_path}/git/refs/heads/{br_enc}",
                    "-X",
                    "PATCH",
                    "-f",
                    f"sha={resolved.sha}",
                    "-F",
                    "force=true",
                )
            else:
                _gh_api_json(
                    target,
                    f"repos/{target.project_path}/git/refs",
                    "-X",
                    "POST",
                    "-f",
                    f"ref=refs/heads/{branch}",
                    "-f",
                    f"sha={resolved.sha}",
                )
        else:
            proj = quote(target.project_path, safe="")
            br_enc = quote(branch, safe="")
            deleted = False
            if state.exists_remote:
                _glab_api_json(target, f"projects/{proj}/repository/branches/{br_enc}", "-X", "DELETE")
                deleted = True
            try:
                _glab_api_json(
                    target,
                    f"projects/{proj}/repository/branches",
                    "-X",
                    "POST",
                    "-f",
                    f"branch={branch}",
                    "-f",
                    f"ref={resolved.sha}",
                )
            except CliError as exc:
                if deleted and state.remote_sha:
                    restored = False
                    try:
                        _glab_api_json(
                            target,
                            f"projects/{proj}/repository/branches",
                            "-X",
                            "POST",
                            "-f",
                            f"branch={branch}",
                            "-f",
                            f"ref={state.remote_sha}",
                        )
                        restored = True
                    except CliError:
                        pass
                    note = (
                        f"restored previous branch at {state.remote_sha[:12]}"
                        if restored
                        else (
                            f"branch '{branch}' is currently deleted "
                            f"(automatic restore to {state.remote_sha[:12]} also failed)"
                        )
                    )
                    hint = (
                        f"recreate manually: glab api -X POST projects/{proj}/repository/branches "
                        f"-f branch={branch} -f ref={state.remote_sha}"
                    )
                    raise CliError(
                        f"failed to recreate GitLab branch '{branch}' after DELETE ({exc}); {note}",
                        "partial",
                        hint,
                        4,
                    ) from None
                raise

    status = "dry_run" if dry_run else "pushed"
    branch_pushed = not dry_run
    ci_result: dict[str, object] | None = None
    ci_error = ci_plan.error if dry_run else ""
    ci_hint = ci_plan.hint if dry_run else ""

    if not dry_run and ci_plan.should_trigger:
        ci_result = _trigger_ci(ci_plan, branch=branch)
        if ci_result.get("error"):
            status = "partial"
            ci_error = str(ci_result.get("error") or "")
            ci_hint = str(ci_result.get("hint") or "")

    return {
        "status": status,
        "branch_pushed": branch_pushed,
        "provider": target.provider,
        "repo": target.display,
        "branch": branch,
        "remote": remote if target.provider == "local" else target.host,
        "ref": resolved.ref,
        "target_sha": resolved.sha,
        "previous_sha": state.remote_sha or "",
        "commit_subject": resolved.subject,
        "commit_author": resolved.author,
        "commit_date": resolved.date,
        "forced": force,
        "checked_out": checkout,
        "dry_run": dry_run,
        "branch_url": state.branch_url,
        "actions": actions,
        "ci_mode": ci_plan.mode,
        "ci_skip_reason": ci_plan.reason or "",
        "ci_triggered": bool(ci_result and ci_result.get("triggered")),
        "ci": ci_result,
        "ci_error": ci_error,
        "ci_hint": ci_hint,
    }
