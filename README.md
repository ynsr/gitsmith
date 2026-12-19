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

# List recent tags or commits to roll back to
gitsmith rollback refs --kind tags --limit 10
gitsmith rollback refs --repo https://gitlab.com/group/app --kind commits

# Preview rollback plan (never mutates)
gitsmith rollback apply v1.4.2 --dry-run

# Apply rollback interactively (TTY confirmation) or non-interactively (--yes)
gitsmith rollback apply v1.4.2 --yes
gitsmith rollback apply v1.4.2 --repo https://github.com/org/app --force --yes --json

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

## Verify

```bash
make check
```
