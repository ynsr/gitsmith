# Commands, architecture, and module map for AI agents working on gitsmith.

Primary audience: Humans + AI agents — stdout carries data only (`--output table|json|csv|tsv`, `--json`), non-TTY never blocks (`--yes`/`--dry-run` required on mutations).

## Build / test / run

```bash
uv sync        # .venv with locked deps
make check     # ruff + mypy + pytest + scripts/verify-cli
uv run pytest -q
```

All tests pass offline — local git e2e uses `tmp_path` bare remotes and `gh`/`glab` APIs are mocked; never hit real remote repos in tests.

## Architecture

1. `cli.py` — Typer root app (`RichHelpGroup`) with `rollback` (`apply|status|refs`), `wt` (`start|finish|cleanup|list`), `completions` (`show|install`), `doctor`, and `schema`; `main()` wraps exceptions into the stderr error envelope.
2. `rollback.py` — Target URL/path parser, self-hosted `gh`/`glab` provider detector, release-branch (`master`/`main`) auto-detection, and zero-clone GitLab (`glab api`) / GitHub (`gh api`) branchless rollback pipeline triggering & status inspection.
3. `worktree.py` — Worktree lifecycle (`start_task`, `finish_task`, `cleanup_task`) and branch naming, migrated from `git-wt`.
4. `git_utils.py` & `link_utils.py` — Subprocess wrappers (`_run_git`, `_run_cmd`), `GitRepo`, host CLI detection, and Jira/GitHub/GitLab/Todoist issue link parsing.
5. `output.py` — `CliError`, `emit()` (table/json/csv/tsv), and `fail()` (stderr JSON envelope for non-TTY/`--json`, plain line + hint for humans).
6. `cli_help.py` — Recursive agent-grade help engine (`-h`/`--help` full, `-hc`/`--help-compact`, `--help-json`, `GITSMITH_HELP`).
7. `completions.py` — File-drop shell completions (`bash`/`zsh`/`fish`) and offline local git autocompletion callbacks.
8. `doctor.py` — Status-only self-check (`status: ok|missing`, never `stale`; `cli-hub` contract).

## Conventions

- Built with `building-cli-tools` (`python-project` tier).
- stdout data only; logs, prompts, and errors go to stderr.
- Exit codes: `0` success, `1` error, `2` usage, `3` network, `130` interrupted.
- Never read or pass secrets via CLI flags; host detection reads only host keys from `gh`/`glab` configs.

## CLI Help Contract

- `-h` / `--help` prints the plain-text agent-friendly `full` man-page; `-hc` / `--help-compact` (or `--help --compact`) prints the user-friendly `compact` help. Also support `--help-json` at root and subcommands. Override default mode with `GITSMITH_HELP=full|compact`.
- Strict `full` section order (recursive & root-deduped): root (`NAME:` + `USAGE:` → `WORKFLOWS` → `COMMANDS` → `CONTRACT & GOTCHAS` with inline recovery hints in `Exit codes:`), group at any depth (`NAME:` + `USAGE:` → `SUBCOMMANDS` with child groups as 2-line stubs), leaf at any depth (`NAME:` + `USAGE:` → `SAFETY:` [+ `| CONSTRAINTS:`] → optional `INPUT:` → optional `OUTPUT:` → optional `ENV:` → `ARGUMENTS`/`OPTIONS` excluding `-h/--help` and root global flags → `EXAMPLES:`). Omit duplicated root `EXIT CODES:` on groups/leaves unless command-specific.
- One block per command: every direct subcommand gets its own entry in root `COMMANDS` / group `SUBCOMMANDS`, generated from the command tree/metadata (never hand-written, never merged as `a / b`, never omitted); root `COMMANDS` enforced by `scripts/verify-cli` check `1e`, group `SUBCOMMANDS` by unit tests.
- Line/char budgets: root ≤120 lines / ≤12,000 chars, group ≤80 lines / ≤6,500 chars, leaf ≤55 lines / ≤4,500 chars. Any change adding/modifying commands, flags, workflows, or constraints MUST update `register_help_catalog` in `src/gitsmith/cli.py` with sanitized examples and pass `pytest` + `scripts/verify-cli`.

## AI Rules Architecture

- `.agents/rules/` holds relative symlinks to nested `AGENTS.md` guides (single sources of truth).
- Scoped guides carry `trigger: glob` + `globs:` frontmatter; every nested `AGENTS.md` (except root index and `vendored/`) needs a matching symlink plus ≤12,000 chars per file including root — enforced by `tests/test_ai_rules.py` (skips until the first nested scope lands).
