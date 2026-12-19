"""Detect issue tracker from URL, fetch title, and parse into branch components.

Supports:
  - Jira (jira-cli)   — *.atlassian.net/browse/... or self-hosted Jira /browse/KEY-123
  - GitHub (gh)       — github.com/OWNER/REPO/issues/22
  - GitLab (glab)     — gitlab.com/.../issues/... or self-hosted GitLab /issues/...
  - Todoist (td)      — todoist.com/showTask?id=xxx, todoist.com/app/task/xxx
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from .git_utils import _run_cmd
from .output import CliError


def detect_tool_from_link(link: str) -> str:
    """Return the CLI tool name ('gh', 'glab', 'jira-cli', 'td') for a link."""
    parsed = urlparse(link)
    host = parsed.netloc.lower()
    path = parsed.path

    if "/browse/" in path and ("atlassian" in host or re.search(r"/browse/[A-Z][A-Z0-9_]*-\d+", path)):
        return "jira-cli"
    if host.endswith("github.com") and "/issues/" in path:
        return "gh"
    if "/issues/" in path:
        return "glab"
    if "todoist" in host:
        return "td"

    raise CliError(
        f"cannot determine issue tracker from link: {link}",
        "usage",
        "supported trackers: Jira, GitHub, GitLab, Todoist",
        2,
    )


def extract_issue_id(link: str, tool: str) -> str:
    """Extract the raw issue/task identifier from a link."""
    parsed = urlparse(link)
    path = parsed.path
    query = parsed.query

    if tool == "jira-cli":
        m = re.search(r"/browse/([A-Z][A-Z0-9_]*-\d+)", path)
        if m:
            return m.group(1)
        raise CliError(f"cannot extract Jira issue key from: {link}", "usage", "", 2)

    if tool in ("gh", "glab"):
        m = re.search(r"/issues/(\d+)", path)
        if m:
            return m.group(1)
        raise CliError(f"cannot extract issue number from: {link}", "usage", "", 2)

    if tool == "td":
        m = re.search(r"id=([a-zA-Z0-9_]+)", query) or re.search(r"/app/task/([a-zA-Z0-9_]+)", path)
        if m:
            return m.group(1)
        raise CliError(f"cannot extract Todoist task id from: {link}", "usage", "", 2)

    raise CliError(f"unknown tool: {tool}", "usage", "", 2)


def fetch_issue_title(link: str, tool: str) -> str:
    """Fetch the issue/task title from the tracker via the detected CLI tool."""
    if tool == "jira-cli":
        issue_id = extract_issue_id(link, tool)
        out = _run_cmd("jira-cli", "issue", issue_id, check=True, timeout=30)
        return _parse_jira_title(out) if out else ""

    if tool == "gh":
        out = _run_cmd("gh", "issue", "view", link, "--json", "title", check=True, timeout=30)
        if out:
            try:
                return str(json.loads(out).get("title", ""))
            except json.JSONDecodeError:
                pass
        return ""

    if tool == "glab":
        out = _run_cmd("glab", "issue", "view", link, check=False, timeout=30)
        if out and "ERROR" not in out.upper():
            return _parse_glab_title(out)
        parsed = urlparse(link)
        m = re.match(r"/(.+?)/-/issues/\d+", parsed.path)
        if m:
            repo_ref = m.group(1)
            issue_id = extract_issue_id(link, tool)
            out2 = _run_cmd("glab", "issue", "view", issue_id, "-R", repo_ref, check=False, timeout=30)
            if out2 and "ERROR" not in out2.upper():
                return _parse_glab_title(out2)
        raise CliError(f"failed to fetch GitLab issue title from: {link}", "error", "", 1)

    if tool == "td":
        task_id = extract_issue_id(link, tool)
        out = _run_cmd("td", "task", "view", task_id, "--json", check=True, timeout=30)
        if out:
            try:
                return str(json.loads(out).get("content", ""))
            except json.JSONDecodeError:
                pass
        return ""

    raise CliError(f"unknown tool: {tool}", "usage", "", 2)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text)


def _parse_jira_title(output: str) -> str:
    clean = _strip_ansi(output)
    for line in clean.split("\n"):
        m = re.match(r"^\s{2}([A-Z][A-Z0-9_]*-\d+)\s{2}(.+)$", line)
        if m:
            return m.group(2).strip()
    return ""


def _parse_glab_title(output: str) -> str:
    clean = _strip_ansi(output)
    for line in clean.strip().split("\n"):
        stripped = line.strip()
        if stripped and not all(c in "=- " for c in stripped):
            return stripped
    return ""


TYPE_SHORT_MAP = {
    "feat": "feat",
    "fix": "fix",
    "chore": "chor",
    "docs": "docs",
    "refactor": "refactor",
}

TYPE_PATTERNS = re.compile(r"^(feat|fix|chore|docs|refactor)\s*:\s*", re.IGNORECASE)
TAG_PATTERN = re.compile(r"^\[[\w\s]+\]\s*")


def parse_title_to_branch_components(title: str, issue_id: str) -> dict[str, str]:
    """Parse a task/issue title into branch name components."""
    if not title:
        return {"type_": "feat", "issue": issue_id, "slug": "untitled"}

    clean = TAG_PATTERN.sub("", title).strip() or title
    type_ = "feat"
    m = TYPE_PATTERNS.match(clean)
    if m:
        type_ = m.group(1).lower()
        clean = clean[m.end() :].strip()

    return {
        "type_": TYPE_SHORT_MAP.get(type_, type_),
        "issue": issue_id,
        "slug": _slugify(clean),
    }


def _slugify(text: str, max_len: int = 60) -> str:
    slug = re.sub(r"[^\w\s-]", "", text, flags=re.ASCII)
    slug = re.sub(r"[\s_]+", "-", slug).lower().strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug
