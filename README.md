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

Trigger a branchless rollback pipeline on the release branch (`master` or `main`, auto-detected) via CI pipeline variables (`ROLLBACK_VERSION` by default) — works on both local git repos (resolving the remote URL from `origin`) and remote GitHub/GitLab URLs (via `glab api` / `gh api`, zero clone):

```bash
# Inspect recent rollback pipelines (API and Web UI triggers)
gitsmith rollback status
gitsmith rollback status --repo https://gitlab.com/group/app --json

# List recent tags or commits to roll back to
gitsmith rollback refs --kind tags --limit 10
gitsmith rollback refs --repo https://gitlab.com/group/app --kind commits

# Preview rollback pipeline API call & JSON payload (never mutates)
gitsmith rollback apply v1.4.2 --dry-run

# Trigger rollback interactively (TTY confirmation) or non-interactively (--yes)
gitsmith rollback apply v1.4.2 --yes
gitsmith rollback apply v1.4.2 --repo https://gitlab.com/group/app --yes --json

# Pass an explicit Harbor/image tag without git ref lookup (--raw) or override branch/var
gitsmith rollback apply 3.2.229-4e05ccb4 --raw --yes
gitsmith rollback apply v1.4.2 --branch main --var ROLLBACK_VERSION --yes
gitsmith rollback apply v1.4.2 --repo https://github.com/org/app -w rollback.yml --yes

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

- **Release branch detection:** When `--branch` is omitted, `gitsmith` probes for `master` and `main` (never blindly using the repo's default branch, since repos often use `develop` as default). If both exist, pass `--branch` explicitly.
- **GitLab:** Calls `glab api --method POST -H "Content-Type: application/json" --input - projects/<id>/pipeline` with `{"ref": "<branch>", "variables": [{"key": "ROLLBACK_VERSION", "value": "<ref>"}]}`.
- **GitHub:** Dispatches workflows passed via repeatable `--workflow` / `-w`, or auto-discovers active workflows declaring `workflow_dispatch` on the release branch, passing `inputs: {"ROLLBACK_VERSION": "<ref>"}`.
- **Raw image tags (`--raw`):** Pass `--raw` to send an explicit Harbor/container tag (e.g. `3.2.229-4e05ccb4`) without resolving it as a git ref.
- **Status (`rollback status`):** Inspects recent pipelines on the release branch across all trigger sources (both `api` and `web` UI) by checking pipeline variables for `ROLLBACK_VERSION` on GitLab (or `workflow_dispatch` runs on GitHub).
- For self-hosted domains not ending in `github.com`/`gitlab.com`, `gitsmith` checks configured `glab`/`gh` hosts automatically or accepts `--provider github|gitlab`.

## Verify

```bash
make check
```
