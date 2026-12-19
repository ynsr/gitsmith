# gitsmith

Unified git CLI toolkit for humans and AI agents: release rollbacks (`rollback`) and isolated git worktree workflows (`wt`, migrated from `git-wt`).

Primary audience: Humans + AI agents (stdout carries data only; logs, prompts, and error envelopes go to stderr; `-h`/`--help` prints full agent-friendly reference and `-hc`/`--help-compact` prints a concise human summary).

## Install

```bash
./install.sh     # uv tool install --editable . + shell completions + cli-hub register
./uninstall.sh   # reverses everything install.sh created
```

Requires Python 3.12+, `uv`, and `git` (`gh` and `glab` are optional for remote URL rollback APIs and PR/MR creation).

## Usage

### Release Rollback (`gitsmith rollback`)

Point `hotfix/rollback` (or `--branch <name>`) at a previous tag or commit SHA and push upstream — works on both local git repos (without touching your working tree by default) and remote GitHub/GitLab URLs (via `gh api` / `glab api`, zero clone):

```bash
# Inspect current rollback branch state
gitsmith rollback status
gitsmith rollback status --repo https://github.com/org/app --json

# List recent tags or commits to roll back to (includes boolean `skip_ci` column)
gitsmith rollback refs --kind tags --limit 10
gitsmith rollback refs --repo https://gitlab.com/group/app --kind commits

# Preview rollback plan (never mutates)
gitsmith rollback apply v1.4.2 --dry-run

# Apply rollback interactively (TTY confirmation) or non-interactively (--yes)
gitsmith rollback apply v1.4.2 --yes
gitsmith rollback apply v1.4.2 --repo https://github.com/org/app --force --yes --json

# Control explicit CI triggering (auto|always|never; default: auto) and GitHub workflows
gitsmith rollback apply v1.4.2 --ci always --yes
gitsmith rollback apply v1.4.2 --repo https://github.com/org/app -w deploy.yml -w smoke.yml --yes

# Omit <ref> in a TTY to pick from recent tags/commits interactively
gitsmith rollback apply --repo https://gitlab.com/group/app
```

### Worktree Isolation (`gitsmith wt`)

```bash
gitsmith wt start --type feat --issue 42 --slug add-login
gitsmith wt start --resume feat/42--add-login
gitsmith wt finish --worktree ~/dev/worktrees/app/feat/42--add-login --skip-tests
gitsmith wt cleanup --branch feat/42--add-login --delete-branch --dry-run
gitsmith wt list --output json
```

### Diagnostics, Schema & Completions

```bash
gitsmith doctor --json
gitsmith schema
gitsmith completions show bash
gitsmith completions install --yes
```

## Caveats

- `rollback apply` refuses to overwrite an existing remote rollback branch unless `--force` is passed.
- On GitLab with `--force`, `gitsmith` deletes and recreates the branch via `glab api`; protected branches are refused with an actionable hint (never auto-unprotected).
- For self-hosted domains not ending in `github.com`/`gitlab.com`, `gitsmith` checks configured `glab`/`gh` hosts automatically or accepts `--provider github|gitlab`.
- Local `rollback apply` leaves your `HEAD` and working tree untouched by default; pass `--checkout` to switch to the rollback branch (refuses if working tree is dirty).
- **CI triggering (`--ci auto|always|never`, default `auto`):** Under `auto`, `rollback apply` explicitly triggers CI after pushing when the full commit message contains a skip-CI directive (GitLab: `[skip ci]`, `[ci skip]`; GitHub: `[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]`, `[actions skip]`, `skip-checks: true`) or when `--force` re-pushes the same SHA. Use `--ci always` to force a trigger (e.g. for path-filtered commits) or `--ci never` to skip it.
  - **GitLab:** Calls `POST /pipeline` for the rollback branch (note: `CI_PIPELINE_SOURCE` is `"api"`, not `"push"`).
  - **GitHub:** Dispatches workflows passed via repeatable `--workflow` / `-w` (file name or ID), or auto-discovers active workflows declaring `workflow_dispatch` at the target commit when omitted.
  - **Local repos:** Resolves the GitHub/GitLab host from the remote URL to run the same trigger after `git push`.
- **Partial failure (exit code `4`):** If the rollback branch is pushed successfully but triggering CI fails (or the remote host/workflows cannot be resolved), `gitsmith` exits with code `4`, emits the full record (`status: "partial"`, `branch_pushed: true`, `ci_error`, `ci_hint`) on stdout, and prints the error and retry hint to stderr.
- **`skip_ci` in `rollback refs`:** Each row includes a boolean `skip_ci` indicator (and the interactive TTY picker marks flagged entries with `[skip ci]`). GitHub `--kind tags` always reports `false` because the GitHub tags API omits commit messages.

## Verify

```bash
make check
```
