"""Doctor: status-only self-check. First line `status: ok|missing` — cli-hub consumes it (never 'stale')."""

from __future__ import annotations

import importlib.util
import json
import shutil

_DEPS = ("typer", "rich", "questionary", "pydantic", "platformdirs")


def _missing_dep(name: str) -> str:
    try:
        return "" if importlib.util.find_spec(name) else f"python dep {name} not installed"
    except (ImportError, ValueError):
        return f"python dep {name} not installed"


def run(as_json: bool = False) -> int:
    """Print status; return exit code (0 ok, 1 missing)."""
    problems: list[str] = []
    if shutil.which("git") is None:
        problems.append("required binary git not found on PATH")
    problems.extend(m for m in (_missing_dep(d) for d in _DEPS) if m)

    optional = {
        "gh": "ok" if shutil.which("gh") else "missing",
        "glab": "ok" if shutil.which("glab") else "missing",
    }
    status = "ok" if not problems else "missing"

    if as_json:
        print(json.dumps({"status": status, "message": "; ".join(problems), "optional": optional}))
    else:
        print(f"status: {status}")
        for problem in problems:
            print(f"  FAIL {problem}")
        print(f"  gh: {optional['gh']}  glab: {optional['glab']}")
    return 1 if problems else 0
