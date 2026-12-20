"""gitsmith: unified git CLI toolkit — worktree isolation (`wt`) + release rollback (`rollback`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
import typer.completion as _typer_completion

# typer >=0.27: add_completion=False never registers shell completion classes, so the env-var
# completion server dies with "Shell bash not supported."
_typer_completion.completion_init()
from typer._click.core import Abort as _ClickAbort
from typer._click.core import Exit as _ClickExit
from typer._click.exceptions import ClickException, NoArgsIsHelpError, UsageError

from . import __version__
from . import completions as _completions
from .cli_help import GroupMeta, HelpMeta, RichHelpGroup, register_help_catalog
from .doctor import run as doctor_run
from .git_utils import GitRepo
from .output import CliError, emit, fail
from .rollback import (
    DEFAULT_REMOTE,
    DEFAULT_ROLLBACK_VAR,
    execute_rollback_pipeline,
    get_rollback_status,
    list_rollback_refs,
    plan_rollback_pipeline,
)
from .worktree import cleanup_task, finish_task, start_task

PROG = "gitsmith"
_RESUME_PICK = "__pick__"


class Shell(StrEnum):
    bash = "bash"
    zsh = "zsh"
    fish = "fish"


class OnDirty(StrEnum):
    stash = "stash"
    commit = "commit"
    push = "push"
    ignore = "ignore"


class RefKind(StrEnum):
    tags = "tags"
    commits = "commits"


class ProviderOpt(StrEnum):
    github = "github"
    gitlab = "gitlab"


app = typer.Typer(
    name=PROG,
    cls=RichHelpGroup,
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help=(
        "Unified git toolkit: worktree task isolation (`wt`) and branchless release rollbacks (`rollback`).\n\n"
        "Exit codes: 0 success, 1 error, 2 usage, 3 network."
    ),
)

wt_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Create, finish, list, and clean up git worktrees for task isolation.",
)
rollback_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Trigger and inspect branchless release rollback pipelines via CI variables.",
)
completions_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Generate or install shell completion scripts (bash, zsh, fish).",
)

app.add_typer(wt_app, name="wt")
app.add_typer(rollback_app, name="rollback")
app.add_typer(completions_app, name="completions")


def _set_no_color(value: bool) -> None:
    if value:
        os.environ["NO_COLOR"] = "1"


def _set_verbose(value: bool) -> None:
    if value:
        os.environ["GITSMITH_VERBOSE"] = "1"


def _set_quiet(value: bool) -> None:
    if value:
        os.environ["GITSMITH_QUIET"] = "1"


def _set_no_input(value: bool) -> None:
    if value:
        os.environ["GITSMITH_NO_INPUT"] = "1"


def _print_version(value: bool) -> None:
    if value:
        print(f"{PROG} {__version__}")
        raise typer.Exit()


def _is_interactive() -> bool:
    """True only when stdin, stdout, and stderr are TTYs and neither --no-input nor CI is set."""
    if os.environ.get("GITSMITH_NO_INPUT") or os.environ.get("CI"):
        return False
    return sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()


def _stdin_isatty() -> bool:
    return _is_interactive()


def _confirm_tty(prompt: str) -> bool:
    """Ask a yes/no confirmation on stderr (never pollutes stdout)."""
    print(f"{prompt}\n[y/N] ", end="", file=sys.stderr, flush=True)
    try:
        answer = input()
    except EOFError:
        print(file=sys.stderr)
        return False
    return answer.strip().lower() in ("y", "yes")


def _pick_rollback_ref_tty(repo: str | None, provider: str | None) -> str:
    """Interactively pick a tag or commit on a TTY using questionary."""
    tags = list_rollback_refs(repo, kind="tags", limit=15, provider=provider)
    commits = list_rollback_refs(repo, kind="commits", limit=15, provider=provider)
    choices: list[tuple[str, str]] = []
    for item in tags:
        subj = f" — {item['subject']}" if item.get("subject") else ""
        dt = f" ({str(item['date'])[:10]})" if item.get("date") else ""
        choices.append((f"[tag]    {item['ref']}  {item['sha']}{dt}{subj}", str(item["ref"])))
    for item in commits:
        subj = f" — {item['subject']}" if item.get("subject") else ""
        dt = f" ({str(item['date'])[:10]})" if item.get("date") else ""
        choices.append((f"[commit] {item['sha']}{dt}{subj}", str(item["sha"])))

    if not choices:
        raise CliError(
            "no tags or commits found to select",
            "error",
            "pass a commit SHA or tag explicitly",
            1,
        )

    import questionary

    q_choices = [questionary.Choice(title=label, value=val) for label, val in choices]
    selected = questionary.select("Select target tag or commit for rollback:", choices=q_choices).ask()
    if not selected:
        raise CliError("aborted — no ref selected", "aborted", "", 1)
    return str(selected)


def _interactive_select_worktree(repo_path: Path | None = None, *, hint: str = "--worktree <path>") -> dict:
    repo = GitRepo(repo_path)
    choices = [wt for wt in repo.worktree_paths() if wt.get("branch") and not wt.get("bare")]
    if not choices:
        raise CliError("no worktrees available to select", "error", "", 1)
    if not _stdin_isatty():
        raise CliError(
            "no worktree specified and stdin is not a TTY",
            "usage",
            f"pass {hint} explicitly",
            2,
        )

    lines = [f"{wt['branch']}  ({wt['path']})" for wt in choices]
    if shutil.which("fzf"):
        res = subprocess.run(
            ["fzf", "--prompt=Select worktree> "],
            input="\n".join(lines),
            capture_output=True,
            check=False,
            text=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            branch = res.stdout.strip().split("  (")[0].strip()
            for wt in choices:
                if wt["branch"] == branch:
                    return wt

    print("\nAvailable worktrees:", file=sys.stderr)
    for i, wt in enumerate(choices, 1):
        print(f"  {i:3}. {wt['branch']:45s} {wt['path']}", file=sys.stderr)
    print("\nSelect worktree (number or branch name): ", end="", file=sys.stderr, flush=True)
    try:
        choice = input().strip()
    except (EOFError, KeyboardInterrupt):
        raise CliError("aborted", "aborted", "", 130) from None

    if not choice:
        raise CliError("no worktree selected", "usage", "", 2)
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(choices):
            return choices[idx]
    except ValueError:
        pass
    for wt in choices:
        if wt["branch"] == choice:
            return wt
    raise CliError(f"invalid selection: {choice}", "usage", "", 2)


def _resolve_output_fmt(output: str | None, as_json: bool, as_csv: bool = False) -> str | None:
    """Precedence: --output > --json/--csv > GITSMITH_OUTPUT > audience default."""
    if output:
        return output
    if as_json:
        return "json"
    if as_csv:
        return "csv"
    env_out = os.environ.get("GITSMITH_OUTPUT", "").strip().lower()
    return env_out or None


def _emit_record(data: dict, fmt: str | None, *, summary_lines: list[str] | None = None) -> None:
    """Emit a single structured result as JSON/CSV/TSV/table or concise human summary."""
    if fmt == "json":
        print(json.dumps(data, indent=2, default=str))
        return
    if fmt in ("csv", "tsv", "table"):
        flat = {
            k: (
                "; ".join(str(x) for x in v)
                if isinstance(v, list)
                else (json.dumps(v, separators=(",", ":")) if isinstance(v, dict) else v)
            )
            for k, v in data.items()
        }
        emit([flat], fmt)
        return
    if summary_lines is not None:
        for line in summary_lines:
            print(line)
        if os.environ.get("GITSMITH_VERBOSE"):
            for key, value in data.items():
                if key not in ("message", "cd_command") and value not in (None, ""):
                    print(f"  {key}: {value}", file=sys.stderr)
        return
    emit([data], "table")


Output = Annotated[str | None, typer.Option("--output", "-o", help="table|json|csv|tsv")]
Json = Annotated[bool, typer.Option("--json", help="alias for --output json")]
Csv = Annotated[bool, typer.Option("--csv", help="alias for --output csv")]
Fields = Annotated[str | None, typer.Option("--fields", help="comma-separated output columns")]
Limit = Annotated[int, typer.Option(min=1, help="max rows to return")]
Verbose = Annotated[
    bool,
    typer.Option("--verbose", "-v", callback=_set_verbose, is_eager=True, help="log details to stderr"),
]
Quiet = Annotated[
    bool,
    typer.Option("--quiet", "-q", callback=_set_quiet, is_eager=True, help="shorter errors: no hints"),
]
NoInput = Annotated[
    bool,
    typer.Option("--no-input", callback=_set_no_input, is_eager=True, help="never prompt; fail instead"),
]
NoColor = Annotated[
    bool,
    typer.Option(
        "--no-color", callback=_set_no_color, is_eager=True, help="disable styling (NO_COLOR/TERM=dumb honored)"
    ),
]


@app.callback()
def _globals(
    version: Annotated[
        bool, typer.Option("--version", callback=_print_version, is_eager=True, help="print version and exit")
    ] = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    pass


# ── rollback group ───────────────────────────────────────────────────────


@rollback_app.command("apply")
def rollback_apply(
    ref: Annotated[
        str | None,
        typer.Argument(help="Target version, git tag, commit SHA, or --raw image tag (omit on a TTY to pick)."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Local repo path (default: .) or GitHub/GitLab URL / owner/repo."),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", "-b", help="Release branch to run pipeline on (default: auto-detect master/main)."),
    ] = None,
    var: Annotated[
        str,
        typer.Option("--var", help="CI pipeline variable / workflow input name."),
    ] = DEFAULT_ROLLBACK_VAR,
    remote: Annotated[
        str,
        typer.Option("--remote", help="Upstream remote name for local repos."),
    ] = DEFAULT_REMOTE,
    provider: Annotated[
        ProviderOpt | None,
        typer.Option("--provider", help="Override remote host provider (github|gitlab) for custom domains."),
    ] = None,
    workflow: Annotated[
        list[str] | None,
        typer.Option(
            "--workflow",
            "-w",
            help="GitHub only (repeatable): workflow file name or ID to dispatch.",
        ),
    ] = None,
    raw: Annotated[
        bool,
        typer.Option("--raw", help="Pass <ref> directly as an explicit image tag without git ref lookup."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the exact rollback pipeline API call and payload without triggering."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip interactive confirmation (required in non-TTY / agent runs)."),
    ] = False,
    output: Output = None,
    as_json: Json = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Trigger a branchless rollback pipeline on the release branch via CI variable."""
    prov_str = provider.value if provider else None
    fmt = _resolve_output_fmt(output, as_json)

    target_ref = ref
    if not target_ref:
        if raw:
            raise CliError(
                "missing target image tag for --raw",
                "usage",
                "pass an explicit image tag with --raw (e.g. `gitsmith rollback apply 3.2.229-4e05ccb4 --raw --yes`)",
                2,
            )
        if _is_interactive():
            target_ref = _pick_rollback_ref_tty(repo, prov_str)
        else:
            raise CliError(
                "missing target ref (version, tag, or commit SHA) in non-interactive mode",
                "usage",
                "pass <ref> explicitly (e.g. `gitsmith rollback apply v1.2.3 --yes`) or run `gitsmith rollback refs`",
                2,
            )

    plan = plan_rollback_pipeline(
        target_ref,
        repo=repo,
        branch=branch,
        var_name=var,
        remote=remote,
        provider=prov_str,
        workflows=workflow,
        raw=raw,
    )

    if not dry_run and not yes:
        if not _is_interactive():
            raise CliError(
                "confirmation required to trigger rollback pipeline in non-interactive mode",
                "usage",
                "re-run with --yes to execute, or --dry-run to preview the plan",
                2,
            )
        target_desc = (
            f"{plan.resolved.ref} (raw image tag)"
            if plan.resolved.raw_passthrough
            else f"{plan.resolved.ref} -> {plan.resolved.short_sha}  {plan.resolved.subject}"
        )
        summary = (
            f"\nRollback pipeline plan:\n"
            f"  Repo:     {plan.remote_target.display} [{plan.remote_target.provider}]\n"
            f"  Branch:   {plan.release_branch}\n"
            f"  Variable: {plan.var_name}={plan.resolved.ref}\n"
            f"  Target:   {target_desc}\n"
            f"  Actions:  {' && '.join(plan.actions)}\n"
            f"Proceed with triggering rollback pipeline on '{plan.release_branch}'?"
        )
        if not _confirm_tty(summary):
            raise CliError("aborted — rollback pipeline not triggered", "aborted", "", 1)

    result = execute_rollback_pipeline(plan, dry_run=dry_run)

    lines = [
        f"{'[DRY RUN] ' if dry_run else ''}Rollback {result['status']}: "
        f"{plan.release_branch} ({plan.var_name}={plan.resolved.ref})",
        f"Repo:   {plan.remote_target.display} [{plan.remote_target.provider}]",
    ]
    if plan.resolved.subject:
        lines.append(f"Commit: {plan.resolved.short_sha} {plan.resolved.subject}")
    if result.get("pipeline_id"):
        lines.append(f"Pipe:   #{result['pipeline_id']} ({result.get('pipeline_status') or 'created'})")
    if result.get("dispatched"):
        dispatched = result["dispatched"]
        if isinstance(dispatched, list):
            lines.append(f"WFs:    {', '.join(str(w) for w in dispatched)}")
    if result.get("web_url"):
        lines.append(f"URL:    {result['web_url']}")
    if dry_run:
        for act in plan.actions:
            lines.append(f"Plan:   {act}")

    _emit_record(result, fmt, summary_lines=lines)


