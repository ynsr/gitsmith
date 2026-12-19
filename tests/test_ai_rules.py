"""AI rules architecture: .agents/rules/ symlinks mirror nested AGENTS.md files."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RULES_DIR = REPO / ".agents" / "rules"
LIMIT = 12_000

EXCLUDE_DIRS = {".git", ".venv", "__pycache__", "node_modules", "dist", "target", ".pytest_cache"}


def _nested_agents() -> list[Path]:
    out = []
    for p in REPO.rglob("AGENTS.md"):
        if any(d in EXCLUDE_DIRS for d in p.relative_to(REPO).parts):
            continue
        out.append(p)
    return sorted(out)


def _scoped_agents() -> list[Path]:
    return [p for p in _nested_agents() if p != REPO / "AGENTS.md" and "vendored" not in p.relative_to(REPO).parts]


def _read_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    raw = text[4:end].strip()
    fm: dict = {}
    key: str | None = None
    for line in raw.splitlines():
        if ":" in line and not line.startswith((" ", "-")):
            key, _, val = line.partition(":")
            key, val = key.strip(), val.strip()
            fm[key] = [] if val == "" else val
        elif line.strip().startswith("- ") and key is not None and isinstance(fm.get(key), list):
            fm[key].append(line.strip()[2:].strip().strip('"').strip("'"))
    return fm, text[end + 4 :]


def test_rules_dir_mirrors_nested_agents():
    """Every nested AGENTS.md has a symlink in .agents/rules/ (and no stale links)."""
    nested = _scoped_agents()
    if not nested:
        pytest.skip("no nested scopes yet — add a nested AGENTS.md and its .agents/rules/ symlink together")
    assert RULES_DIR.is_dir(), ".agents/rules/ missing"

    entries = set(RULES_DIR.iterdir())
    links = {p for p in entries if p.is_symlink()}
    assert links, ".agents/rules/ has no symlinks"
    strays = sorted(p.name for p in entries - links)
    assert not strays, f".agents/rules/ must hold only symlinks, found files: {strays}"

    targets = {p.resolve() for p in links}
    for doc in nested:
        assert doc.resolve() in targets, f"{doc.relative_to(REPO)} has no symlink in .agents/rules/"

    for link in links:
        assert link.resolve().exists(), f"stale symlink {link.name}"
        assert link.resolve().name == "AGENTS.md", f"{link.name} must point at an AGENTS.md file"


def test_rule_files_within_size_limit():
    """Each rule file stays at or under the character budget."""
    for doc in _nested_agents():
        if "vendored" in doc.relative_to(REPO).parts:
            continue
        size = len(doc.read_text(encoding="utf-8"))
        assert size <= LIMIT, f"{doc.relative_to(REPO)} is {size} chars (limit {LIMIT})"


def test_glob_frontmatter_present():
    """Scoped (non-root) rule files carry trigger: glob + globs frontmatter."""
    for doc in _scoped_agents():
        fm, _ = _read_frontmatter(doc.read_text(encoding="utf-8"))
        assert fm.get("trigger") == "glob", f"{doc.relative_to(REPO)} missing 'trigger: glob'"
        assert fm.get("globs"), f"{doc.relative_to(REPO)} missing 'globs:' list"
