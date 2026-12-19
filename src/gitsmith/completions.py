"""Shell completion for gitsmith: file-drop install + fast offline dynamic callbacks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

PROG = "gitsmith"
COMPLETE_VAR = "_GITSMITH_COMPLETE"
SUPPORTED_SHELLS = ("bash", "zsh", "fish")


def detect_shell() -> str | None:
    """Best-effort shell name from $SHELL; None if unknown/unsupported."""
    shell = os.path.basename(os.environ.get("SHELL", "")).strip()
    return shell if shell in SUPPORTED_SHELLS else None


def completion_drop_path(shell: str, home: Path | None = None) -> Path:
    """Return the autoload file-drop path for the given shell."""
    base = home or Path.home()
    if shell == "bash":
        return base / ".local" / "share" / "bash-completion" / "completions" / PROG
    if shell == "zsh":
        return base / ".local" / "share" / "zsh" / "site-functions" / f"_{PROG}"
    if shell == "fish":
        return base / ".config" / "fish" / "completions" / f"{PROG}.fish"
    raise ValueError(f"unsupported shell {shell!r} (choose from: {', '.join(SUPPORTED_SHELLS)})")


def get_completion_script(shell: str) -> str:
    """Generate the framework completion script for *shell*."""
    if shell not in SUPPORTED_SHELLS:
        raise ValueError(f"unsupported shell {shell!r} (choose from: {', '.join(SUPPORTED_SHELLS)})")
    import typer.completion

    typer.completion.completion_init()
    return typer.completion.get_completion_script(
        prog_name=PROG,
        complete_var=COMPLETE_VAR,
        shell=shell,
    )


def install_completion(shell: str, dest: Path | None = None) -> tuple[Path, bool]:
    """Idempotently drop the completion script into the shell's autoload directory."""
    target = Path(dest).expanduser() if dest else completion_drop_path(shell)
    script = get_completion_script(shell)
    if not script.endswith("\n"):
        script += "\n"
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    if existing == script:
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp"
    tmp.write_text(script, encoding="utf-8")
    tmp.replace(target)
    return target, True


# ── Offline dynamic completion callbacks (local git state only, never raise) ──


def complete_branch_names(ctx: Any, incomplete: str) -> list[str]:
    """Local git branch names for --branch / --resume."""
    try:
        from .git_utils import _run_git

        out = _run_git(Path.cwd(), "branch", "--format", "%(refname:short)", check=False, timeout=2)
        if not out:
            return []
        names = [line.strip() for line in out.splitlines() if line.strip()]
        return sorted(n for n in names if n.startswith(incomplete))
    except Exception:
        return []


def complete_worktree_paths(ctx: Any, incomplete: str) -> list[str]:
    """Local git worktree paths for --worktree."""
    try:
        from .git_utils import GitRepo

        paths = [w.get("path", "") for w in GitRepo(Path.cwd()).worktree_paths(timeout=2) if w.get("path")]
        return sorted(p for p in paths if p.startswith(incomplete))
    except Exception:
        return []