@rollback_app.command("status")
def rollback_status(
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Local repo path (default: .) or GitHub/GitLab URL / owner/repo."),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", "-b", help="Release branch to inspect (default: auto-detect master/main)."),
    ] = None,
    var: Annotated[
        str,
        typer.Option("--var", help="CI pipeline variable name to match rollback pipelines."),
    ] = DEFAULT_ROLLBACK_VAR,
    limit: Limit = 5,
    remote: Annotated[
        str,
        typer.Option("--remote", help="Upstream remote name for local repos."),
    ] = DEFAULT_REMOTE,
    provider: Annotated[
        ProviderOpt | None,
        typer.Option("--provider", help="Override remote host provider (github|gitlab)."),
    ] = None,
    fields: Fields = None,
    output: Output = None,
    as_json: Json = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Inspect recent rollback pipelines on the release branch (API and Web UI triggers)."""
    rows = get_rollback_status(
        repo=repo,
        branch=branch,
        var_name=var,
        limit=limit,
        remote=remote,
        provider=provider.value if provider else None,
    )
    fmt = _resolve_output_fmt(output, as_json)
    chosen = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    emit(rows, fmt, chosen)


@rollback_app.command("refs")
def rollback_refs(
    repo: Annotated[
        str | None,
        typer.Option("--repo", "-r", help="Local repo path (default: .) or GitHub/GitLab URL / owner/repo."),
    ] = None,
    kind: Annotated[
        RefKind,
        typer.Option("--kind", "-k", help="List recent tags or commits."),
    ] = RefKind.tags,
    limit: Limit = 20,
    provider: Annotated[
        ProviderOpt | None,
        typer.Option("--provider", help="Override remote host provider (github|gitlab)."),
    ] = None,
    fields: Fields = None,
    output: Output = None,
    as_json: Json = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """List recent tags or commits that can be targeted for a rollback."""
    rows = list_rollback_refs(
        repo=repo,
        kind=kind.value,
        limit=limit,
        provider=provider.value if provider else None,
    )
    fmt = _resolve_output_fmt(output, as_json)
    chosen = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    emit(rows, fmt, chosen)


# ── wt group (migrated from git-wt) ──────────────────────────────────────


@wt_app.command("start")
def wt_start(
    branch_name: Annotated[
        str | None, typer.Argument(help="Full branch name (positional, e.g. feat/123--add-login).")
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", autocompletion=_completions.complete_branch_names, help="Explicit branch name."),
    ] = None,
    type_: Annotated[
        str | None, typer.Option("--type", help="Branch type prefix (feat, fix, chore, docs, refactor).")
    ] = None,
    issue: Annotated[str | None, typer.Option("--issue", help="Issue/ticket id (folded into branch name).")] = None,
    slug: Annotated[str | None, typer.Option("--slug", help="Short description (folded into branch name).")] = None,
    link: Annotated[str | None, typer.Option("--link", help="GitHub/GitLab/Jira/Todoist issue URL.")] = None,
    base: Annotated[str | None, typer.Option("--base", help="Base branch (default: repo default).")] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Repo path (default: current directory).")] = None,
    ephemeral: Annotated[bool, typer.Option("--ephemeral", help="Create worktree in a temp dir.")] = False,
    resume: Annotated[
        str | None,
        typer.Option(
            "--resume", autocompletion=_completions.complete_branch_names, help="Resume existing branch/worktree."
        ),
    ] = None,
    on_dirty: Annotated[OnDirty | None, typer.Option("--on-dirty", help="How to handle a dirty base branch.")] = None,
    force: Annotated[bool, typer.Option("--force", help="Re-create the branch if it already exists locally.")] = False,
    output: Output = None,
    as_json: Json = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Create or resume a git worktree for a task."""
    resume_branch: str | None
    if resume == _RESUME_PICK:
        selected = _interactive_select_worktree(repo, hint="--resume <branch>")
        resume_branch = selected["branch"]
    else:
        resume_branch = resume

    result = start_task(
        repo_path=repo,
        branch=branch_name or branch,
        type_=type_,
        issue=issue,
        slug=slug,
        link=link,
        base=base,
        ephemeral=ephemeral,
        resume=resume_branch,
        on_dirty=on_dirty.value if on_dirty else None,
        force=force,
    )
    wt = str(result.get("worktree_path") or "")
    action = str(result.get("action") or "created")
    verb = {"resumed": "Resumed", "recreated": "Recreated"}.get(action, "Created")
    payload = {
        "message": f"{verb} worktree at: {wt}",
        "worktree_path": wt,
        "cd_command": f"cd {wt}",
        "branch": result.get("branch", ""),
        "base": result.get("base", ""),
        "action": action,
    }
    _emit_record(
        payload,
        _resolve_output_fmt(output, as_json),
        summary_lines=[payload["message"], payload["cd_command"]],
    )


