"""Branchless release rollback engine: trigger and inspect CI rollback pipelines
on the release branch (`master` or `main`) via pipeline variables (`glab api` on GitLab,
`gh api` workflow_dispatch on GitHub) without creating or pushing rollback branches.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass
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

DEFAULT_REMOTE = "origin"
DEFAULT_ROLLBACK_VAR = "ROLLBACK_VERSION"
RELEASE_BRANCH_CANDIDATES = ("master", "main")

Provider = Literal["local", "github", "gitlab"]
RemoteProvider = Literal["github", "gitlab"]

_SSH_SCP_RE = re.compile(r"^[^@\s]+@(?P<host>[A-Za-z0-9][A-Za-z0-9.-]*):(?P<path>.+)$")
_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_HTTP_404_RE = re.compile(
    r"\bHTTP\s+404\b|\b404\s+(?:Branch\s+|Project\s+)?Not\s+Found\b|\bBranch\s+Not\s+Found\b|\bNot\s+Found\s*\(HTTP\s+404\)",
    re.IGNORECASE,
)
_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RAW_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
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


def validate_var_name(var_name: str) -> str:
    """Validate CI variable / workflow input name."""
    val = var_name.strip()
    if not val or not _VAR_NAME_RE.match(val):
        raise CliError(
            f"invalid --var name: {var_name!r}",
            "usage",
            "variable name must match ^[A-Za-z_][A-Za-z0-9_]*$ (e.g. ROLLBACK_VERSION)",
            2,
        )
    return val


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
class ResolvedRef:
    """Target rollback reference (git tag/commit or raw Harbor/image tag)."""

    ref: str
    sha: str = ""
    subject: str = ""
    author: str = ""
    date: str = ""
    raw_passthrough: bool = False

    @property
    def short_sha(self) -> str:
        return self.sha[:12] if self.sha else ""


@dataclass(frozen=True)
class RollbackPlan:
    """Validated branchless rollback pipeline plan."""

    target: RepoTarget
    remote_target: RepoTarget
    release_branch: str
    resolved: ResolvedRef
    var_name: str
    workflows: tuple[str, ...]
    actions: list[str]
    payload: dict[str, object]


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
        for line in lines:
            if line and not line.startswith((" ", "\t", "#")):
                key = line.split(":", 1)[0].strip().strip("'\"")
                if "." in key:
                    hosts.add(key.lower())
        return hosts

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


def detect_provider_for_host(host: str, explicit_provider: str | None = None) -> RemoteProvider:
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

    if lower in _configured_hosts(glab_cfg_dir / "config.yml", section="hosts"):
        return "gitlab"
    if lower in _configured_hosts(gh_cfg_dir / "hosts.yml", section=None):
        return "github"

    raise CliError(
        f"cannot infer git host provider for '{host}'",
        "usage",
        "pass --provider github or --provider gitlab explicitly",
        2,
    )


def _strip_git_suffix(path: str) -> str:
    cleaned = path.strip().strip("/")
    if "/-/" in cleaned:
        cleaned = cleaned.split("/-/", 1)[0]
    parts = cleaned.split("/")
    if len(parts) > 2 and parts[2] in ("tree", "commit", "releases", "tags", "blob"):
        cleaned = "/".join(parts[:2])
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.strip("/")


def parse_repo_target(repo: str | None = None, provider: str | None = None) -> RepoTarget:
    """Resolve `--repo` into a local path or a remote GitHub/GitLab target."""
    raw = (repo or ".").strip()

    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").strip()
        project_path = _strip_git_suffix(parsed.path)
        if not host or host.startswith("-") or "/" not in project_path:
            raise CliError(f"invalid repository URL: {raw}", "usage", "expected https://host/owner/repo", 2)
        detected = detect_provider_for_host(host, provider)
        return RepoTarget(provider=detected, raw=raw, host=host, project_path=project_path)

    ssh_match = _SSH_SCP_RE.match(raw)
    if ssh_match and not Path(raw).expanduser().exists():
        host = ssh_match.group("host").strip()
        project_path = _strip_git_suffix(ssh_match.group("path"))
        if "/" not in project_path:
            raise CliError(f"invalid SSH repository URL: {raw}", "usage", "expected git@host:owner/repo.git", 2)
        detected = detect_provider_for_host(host, provider)
        return RepoTarget(provider=detected, raw=raw, host=host, project_path=project_path)

    explicit_local = raw in (".", "..") or raw.startswith(("./", "../", "/", "~"))
    if provider and not explicit_local and _SHORTHAND_RE.match(raw):
        cleaned = _strip_git_suffix(raw)
        prov = provider.strip().lower()
        if prov not in ("github", "gitlab"):
            raise CliError(f"unsupported provider: {provider}", "usage", "valid: github|gitlab", 2)
        host = "github.com" if prov == "github" else "gitlab.com"
        return RepoTarget(provider=prov, raw=raw, host=host, project_path=cleaned)  # type: ignore[arg-type]

    candidate = Path(raw).expanduser()
    if candidate.exists() or explicit_local:
        git_repo = GitRepo(candidate)
        return RepoTarget(provider="local", raw=raw, local_path=git_repo.root)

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


def _resolve_remote_target(
    target: RepoTarget,
    remote: str = DEFAULT_REMOTE,
    provider: str | None = None,
) -> RepoTarget:
    """Resolve a RepoTarget (local or remote) to its remote GitHub/GitLab RepoTarget."""
    if target.provider in ("github", "gitlab"):
        return target
    if target.local_path is None:
        raise CliError("cannot determine remote repository", "usage", "pass --repo <url>", 2)
    remote = validate_remote_name(remote)
    remote_url = GitRepo(target.local_path).remote_url(remote)
    if not remote_url:
        raise CliError(
            f"remote '{remote}' has no URL configured in {target.local_path}",
            "usage",
            "configure an origin remote or pass --repo <github-or-gitlab-url>",
            2,
        )
    resolved = parse_repo_target(remote_url, provider=provider)
    if resolved.provider not in ("github", "gitlab"):
        raise CliError(
            f"remote '{remote}' ({remote_url}) is not a supported GitHub or GitLab repository",
            "usage",
            "pass --repo <github-or-gitlab-url> or --provider github|gitlab",
            2,
        )
    return resolved


# ── GitHub API helpers (via `gh api`) ────────────────────────────────────


def _gh_api_args(target: RepoTarget, endpoint: str, *extra: str) -> list[str]:
    args = ["api"]
    if target.host:
        args.extend(["--hostname", target.host])
    args.append(endpoint)
    args.extend(extra)
    return args


def _gh_api_json(
    target: RepoTarget,
    endpoint: str,
    *extra: str,
    allow_404: bool = False,
    input_text: str | None = None,
) -> dict | list | None:
    try:
        out = _run_cmd(
            "gh",
            *_gh_api_args(target, endpoint, *extra),
            check=True,
            timeout=30,
            input_text=input_text,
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
        raise CliError(f"invalid JSON from gh api: {exc}", "error", "", 1) from None


def _yaml_has_workflow_dispatch(yaml_text: str) -> bool:
    """Return True if a GitHub Actions workflow YAML declares workflow_dispatch under top-level `on:`."""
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
            "pass a GitHub workflow file name (e.g. rollback.yml) or numeric workflow ID",
            2,
        )
    return val


def _discover_github_dispatch_workflows(remote_target: RepoTarget, ref: str) -> list[str]:
    """List active GitHub Actions workflows declaring workflow_dispatch at `ref`."""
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
            f"repos/{remote_target.project_path}/contents/{path_enc}?ref={quote(ref, safe='')}",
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
            matched.append(Path(path).name)
    return matched


# ── GitLab API helpers (via `glab api`) ──────────────────────────────────


def _glab_env(target: RepoTarget) -> dict[str, str] | None:
    if target.host:
        return {"GITLAB_HOST": target.host}
    return None


def _glab_api_args(target: RepoTarget, endpoint: str, *extra: str) -> list[str]:
    args = ["api"]
    if target.host:
        args.extend(["--hostname", target.host])
    args.append(endpoint)
    args.extend(extra)
    return args


def _glab_api_json(
    target: RepoTarget,
    endpoint: str,
    *extra: str,
    allow_404: bool = False,
    input_text: str | None = None,
) -> dict | list | None:
    try:
        out = _run_cmd(
            "glab",
            *_glab_api_args(target, endpoint, *extra),
            check=True,
            timeout=30,
            env=_glab_env(target),
            input_text=input_text,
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


# ── Release branch detection ─────────────────────────────────────────────


def _pick_from_candidates(found: list[str], display: str) -> str | None:
    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        raise CliError(
            f"both 'master' and 'main' branches exist on {display}",
            "usage",
            "pass --branch master or --branch main explicitly",
            2,
        )
    return None


def _detect_release_branch_local(repo: GitRepo, remote: str) -> str | None:
    """Detect release branch (`master` vs `main`) from local remote-tracking or local refs."""
    remote = validate_remote_name(remote)
    remote_found: list[str] = []
    for cand in RELEASE_BRANCH_CANDIDATES:
        if _run_git(repo.root, "rev-parse", "--verify", f"refs/remotes/{remote}/{cand}", check=False):
            remote_found.append(cand)
    picked = _pick_from_candidates(remote_found, f"{repo.root} ({remote})")
    if picked is not None:
        return picked

    local_found: list[str] = []
    for cand in RELEASE_BRANCH_CANDIDATES:
        if _run_git(repo.root, "rev-parse", "--verify", f"refs/heads/{cand}", check=False):
            local_found.append(cand)
    return _pick_from_candidates(local_found, str(repo.root))


def detect_release_branch(
    target: RepoTarget,
    remote_target: RepoTarget,
    *,
    branch: str | None = None,
    remote: str = DEFAULT_REMOTE,
) -> str:
    """Resolve the production release branch (`master` vs `main`), never assuming default branch is production."""
    if branch is not None:
        return validate_branch_name(branch)

    if target.provider == "local" and target.local_path is not None:
        local_picked = _detect_release_branch_local(GitRepo(target.local_path), remote)
        if local_picked is not None:
            return local_picked

    found: list[str] = []
    default_branch = ""
    if remote_target.provider == "gitlab":
        proj = quote(remote_target.project_path, safe="")
        for cand in RELEASE_BRANCH_CANDIDATES:
            data = _glab_api_json(remote_target, f"projects/{proj}/repository/branches/{cand}", allow_404=True)
            if isinstance(data, dict) and data.get("name"):
                found.append(cand)
        picked = _pick_from_candidates(found, remote_target.display)
        if picked is not None:
            return picked
        proj_data = _glab_api_json(remote_target, f"projects/{proj}", allow_404=True)
        if isinstance(proj_data, dict):
            default_branch = str(proj_data.get("default_branch") or "").strip()
    elif remote_target.provider == "github":
        for cand in RELEASE_BRANCH_CANDIDATES:
            data = _gh_api_json(remote_target, f"repos/{remote_target.project_path}/branches/{cand}", allow_404=True)
            if isinstance(data, dict) and data.get("name"):
                found.append(cand)
        picked = _pick_from_candidates(found, remote_target.display)
        if picked is not None:
            return picked
        repo_data = _gh_api_json(remote_target, f"repos/{remote_target.project_path}", allow_404=True)
        if isinstance(repo_data, dict):
            default_branch = str(repo_data.get("default_branch") or "").strip()

    if default_branch and default_branch.lower() not in ("develop", "dev", "development"):
        return default_branch

    raise CliError(
        f"could not determine release branch on {remote_target.display} (neither 'master' nor 'main' found)",
        "usage",
        "pass --branch <release-branch> explicitly",
        2,
    )


# ── Ref resolution & listing ─────────────────────────────────────────────


def _resolve_ref_local(repo: GitRepo, ref: str, remote: str = DEFAULT_REMOTE) -> ResolvedRef:
    ref = validate_ref_name(ref)
    remote = validate_remote_name(remote)
    sha_out = _run_git(repo.root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if not sha_out:
        sha_out = _run_git(repo.root, "rev-parse", "--verify", f"refs/remotes/{remote}/{ref}^{{commit}}", check=False)
    if not sha_out:
        hint = (
            "pass --raw to send an explicit Harbor/image tag without git ref lookup, "
            "or run `git fetch --tags` / `gitsmith rollback refs` to list valid tags/commits"
            if "-" in ref
            else "run `git fetch --tags` or pass a valid tag/commit SHA (`gitsmith rollback refs`)"
        )
        raise CliError(f"ref '{ref}' not found in local repo {repo.root}", "usage", hint, 2)
    sha = sha_out.strip()
    meta = _run_git(repo.root, "show", "-s", "--format=%an%x1f%cI%x1f%s", sha, check=False) or ""
    parts = meta.split("\x1f", 2)
    return ResolvedRef(
        ref=ref,
        sha=sha,
        author=parts[0] if len(parts) > 0 else "",
        date=_to_utc_iso(parts[1]) if len(parts) > 1 else "",
        subject=parts[2].strip() if len(parts) > 2 else "",
    )


def _resolve_ref_github(target: RepoTarget, ref: str) -> ResolvedRef:
    ref_enc = quote(ref, safe="")
    data = _gh_api_json(target, f"repos/{target.project_path}/commits/{ref_enc}", allow_404=True)
    if not isinstance(data, dict) or not data.get("sha"):
        hint = (
            "pass --raw to send an explicit image tag without git ref lookup"
            if "-" in ref
            else "verify the tag or commit SHA via `gitsmith rollback refs --repo <url>`"
        )
        raise CliError(f"ref '{ref}' not found on GitHub repo {target.project_path}", "usage", hint, 2)
    commit = data.get("commit") or {}
    msg = str(commit.get("message") or "")
    return ResolvedRef(
        ref=ref,
        sha=str(data["sha"]),
        subject=msg.splitlines()[0] if msg else "",
        author=str((commit.get("author") or {}).get("name") or ""),
        date=_to_utc_iso(str((commit.get("committer") or {}).get("date") or "")),
    )


def _resolve_ref_gitlab(target: RepoTarget, ref: str) -> ResolvedRef:
    proj = quote(target.project_path, safe="")
    ref_enc = quote(ref, safe="")
    data = _glab_api_json(target, f"projects/{proj}/repository/commits/{ref_enc}", allow_404=True)
    if not isinstance(data, dict) or not data.get("id"):
        hint = (
            "pass --raw to send an explicit Harbor/image tag without git ref lookup"
            if "-" in ref
            else "verify the tag or commit SHA via `gitsmith rollback refs --repo <url>`"
        )
        raise CliError(f"ref '{ref}' not found on GitLab project {target.project_path}", "usage", hint, 2)
    title = str(data.get("title") or "")
    return ResolvedRef(
        ref=ref,
        sha=str(data["id"]),
        subject=title,
        author=str(data.get("author_name") or ""),
        date=_to_utc_iso(str(data.get("committed_date") or data.get("created_at") or "")),
    )


def _resolve_target_ref(
    target: RepoTarget,
    ref: str,
    *,
    remote: str = DEFAULT_REMOTE,
    raw: bool = False,
) -> ResolvedRef:
    val = validate_ref_name(ref)
    if raw:
        if not _RAW_TAG_RE.match(val):
            raise CliError(
                f"invalid --raw tag value: {ref!r}",
                "usage",
                "raw tag values must match ^[A-Za-z0-9._-]+$ (e.g. 3.2.229-4e05ccb4)",
                2,
            )
        return ResolvedRef(ref=val, raw_passthrough=True)

    if target.provider == "local" and target.local_path is not None:
        return _resolve_ref_local(GitRepo(target.local_path), val, remote=remote)
    if target.provider == "github":
        return _resolve_ref_github(target, val)
    return _resolve_ref_gitlab(target, val)


def _list_refs_local(repo: GitRepo, kind: str, limit: int) -> list[dict[str, object]]:
    if kind == "tags":
        out = _run_git(
            repo.root,
            "for-each-ref",
            "--sort=-creatordate",
            f"--count={limit}",
            "--format=%(refname:short)%00%(objectname)%00%(*objectname)%00%(creatordate:iso-strict)%00%(subject)",
            "refs/tags",
            check=False,
        )
        rows: list[dict[str, object]] = []
        for line in (out or "").splitlines():
            if not line.strip():
                continue
            parts = line.split("\x00")
            if len(parts) < 5:
                continue
            tag, obj_sha, peeled_sha, date, subject = parts[:5]
            sha = peeled_sha or obj_sha
            rows.append(
                {
                    "kind": "tag",
                    "ref": tag,
                    "sha": sha[:12],
                    "date": _to_utc_iso(date),
                    "subject": subject.strip(),
                }
            )
        return rows

    out = _run_git(
        repo.root,
        "log",
        f"-n{limit}",
        "--format=%H%x00%cI%x00%an%x00%s",
        check=False,
    )
    rows = []
    for line in (out or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("\x00")
        if len(parts) < 4:
            continue
        sha, date, author, subject = parts[:4]
        rows.append(
            {
                "kind": "commit",
                "ref": sha[:12],
                "sha": sha[:12],
                "date": _to_utc_iso(date),
                "author": author.strip(),
                "subject": subject.strip(),
            }
        )
    return rows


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
                "date": _to_utc_iso(str((commit.get("committer") or {}).get("date") or "")),
                "author": str((commit.get("author") or {}).get("name") or ""),
                "subject": msg.splitlines()[0] if msg else "",
            }
        )
    return rows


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
            rows.append(
                {
                    "kind": "tag",
                    "ref": str(item.get("name", "")),
                    "sha": str(commit.get("id", ""))[:12],
                    "date": _to_utc_iso(str(commit.get("committed_date") or commit.get("created_at") or "")),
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
            "date": _to_utc_iso(str(item.get("committed_date") or item.get("created_at") or "")),
            "author": str(item.get("author_name") or ""),
            "subject": str(item.get("title") or ""),
        }
        for item in data[:limit]
        if isinstance(item, dict)
    ]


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
    if target.provider == "local" and target.local_path is not None:
        return _list_refs_local(GitRepo(target.local_path), kind, limit)
    if target.provider == "github":
        return _list_refs_github(target, kind, limit)
    return _list_refs_gitlab(target, kind, limit)


# ── Pipeline rollback planning & execution ───────────────────────────────


def plan_rollback_pipeline(
    ref: str,
    *,
    repo: str | None = None,
    branch: str | None = None,
    var_name: str = DEFAULT_ROLLBACK_VAR,
    remote: str = DEFAULT_REMOTE,
    provider: str | None = None,
    workflows: Sequence[str] | None = None,
    raw: bool = False,
) -> RollbackPlan:
    """Validate inputs and construct a branchless rollback pipeline trigger plan."""
    clean_var = validate_var_name(var_name)
    wf_list = list(dict.fromkeys(_normalize_workflow_name(w) for w in (workflows or ())))

    target = parse_repo_target(repo, provider=provider)
    remote_target = _resolve_remote_target(target, remote=remote, provider=provider)

    if wf_list and remote_target.provider == "gitlab":
        raise CliError(
            "--workflow is only supported for GitHub repositories",
            "usage",
            "omit --workflow when targeting a GitLab repository",
            2,
        )

    release_branch = detect_release_branch(target, remote_target, branch=branch, remote=remote)
    resolved = _resolve_target_ref(target, ref, remote=remote, raw=raw)

    if remote_target.provider == "gitlab":
        proj = quote(remote_target.project_path, safe="")
        host_flag = (
            f" --hostname {shlex.quote(remote_target.host)}" if remote_target.host.lower() != "gitlab.com" else ""
        )
        payload: dict[str, object] = {
            "ref": release_branch,
            "variables": [{"key": clean_var, "value": resolved.ref}],
        }
        body_json = json.dumps(payload, separators=(",", ":"))
        action = (
            f"glab api{host_flag} --method POST -H 'Content-Type: application/json' "
            f"--input - projects/{proj}/pipeline <<< {shlex.quote(body_json)}"
        )
        return RollbackPlan(
            target=target,
            remote_target=remote_target,
            release_branch=release_branch,
            resolved=resolved,
            var_name=clean_var,
            workflows=(),
            actions=[action],
            payload=payload,
        )

    # GitHub
    selected_wfs = wf_list
    if not selected_wfs:
        selected_wfs = _discover_github_dispatch_workflows(remote_target, release_branch)
        if not selected_wfs:
            raise CliError(
                f"no active GitHub workflows with workflow_dispatch found on "
                f"{remote_target.project_path} ({release_branch})",
                "usage",
                "add `on: workflow_dispatch` or pass --workflow <file|id> explicitly",
                2,
            )

    host_flag = (
        f" --hostname {shlex.quote(remote_target.host)}" if remote_target.host.lower() != "github.com" else ""
    )
    payload = {
        "ref": release_branch,
        "inputs": {clean_var: resolved.ref},
    }
    body_json = json.dumps(payload, separators=(",", ":"))
    actions = [
        (
            f"gh api{host_flag} --method POST -H 'Content-Type: application/json' "
            f"--input - repos/{remote_target.project_path}/actions/workflows/{quote(wf, safe='')}/dispatches "
            f"<<< {shlex.quote(body_json)}"
        )
        for wf in selected_wfs
    ]
    return RollbackPlan(
        target=target,
        remote_target=remote_target,
        release_branch=release_branch,
        resolved=resolved,
        var_name=clean_var,
        workflows=tuple(selected_wfs),
        actions=actions,
        payload=payload,
    )


def execute_rollback_pipeline(plan: RollbackPlan, *, dry_run: bool = False) -> dict[str, object]:
    """Execute a validated branchless rollback pipeline plan (or return dry-run record)."""
    base: dict[str, object] = {
        "status": "dry_run" if dry_run else "triggered",
        "dry_run": dry_run,
        "provider": plan.remote_target.provider,
        "repo": plan.remote_target.display,
        "release_branch": plan.release_branch,
        "target_ref": plan.resolved.ref,
        "target_sha": plan.resolved.sha,
        "var_name": plan.var_name,
        "raw": plan.resolved.raw_passthrough,
        "payload": plan.payload,
        "actions": list(plan.actions),
    }
    if dry_run:
        return base

    body_json = json.dumps(plan.payload)
    remote_target = plan.remote_target

    if remote_target.provider == "gitlab":
        proj = quote(remote_target.project_path, safe="")
        data = _glab_api_json(
            remote_target,
            f"projects/{proj}/pipeline",
            "--method",
            "POST",
            "-H",
            "Content-Type: application/json",
            "--input",
            "-",
            input_text=body_json,
        )
        info = data if isinstance(data, dict) else {}
        base["pipeline_id"] = info.get("id")
        base["pipeline_status"] = str(info.get("status") or "")
        base["web_url"] = str(info.get("web_url") or "")
        return base

    # GitHub
    dispatched: list[str] = []
    for wf in plan.workflows:
        wf_enc = quote(wf, safe="")
        try:
            _gh_api_json(
                remote_target,
                f"repos/{remote_target.project_path}/actions/workflows/{wf_enc}/dispatches",
                "--method",
                "POST",
                "-H",
                "Content-Type: application/json",
                "--input",
                "-",
                input_text=body_json,
            )
        except CliError as exc:
            if dispatched:
                raise CliError(
                    f"dispatched {', '.join(dispatched)} before failing on '{wf}': {exc}",
                    exc.code,
                    exc.hint,
                    exc.status,
                ) from None
            raise
        dispatched.append(wf)
    base["dispatched"] = dispatched
    base["web_url"] = f"https://{remote_target.host}/{remote_target.project_path}/actions"
    return base


# ── Rollback pipeline status inspection ──────────────────────────────────


def get_rollback_status(
    repo: str | None = None,
    *,
    branch: str | None = None,
    var_name: str = DEFAULT_ROLLBACK_VAR,
    limit: int = 5,
    remote: str = DEFAULT_REMOTE,
    provider: str | None = None,
) -> list[dict[str, object]]:
    """Inspect recent rollback pipelines on the release branch (API and Web UI triggers)."""
    if limit < 1:
        raise CliError(f"invalid --limit: {limit}", "usage", "limit must be >= 1", 2)
    clean_var = validate_var_name(var_name)
    target = parse_repo_target(repo, provider=provider)
    remote_target = _resolve_remote_target(target, remote=remote, provider=provider)
    release_branch = detect_release_branch(target, remote_target, branch=branch, remote=remote)

    if remote_target.provider == "gitlab":
        proj = quote(remote_target.project_path, safe="")
        br_enc = quote(release_branch, safe="")
        scan_limit = max(min(limit * 4, 100), 20)
        pipelines = _glab_api_json(
            remote_target,
            f"projects/{proj}/pipelines?ref={br_enc}&per_page={scan_limit}",
        )
        if not isinstance(pipelines, list):
            return []
        rows: list[dict[str, object]] = []
        for pipe in pipelines:
            if not isinstance(pipe, dict) or pipe.get("id") is None:
                continue
            pid = pipe["id"]
            variables = _glab_api_json(
                remote_target,
                f"projects/{proj}/pipelines/{pid}/variables",
                allow_404=True,
            )
            if not isinstance(variables, list):
                continue
            rb_val = ""
            for var in variables:
                if isinstance(var, dict) and str(var.get("key") or "") == clean_var:
                    rb_val = str(var.get("value") or "").strip()
                    break
            if not rb_val:
                continue
            rows.append(
                {
                    "pipeline_id": pid,
                    "status": str(pipe.get("status") or ""),
                    "source": str(pipe.get("source") or ""),
                    "branch": str(pipe.get("ref") or release_branch),
                    "rollback_version": rb_val,
                    "created_at": _to_utc_iso(str(pipe.get("created_at") or "")),
                    "web_url": str(pipe.get("web_url") or ""),
                }
            )
            if len(rows) >= limit:
                break
        return rows

    # GitHub
    br_enc = quote(release_branch, safe="")
    per_page = max(1, min(limit, 100))
    data = _gh_api_json(
        remote_target,
        f"repos/{remote_target.project_path}/actions/runs?branch={br_enc}&event=workflow_dispatch&per_page={per_page}",
    )
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return []
    return [
        {
            "pipeline_id": run.get("id"),
            "status": str(run.get("conclusion") or run.get("status") or ""),
            "source": str(run.get("event") or "workflow_dispatch"),
            "branch": str(run.get("head_branch") or release_branch),
            "rollback_version": str(run.get("display_title") or run.get("name") or ""),
            "created_at": _to_utc_iso(str(run.get("created_at") or "")),
            "web_url": str(run.get("html_url") or ""),
        }
        for run in runs[:limit]
        if isinstance(run, dict)
    ]
