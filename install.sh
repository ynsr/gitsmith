#!/usr/bin/env bash
# Install gitsmith: uv-managed editable tool + completion file-drop + cli-hub register. Idempotent.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
TOOL="gitsmith"
command -v uv >/dev/null || { echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 1; }

echo "==> Installing $TOOL (editable; re-run to refresh)..."
uv tool install --force --editable "$REPO_DIR"
TOOL_BIN="$(command -v "$TOOL" || echo "$HOME/.local/bin/$TOOL")"

# Completion file-drop (typer-generated scripts; pairs with uninstall.sh).
mkdir -p "$HOME/.local/share/bash-completion/completions" "$HOME/.config/fish/completions" "$HOME/.local/share/zsh/site-functions"
"$TOOL_BIN" completions show bash > "$HOME/.local/share/bash-completion/completions/$TOOL"
"$TOOL_BIN" completions show fish > "$HOME/.config/fish/completions/$TOOL.fish"
"$TOOL_BIN" completions show zsh  > "$HOME/.local/share/zsh/site-functions/_$TOOL"
echo "zsh: add  fpath=(\"$HOME/.local/share/zsh/site-functions\" \$fpath)  BEFORE compinit in ~/.zshrc"

# ── Register with cli-hub (best-effort; never fails the install) ─────────────
if command -v cli-hub &>/dev/null; then
    REPO="$(git -C "$REPO_DIR" remote get-url origin 2>/dev/null || true)"
    cli-hub register "$TOOL" \
        --version "$("$TOOL_BIN" --version 2>/dev/null | grep -m1 -oE '[0-9]+(\.[0-9]+)+')" \
        --description "Unified git CLI toolkit: worktree isolation and release rollbacks." \
        --group "git" \
        --source-path "$REPO_DIR" \
        ${REPO:+--repo "$REPO"} \
        --uninstall "$REPO_DIR/uninstall.sh" \
        --reinstall "$REPO_DIR/install.sh" \
        --yes || true
fi

echo "==> Done. Try: $TOOL --help"