@wt_app.command("finish")
def wt_finish(
    worktree: Annotated[
        Path | None,
        typer.Option("--worktree", autocompletion=_completions.complete_worktree_paths, help="Worktree path."),
    ] = None,
    base: Annotated[str | None, typer.Option("--base", help="PR target branch (default: repo default).")] = None,
    title: Annotated[str | None, typer.Option("--title", help="PR/MR title (default: derived from branch).")] = None,
    skip_tests: Annotated[bool, typer.Option("--skip-tests", help="Skip the auto-detected test run.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompts.")] = False,
    output: Output = None,
    as_json: Json = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Run tests, push the worktree branch, and open a draft PR/MR."""
    _ = yes
    wt_path = worktree
    if wt_path is None:
        selected = _interactive_select_worktree(None, hint="--worktree <path>")
        wt_path = Path(selected["path"])
    result = finish_task(wt_path, base=base, title=title, skip_tests=skip_tests)
    pr_url = result.get("pr_url", "none")
    payload = {
        "message": f"Pushed {result.get('branch', '')}, PR: {pr_url}",
        "branch": result.get("branch", ""),
        "pr_url": pr_url,
        "tests_ran": result.get("tests_ran"),
    }
    _emit_record(payload, _resolve_output_fmt(output, as_json), summary_lines=[payload["message"]])


@wt_app.command("cleanup")
def wt_cleanup(
    branch: Annotated[
        str | None,
        typer.Option("--branch", autocompletion=_completions.complete_branch_names, help="Branch to clean up."),
    ] = None,
    repo: Annotated[Path | None, typer.Option("--repo", help="Repo path (default: current directory).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Remove even if PR/MR is open or directory is stale.")] = False,
    delete_branch: Annotated[
        bool, typer.Option("--delete-branch", help="Also delete local and remote branch.")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview cleanup actions without mutating.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompts.")] = False,
    output: Output = None,
    as_json: Json = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Remove a worktree and optionally delete its local and remote branch."""
    target_branch = branch
    if target_branch is None:
        selected = _interactive_select_worktree(repo, hint="--branch <name>")
        target_branch = selected["branch"]

    if force or yes:
        confirmed: bool | Callable[[str], bool] | None = True
    elif _is_interactive():
        confirmed = _confirm_tty
    else:
        confirmed = None

    result = cleanup_task(
        repo_path=repo,
        branch=target_branch,
        force=force,
        delete_branch=delete_branch,
        dry_run=dry_run,
        confirm=confirmed,
    )
    actions = result.get("actions", [])
    msg = "; ".join(actions) if actions else f"No worktree found for branch '{target_branch}'"
    payload = {"message": msg, "branch": target_branch, "actions": actions, "dry_run": dry_run}
    _emit_record(payload, _resolve_output_fmt(output, as_json), summary_lines=[msg])


@wt_app.command("list")
def wt_list(
    repo: Annotated[Path | None, typer.Option("--repo", help="Repo path (default: current directory).")] = None,
    fields: Fields = None,
    limit: Annotated[int, typer.Option(min=0, help="max rows (0 = all)")] = 0,
    output: Output = None,
    as_json: Json = False,
    as_csv: Csv = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """List worktrees for a repository."""
    worktrees = GitRepo(repo).worktree_paths()
    if limit:
        worktrees = worktrees[:limit]
    fmt = _resolve_output_fmt(output, as_json, as_csv)
    chosen = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    if fmt == "json":
        emit(worktrees, "json", chosen)
        return
    rows = [
        {
            "branch": wt.get("branch") or "(detached)",
            "path": wt.get("path", ""),
            "head": (wt.get("head") or "")[:7],
            "bare": bool(wt.get("bare")),
        }
        for wt in worktrees
    ]
    if fmt == "csv" and not chosen:
        chosen = ["branch", "path"]
    emit(rows, fmt, chosen)


# ── completions group ────────────────────────────────────────────────────


@completions_app.command("show")
def completions_show(
    shell: Annotated[Shell, typer.Argument(help="bash | zsh | fish")],
    no_color: NoColor = False,
) -> None:
    """Print a shell completion script to stdout."""
    script = _completions.get_completion_script(shell.value)
    print(script, end="" if script.endswith("\n") else "\n")


@completions_app.command("install")
def completions_install(
    shell: Annotated[Shell | None, typer.Argument(help="bash | zsh | fish (omit to detect from $SHELL).")] = None,
    dest: Annotated[Path | None, typer.Option("--dest", help="Override target completion file path.")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompt.")] = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Install completion by dropping a script into your shell's autoload directory."""
    resolved = shell.value if shell else _completions.detect_shell()
    if resolved is None:
        raise CliError(
            f"could not detect a supported shell from $SHELL={os.environ.get('SHELL', '')!r}",
            "usage",
            "pass shell explicitly: bash|zsh|fish",
            2,
        )
    target = Path(dest).expanduser() if dest else _completions.completion_drop_path(resolved)
    if _is_interactive() and not yes:
        if not _confirm_tty(f"Write {PROG} completion for {resolved} to {target}?"):
            raise CliError("aborted — completion not installed", "aborted", "", 1)
    path, changed = _completions.install_completion(resolved, dest=dest)
    if not os.environ.get("GITSMITH_QUIET"):
        status = "installed" if changed else "already up to date"
        print(f"{PROG} {resolved} completion {status}: {path}", file=sys.stderr)


# ── root leaves: doctor & schema ─────────────────────────────────────────


@app.command("doctor")
def doctor_cmd(
    as_json: Annotated[bool, typer.Option("--json", help="single-line status dict (cli-hub contract)")] = False,
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Self-check: prints 'status: ok|missing' (exit 0|1); stale is never emitted."""
    raise SystemExit(doctor_run(as_json))


@app.command("schema")
def schema_cmd(
    verbose: Verbose = False,
    quiet: Quiet = False,
    no_input: NoInput = False,
    no_color: NoColor = False,
) -> None:
    """Dump machine-readable CLI command & parameter schema JSON (agent introspection)."""
    import typer.main

    root = typer.main.get_command(app)
    commands: dict = {}

    def _param_option_name(p: object) -> str:
        if getattr(p, "param_type_name", "") != "option":
            return str(getattr(p, "name", ""))
        opts = list(getattr(p, "opts", ()))
        for opt in opts:
            if str(opt).startswith("--"):
                return str(opt)
        return str(opts[0]) if opts else f"--{str(getattr(p, 'name', '')).replace('_', '-')}"

    def walk(prefix: str, cmd: object) -> None:
        subs = getattr(cmd, "commands", None)
        if subs is None:
            params = [p for p in getattr(cmd, "params", []) if not getattr(p, "hidden", False)]
            commands[prefix] = [
                {
                    "option": _param_option_name(p),
                    "type": getattr(getattr(p, "type", None), "name", "string"),
                    "required": bool(getattr(p, "required", False)),
                    "help": getattr(p, "help", "") or "",
                }
                for p in params
            ]
            return
        for name, sub in subs.items():
            walk(f"{prefix} {name}" if prefix else name, sub)

    walk("", root)
    print(json.dumps({"name": PROG, "version": __version__, "commands": commands}, indent=2))


# ── Help catalog registration ────────────────────────────────────────────

register_help_catalog(
    workflows=(
        (
            "Rollback Release",
            "gitsmith rollback refs --repo <path|url> -> gitsmith rollback apply <ref> --dry-run "
            "-> gitsmith rollback apply <ref> --yes",
        ),
        (
            "Worktree Task",
            "gitsmith wt start --type feat --issue 42 --slug add-login -> gitsmith wt finish "
            "-> gitsmith wt cleanup --branch feat/42--add-login --delete-branch",
        ),
        ("Health & Setup", "gitsmith doctor --json -> gitsmith completions install --yes"),
    ),
    panel_order=("Tool Groups", "System"),
    contract_gotchas=(
        (
            "Output:",
            "stdout = data only; logs, prompts, and errors -> stderr. Pass --output table|json|csv|tsv or --json.",
        ),
        (
            "Non-TTY safety:",
            "never blocks on stdin; pass --yes on destructive/remote mutations or --dry-run to preview.",
        ),
        (
            "Help mode:",
            "-h/--help prints agent-friendly full help; -hc/--help-compact prints compact human help "
            "(override via GITSMITH_HELP).",
        ),
        (
            "Exit codes:",
            "0=success | 1=error (fix via stderr hint) | 2=usage (run --help) | "
            "3=network (check connectivity/auth) | 130=interrupted.",
        ),
    ),
    group_meta={
        "rollback": GroupMeta(
            summary=(
                "Trigger and inspect branchless release rollback pipelines on master/main via CI variables "
                "(GitLab pipeline API / GitHub workflow_dispatch)."
            ),
            workflow="gitsmith rollback refs -> gitsmith rollback apply <ref> --dry-run -> gitsmith rollback status",
        ),
        "wt": GroupMeta(
            summary="Create, finish, list, and clean up isolated git worktrees (migrated from git-wt).",
            workflow="gitsmith wt start -> gitsmith wt finish -> gitsmith wt cleanup",
        ),
        "completions": GroupMeta(
            summary="Generate or install file-drop shell completion scripts (bash, zsh, fish).",
            workflow="gitsmith completions show bash | gitsmith completions install --yes",
        ),
    },
    help_meta={
        # Root panels for groups
        "rollback": HelpMeta(summary="Release rollback commands.", panel="Tool Groups", safety=("mutates-remote",)),
        "wt": HelpMeta(summary="Git worktree lifecycle commands.", panel="Tool Groups", safety=("mutates-local",)),
        "completions": HelpMeta(summary="Shell completion commands.", panel="System", safety=("read-only",)),
        # Root leaves
        "doctor": HelpMeta(
            summary="Health check (prints status: ok|missing; checks git, deps, gh/glab).",
            panel="System",
            safety=("read-only",),
            key_flags="--json",
            output_shape="status: ok|missing (+ optional gh/glab status); JSON dict with --json",
            examples=("gitsmith doctor", "gitsmith doctor --json"),
        ),
        "schema": HelpMeta(
            summary="Dump machine-readable CLI command and parameter schema JSON.",
            panel="System",
            safety=("read-only",),
            output_shape="JSON object {name, version, commands}",
            examples=("gitsmith schema",),
        ),
        # rollback leaves
        "rollback apply": HelpMeta(
            summary="Trigger a branchless rollback pipeline on the release branch with ROLLBACK_VERSION.",
            safety=("mutates-remote",),
            required="[ref] (required in non-TTY; interactive picker on TTY)",
            key_flags=(
                "--repo/-r, --branch/-b, --var, --remote, --provider, "
                "--workflow/-w, --raw, --dry-run, --yes/-y, --output/-o"
            ),
            constraints=(
                "Auto-detects release branch (master vs main; never assumes default branch 'develop'); "
                "fails if both exist unless --branch is passed; non-TTY requires --yes or --dry-run."
            ),
            output_shape=(
                "Summary or JSON record {status, dry_run, provider, repo, release_branch, target_ref, "
                "target_sha, var_name, raw, pipeline_id, pipeline_status, web_url, payload, actions}"
            ),
            env_vars="GITSMITH_OUTPUT",
            examples=(
                "gitsmith rollback apply v1.4.2 --dry-run",
                "gitsmith rollback apply v1.4.2 --repo https://gitlab.com/group/app --yes --json",
            ),
        ),
        "rollback status": HelpMeta(
            summary="Inspect recent rollback pipelines on the release branch (API and Web UI triggers).",
            safety=("read-only",),
            key_flags="--repo/-r, --branch/-b, --var, --limit, --remote, --provider, --fields, --output/-o, --json",
            output_shape="Rows {pipeline_id, status, source, branch, rollback_version, created_at, web_url}",
            env_vars="GITSMITH_OUTPUT",
            examples=(
                "gitsmith rollback status --json",
                "gitsmith rollback status --repo https://gitlab.com/group/app --limit 10",
            ),
        ),
        "rollback refs": HelpMeta(
            summary="List recent tags or commits available as rollback targets.",
            safety=("read-only",),
            key_flags="--repo/-r, --kind tags|commits, --limit, --provider, --fields, --output/-o, --json",
            output_shape="Rows {kind, ref, sha, date, subject} (commits also include author)",
            env_vars="GITSMITH_OUTPUT",
            examples=(
                "gitsmith rollback refs --kind tags --limit 10",
                "gitsmith rollback refs --repo owner/repo --kind commits --json",
            ),
        ),
        # wt leaves
        "wt start": HelpMeta(
            summary="Create or resume a git worktree for a task (supports --link for GitHub/GitLab/Jira/Todoist).",
            safety=("mutates-local",),
            required="<branch_name> | --branch | --type/--issue/--slug | --link | --resume",
            key_flags="--base, --repo, --ephemeral, --resume, --on-dirty, --force, --output/-o, --json",
            constraints="Dirty base branch requires --on-dirty <stash|commit|push|ignore>.",
            output_shape="Record {message, worktree_path, cd_command, branch, base, action}",
            env_vars="GITSMITH_OUTPUT",
            examples=(
                "gitsmith wt start --type feat --issue 42 --slug add-login",
                "gitsmith wt start --resume feat/42--add-login",
            ),
        ),
        "wt finish": HelpMeta(
            summary="Run auto-detected tests, push the worktree branch, and open a draft PR/MR via gh/glab.",
            safety=("mutates-remote",),
            key_flags="--worktree, --base, --title, --skip-tests, --yes/-y, --output/-o, --json",
            constraints="Non-TTY requires --worktree <path>.",
            output_shape="Record {message, branch, pr_url, tests_ran}",
            env_vars="GITSMITH_OUTPUT",
            examples=("gitsmith wt finish --worktree ~/dev/worktrees/app/feat/42--add-login --skip-tests",),
        ),
        "wt cleanup": HelpMeta(
            summary="Remove a worktree and optionally delete its local and remote branch.",
            safety=("mutates-local", "destructive"),
            key_flags="--branch, --repo, --force, --delete-branch, --dry-run, --yes/-y, --output/-o, --json",
            constraints="Refuses removing worktree with an open PR/MR unless --force or --yes is passed.",
            output_shape="Record {message, branch, actions, dry_run}",
            env_vars="GITSMITH_OUTPUT",
            examples=("gitsmith wt cleanup --branch feat/42--add-login --delete-branch --dry-run",),
        ),
        "wt list": HelpMeta(
            summary="List worktrees for a git repository.",
            safety=("read-only",),
            key_flags="--repo, --fields, --limit, --output/-o, --json, --csv",
            output_shape="Rows {branch, path, head, bare} (JSON includes full head SHA + detached)",
            env_vars="GITSMITH_OUTPUT",
            examples=("gitsmith wt list", "gitsmith wt list --output json"),
        ),
        # completions leaves
        "completions show": HelpMeta(
            summary="Print shell completion script to stdout.",
            safety=("read-only",),
            required="<shell> (bash|zsh|fish)",
            output_shape="Shell completion script text",
            examples=("gitsmith completions show bash",),
        ),
        "completions install": HelpMeta(
            summary="Install completion script into the shell's autoload directory (idempotent).",
            safety=("mutates-local", "idempotent"),
            key_flags="--dest, --yes/-y",
            examples=("gitsmith completions install bash --yes",),
        ),
    },
)


def _normalize_bare_resume(argv: list[str]) -> list[str]:
    """Rewrite a value-less --resume into the interactive-pick sentinel."""
    out: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--resume":
            nxt = argv[i + 1] if i + 1 < len(argv) else None
            if nxt is None or (nxt.startswith("-") and nxt != "-"):
                out.append(f"--resume={_RESUME_PICK}")
                i += 1
                continue
        out.append(tok)
        i += 1
    return out


def main() -> None:
    """Console entry: envelope errors for agents (non-TTY/--json), plain + hint for humans."""
    if "--resume" in sys.argv[1:]:
        sys.argv[1:] = _normalize_bare_resume(sys.argv[1:])
    try:
        app(standalone_mode=False)
    except (_ClickExit, typer.Exit) as e:
        raise SystemExit(getattr(e, "exit_code", 0)) from e
    except NoArgsIsHelpError:
        fail("no command given", "usage", "run with --help for usage", 2)
    except UsageError as e:
        fail(f"{e}".strip() or "invalid usage", "usage", "run with --help for usage", 2)
    except ClickException as e:
        fail(f"{e}".strip() or "error", "error", "run with --help", 2)
    except (typer.Abort, _ClickAbort, EOFError):
        fail("aborted", "aborted", "", 1)
    except CliError as e:
        fail(str(e), e.code, e.hint, e.status)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as e:
        if os.environ.get("GITSMITH_VERBOSE"):
            import traceback

            traceback.print_exc(file=sys.stderr)
        fail(str(e) or repr(e), "error", "re-run with -v for a traceback", 1)
