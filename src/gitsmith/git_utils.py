"""Low-level git operations, repo detection, and host CLI interaction."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .output import CliError

GitWtError = CliError

_BAD_REF_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f~^:?*\[\\]")


def validate_remote_name(remote: str) -> str:
    """Reject empty or option-like git remote names (prevents --upload-pack/--receive-pack injection)."""
    val = remote.strip()
    if not val or val.startswith("-") or any(c.isspace() or ord(c) < 32 for c in val):
        raise CliError(
            f"invalid remote name: {remote!r}",
            "usage",
            "remote names must be non-empty and cannot start with '-' or contain whitespace",
            2,
        )
    return val


def validate_branch_name(branch: str) -> str:
    """Reject option-like or invalid git branch names."""
    val = branch.strip()
    if (
        not val
        or val.startswith("-")
        or val.startswith("/")
        or val.endswith("/")
        or val.endswith(".lock")
        or ".." in val
        or "@{" in val
        or "//" in val
        or _BAD_REF_CHARS_RE.search(val)
    ):
        raise CliError(
            f"invalid branch name: {branch!r}",
            "usage",
            "branch names cannot start with '-' or contain spaces or invalid git ref characters",
            2,
        )
    return val


def validate_ref_name(ref: str) -> str:
    """Reject empty or option-like git ref/tag/SHA arguments."""
    val = ref.strip()
    if not val or val.startswith("-") or any(c.isspace() or ord(c) < 32 for c in val):
        raise CliError(
            f"invalid ref: {ref!r}",
            "usage",
            "refs cannot be empty, start with '-', or contain whitespace",
            2,
        )
    return val


def _run_cmd(
    name: str,
    *args: str,
    cwd: str | Path | None = None,
    check: bool = True,
    timeout: int = 120,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> str | None:
    """Run an external command and return stdout, or None when check=False and it fails."""
    run_env = None
    if env is not None:
        run_env = dict(os.environ)
        run_env.update(env)
    try:
        result = subprocess.run(
            [name, *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            input=input_text,
            timeout=timeout,
            env=run_env,
        )
    except FileNotFoundError:
        if check:
            raise CliError(
                f"command not found: {name}",
                "missing",
                f"install '{name}' and ensure it is on PATH",
                1,
            ) from None
        return None
    except subprocess.TimeoutExpired:
        if check:
            raise CliError(
                f"command timed out after {timeout}s: {name} {' '.join(args)}",
                "network",
                "check network connectivity or retry",
                3,
            ) from None
        return None

    if result.returncode != 0:
        if check:
            msg = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
            code = "network" if _looks_like_network_error(msg) else "error"
            status = 3 if code == "network" else 1
            raise CliError(f"{name} failed: {msg}", code, "", status)
        return None

    return result.stdout


def _looks_like_network_error(msg: str) -> bool:
    lower = msg.lower()
    return any(
        token in lower
        for token in (
            "could not resolve host",
            "connection timed out",
            "connection refused",
            "connection reset by peer",
            "network is unreachable",
            "tls handshake timeout",
            "i/o timeout",
            "unable to access",
            "dial tcp",
            "no such host",
            "ssh: connect to host",
            "502 bad gateway",
            "503 service unavailable",
            "504 gateway timeout",
        )
    )


def _run_git(cwd: str | Path, *args: str, check: bool = True, timeout: int = 120) -> str | None:
    """Run a git command and return stdout, or None on failure."""
    return _run_cmd("git", *args, cwd=cwd, check=check, timeout=timeout)


def has_command(name: str) -> bool:
    """Check if a command exists on PATH."""
    return shutil.which(name) is not None


def detect_host_cli(repo_root: str | Path | None = None) -> str | None:
    """Detect which host CLI (gh/glab) is authenticated for this repo."""
    if has_command("gh"):
        out = _run_cmd("gh", "repo", "view", cwd=repo_root, check=False, timeout=15)
        if out is not None:
            return "gh"
    if has_command("glab"):
        out = _run_cmd("glab", "repo", "view", cwd=repo_root, check=False, timeout=15)
        if out is not None:
            return "glab"
    return None


def _parse_issue_id(branch: str) -> str | None:
    """Extract the first numeric ID from a branch name like 'feat/123-fix'."""
    m = re.search(r"[0-9]+", branch)
    return m.group(0) if m else None


class GitRepo:
    """Encapsulates a git repo path and provides query methods."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path or os.getcwd()).expanduser().resolve()
        self._root: Path | None = None

    @property
    def root(self) -> Path:
        if self._root is not None:
            return self._root
        result = _run_git(self._path, "rev-parse", "--show-toplevel", check=False)
        if result is None:
            raise CliError(
                f"not inside a git repo: {self._path}",
                "usage",
                "pass --repo <path-or-url> or cd into a git repository",
                2,
            )
        self._root = Path(result.strip())
        return self._root

    @property
    def name(self) -> str:
        return self.root.name

    def current_branch(self) -> str:
        result = _run_git(self._path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if result is None:
            raise CliError("could not determine current branch", "error", "", 1)
        return result.strip()

    def remote_url(self, remote: str = "origin") -> str | None:
        out = _run_git(self.root, "remote", "get-url", remote, check=False)
        return out.strip() if out else None

    def default_branch(self, *, use_remote: bool = True) -> str | None:
        """Detect the repo's default branch. Checks gh/glab first, then origin/HEAD."""
        cli = detect_host_cli(self.root)
        branch: str | None = None

        if cli == "gh":
            branch = _run_cmd(
                "gh",
                "repo",
                "view",
                "--json",
                "defaultBranchRef",
                "-q",
                ".defaultBranchRef.name",
                cwd=self.root,
                check=False,
                timeout=15,
            )
            if branch:
                branch = branch.strip()
        elif cli == "glab":
            out = _run_cmd("glab", "repo", "view", "-F", "json", cwd=self.root, check=False, timeout=15)
            if out:
                m = re.search(r'"default_branch"\s*:\s*"([^"]+)"', out)
                if m:
                    branch = m.group(1)

        if not branch and use_remote:
            _run_git(self._path, "fetch", "origin", check=False)
            out = _run_git(self._path, "symbolic-ref", "refs/remotes/origin/HEAD", check=False)
            if out:
                branch = out.strip().replace("refs/remotes/origin/", "")

        return branch or None

    def branch_exists(self, name: str, *, remote: bool = False, remote_name: str = "origin") -> bool:
        ref = f"refs/remotes/{remote_name}/{name}" if remote else f"refs/heads/{name}"
        out = _run_git(self._path, "show-ref", "--verify", "--quiet", ref, check=False)
        return out is not None

    def is_protected(self, name: str) -> bool:
        return name.lower() in ("main", "master", "develop", "staging", "production")

    def fetch(self, ref: str | None = None, *, remote: str = "origin", tags: bool = False) -> None:
        validate_remote_name(remote)
        args = ["fetch"]
        if tags:
            args.append("--tags")
        args.append(remote)
        if ref:
            validate_ref_name(ref)
            args.append(ref)
        _run_git(self._path, *args)

    def worktree_path_for_branch(self, branch: str) -> str | None:
        """Return the worktree path for a given branch, or None."""
        out = _run_git(self._path, "worktree", "list", "--porcelain", check=False)
        if not out:
            return None
        current_path = None
        for line in out.strip().splitlines():
            if line.startswith("worktree "):
                current_path = line[len("worktree ") :]
            elif line == f"branch refs/heads/{branch}":
                return current_path
        return None

    def worktree_paths(self, *, timeout: int = 120) -> list[dict]:
        """List all worktrees with metadata."""
        out = _run_git(self._path, "worktree", "list", "--porcelain", check=False, timeout=timeout)
        if not out:
            return []
        result: list[dict] = []
        current: dict = {}
        for line in out.strip().splitlines():
            if line.startswith("worktree "):
                current = {
                    "path": line[len("worktree ") :],
                    "branch": None,
                    "head": None,
                    "bare": False,
                    "detached": False,
                }
            elif line.startswith("branch refs/heads/"):
                current["branch"] = line[len("branch refs/heads/") :]
            elif line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :]
            elif line == "bare":
                current["bare"] = True
            elif line == "detached":
                current["detached"] = True
            elif line == "" and current:
                result.append(current)
                current = {}
        if current:
            result.append(current)
        return result

    def is_dirty(self, worktree_path: str | Path | None = None) -> bool:
        target = Path(worktree_path) if worktree_path else self._path
        out = _run_git(target, "status", "--porcelain", check=False)
        return bool(out and out.strip())

    def stash(self, worktree_path: str | Path | None = None, message: str = "") -> None:
        target = Path(worktree_path) if worktree_path else self._path
        msg = message or "auto-stash before base update"
        _run_git(target, "stash", "push", "-u", "-m", msg)

    def commit_worktree(
        self,
        worktree_path: str | Path | None = None,
        message: str = "",
        push: bool = False,
    ) -> None:
        target = Path(worktree_path) if worktree_path else self._path
        msg = message or "WIP before base update"
        _run_git(target, "add", "-A")
        _run_git(target, "commit", "-m", msg)
        if push:
            branch = _run_git(target, "rev-parse", "--abbrev-ref", "HEAD")
            if branch:
                _run_git(target, "push", "-u", "origin", branch.strip())
