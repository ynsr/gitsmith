"""Agent-grade rich --help / -h engine (agent-friendly full vs user-friendly compact)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass

try:
    import click  # type: ignore[import-not-found]
except ImportError:  # typer >= 0.27 vendors click at typer._click
    from typer import _click as click  # type: ignore[no-redef]
import typer.core

_GROUP_TYPES = tuple(t for t in (getattr(click, "Group", None), typer.core.TyperGroup) if isinstance(t, type))
_ARG_TYPE = getattr(click, "Argument", typer.core.TyperArgument)

COMPACT_TIP = "Tip: pass --help (or -h) for full agent-friendly reference."
ALLOWED_SAFETY_TAGS = frozenset(
    {
        "read-only",
        "mutates-local",
        "mutates-remote",
        "destructive",
        "invokes-harness",
        "idempotent",
    }
)

_DIRECT_HELP_FLAGS = {"--help-compact": "compact", "-hc": "compact", "--help-json": "json"}
_MODIFIER_FLAGS = {"--full": "full", "--compact": "compact", "--concise": "compact"}


@dataclass(frozen=True)
class HelpMeta:
    summary: str
    panel: str = "Commands"
    safety: tuple[str, ...] = ("read-only",)
    required: str = "none"
    key_flags: str = "none"
    constraints: str = "none"
    examples: tuple[str, ...] = ()
    extra_exit_codes: str = ""
    output_shape: str = ""
    env_vars: str = ""


@dataclass(frozen=True)
class GroupMeta:
    summary: str
    workflow: str = ""
    extra_exit_codes: str = ""


_DEFAULT_GLOBAL_OPTIONS = frozenset(
    {
        "-h",
        "--help",
        "-hc",
        "--help-compact",
        "--help-json",
        "--version",
        "--no-color",
        "--no-input",
        "-v",
        "--verbose",
        "-q",
        "--quiet",
    }
)

_CATALOG: dict[str, object] = {
    "workflows": (),
    "panel_order": (),
    "contract_gotchas": (),
    "group_meta": {},
    "help_meta": {},
    "global_options": _DEFAULT_GLOBAL_OPTIONS,
}


def register_help_catalog(
    workflows: tuple[tuple[str, str], ...],
    panel_order: tuple[str, ...],
    contract_gotchas: tuple[tuple[str, str], ...],
    group_meta: dict[str, GroupMeta],
    help_meta: dict[str, HelpMeta],
    global_options: frozenset[str] | None = None,
) -> None:
    _CATALOG["workflows"] = workflows
    _CATALOG["panel_order"] = panel_order
    _CATALOG["contract_gotchas"] = contract_gotchas
    _CATALOG["group_meta"] = group_meta
    _CATALOG["help_meta"] = help_meta
    if global_options is not None:
        _CATALOG["global_options"] = global_options


def preprocess_help_args(args: list[str]) -> tuple[list[str], str | None]:
    """Extract help-mode flags before bare `--`, rewriting -hc/--help-compact/--help-json."""
    head = args[: args.index("--")] if "--" in args else args
    has_help_intent = any(t in ("-h", "--help") or t in _DIRECT_HELP_FLAGS for t in head)
    cleaned: list[str] = []
    mode: str | None = None
    for idx, tok in enumerate(args):
        if tok == "--":
            cleaned.extend(args[idx:])
            break
        if tok in _DIRECT_HELP_FLAGS:
            mode = _DIRECT_HELP_FLAGS[tok]
            if "--help" not in cleaned and "-h" not in cleaned:
                cleaned.append("--help")
            continue
        if has_help_intent and tok in _MODIFIER_FLAGS:
            mode = _MODIFIER_FLAGS[tok]
            continue
        cleaned.append(tok)
    return cleaned, mode


def resolve_help_mode(
    ctx: click.Context,
    env: Mapping[str, str] | None = None,
    is_tty: bool | None = None,
) -> str:
    """Precedence: explicit flag > GITSMITH_HELP > CLI_HELP_MODE > default 'full'."""
    explicit = ctx.find_root().meta.get("help_mode")
    if explicit in {"full", "compact", "json"}:
        return explicit
    environ = env if env is not None else os.environ
    for var in ("GITSMITH_HELP", "CLI_HELP_MODE"):
        val = (environ.get(var) or "").strip().lower()
        if val in {"full", "compact"}:
            return val
    return "full"


def _is_group(cmd: click.Command) -> bool:
    return isinstance(cmd, _GROUP_TYPES)


def _is_argument(p: click.Parameter) -> bool:
    return getattr(p, "param_type_name", None) == "argument" or isinstance(p, _ARG_TYPE)


def _param_label(p: click.Parameter) -> str:
    if _is_argument(p):
        return f"<{p.name}>" if p.required else f"[{p.name}]"
    opts = "/".join(list(p.opts) + list(p.secondary_opts))
    if not getattr(p, "is_flag", False):
        opts = f"{opts} <{getattr(p.type, 'name', 'value')}>"
    return opts


def _render_command_block(name: str, meta: HelpMeta | None, fallback_help: str) -> list[str]:
    summary = meta.summary if meta else ((fallback_help.splitlines() or [""])[0])
    if not meta:
        return [f"  {name} — {summary}"]
    lines = [f"  {name} [{', '.join(meta.safety)}] — {summary}"]
    parts = []
    if meta.required and meta.required != "none":
        parts.append(f"req: {meta.required}")
    if meta.key_flags and meta.key_flags != "none":
        parts.append(f"flags: {meta.key_flags}")
    if meta.constraints and meta.constraints != "none":
        parts.append(f"note: {meta.constraints}")
    if parts:
        lines.append(f"    {' | '.join(parts)}")
    if meta.examples:
        lines.append(f"    ex: {' ; '.join(meta.examples)}")
    return lines


def format_root_full(group: click.Group, ctx: click.Context) -> str:
    help_meta: dict[str, HelpMeta] = _CATALOG["help_meta"]  # type: ignore[assignment]
    group_meta: dict[str, GroupMeta] = _CATALOG["group_meta"]  # type: ignore[assignment]
    workflows: tuple[tuple[str, str], ...] = _CATALOG["workflows"]  # type: ignore[assignment]
    panel_order: tuple[str, ...] = _CATALOG["panel_order"]  # type: ignore[assignment]
    contract: tuple[tuple[str, str], ...] = _CATALOG["contract_gotchas"]  # type: ignore[assignment]

    prog = ctx.info_name or "gitsmith"
    out = [
        f"NAME: {prog} — {((group.help or '').splitlines() or [''])[0]}",
        f"USAGE: {prog} [GLOBAL OPTIONS] COMMAND [ARGS]...  "
        "(global: --version, -h/--help, -hc/--help-compact, -v/--verbose, -q/--quiet, --no-input, --no-color)",
    ]
    if workflows:
        out.extend(["", "WORKFLOWS"])
        for idx, (title, chain) in enumerate(workflows, 1):
            out.append(f"  {idx}. {title}: {chain}")

    by_panel: dict[str, list[tuple[str, click.Command]]] = {p: [] for p in panel_order}
    other: list[tuple[str, click.Command]] = []
    for name in group.list_commands(ctx):
        sub = group.get_command(ctx, name)
        if sub is None or sub.hidden:
            continue
        meta = help_meta.get(name)
        panel = meta.panel if meta else ""
        (by_panel[panel] if panel in by_panel else other).append((name, sub))

    out.extend(["", "COMMANDS"])
    for panel in [*panel_order, *(["Other"] if other else [])]:
        items = by_panel.get(panel, other if panel == "Other" else [])
        if not items:
            continue
        out.append(f"  [{panel}]")
        for name, sub in items:
            if _is_group(sub):
                gmeta = group_meta.get(name)
                summary = gmeta.summary if gmeta else ((sub.help or "").splitlines() or [""])[0]
                out.append(f"  {name} (group) — {summary}  (details: {prog} {name} --help)")
                if gmeta and gmeta.workflow:
                    out.append(f"    flow: {gmeta.workflow}")
            else:
                out.extend(_render_command_block(name, help_meta.get(name), sub.help or ""))
        out.append("")

    if contract:
        out.append("CONTRACT & GOTCHAS")
        out.extend(f"  {k:<12} {v}" for k, v in contract)
    return "\n".join(out).rstrip() + "\n"


def _collect_group_leaves(group: click.Group, ctx: click.Context, prefix: str) -> list[str]:
    out: list[str] = []
    for name in group.list_commands(ctx):
        sub = group.get_command(ctx, name)
        if sub is None or sub.hidden:
            continue
        full = f"{prefix} {name}".strip()
        sctx = click.Context(sub, info_name=name, parent=ctx)
        if _is_group(sub):
            out.extend(_collect_group_leaves(sub, sctx, full))
        else:
            out.append(name if not prefix else full)
    return out


def format_group_full(group: click.Group, ctx: click.Context, path: str) -> str:
    help_meta: dict[str, HelpMeta] = _CATALOG["help_meta"]  # type: ignore[assignment]
    group_meta: dict[str, GroupMeta] = _CATALOG["group_meta"]  # type: ignore[assignment]
    gmeta = group_meta.get(path)
    summary = gmeta.summary if gmeta else ((group.help or "").splitlines() or [""])[0]
    usage = f"USAGE: {ctx.command_path} SUBCOMMAND [ARGS]..."
    if gmeta and gmeta.workflow:
        usage += f" | WORKFLOW: {gmeta.workflow}"
    prog = (ctx.find_root().info_name or "gitsmith").strip()
    out = [f"NAME: {ctx.command_path} — {summary}", usage, "", "SUBCOMMANDS"]
    for name in group.list_commands(ctx):
        sub = group.get_command(ctx, name)
        if sub is None or sub.hidden:
            continue
        full = f"{path} {name}".strip()
        if _is_group(sub):
            sub_gmeta = group_meta.get(full)
            sub_summary = sub_gmeta.summary if sub_gmeta else ((sub.help or "").splitlines() or [""])[0]
            sctx = click.Context(sub, info_name=name, parent=ctx)
            leaves = [leaf.removeprefix(f"{full} ") for leaf in _collect_group_leaves(sub, sctx, full)]
            out.append(f"  {full} (group) — {sub_summary}  (details: {prog} {full} --help)")
            if leaves or (sub_gmeta and sub_gmeta.workflow):
                line = f"    subs: {', '.join(leaves)}" if leaves else "    "
                if sub_gmeta and sub_gmeta.workflow:
                    line += f" | flow: {sub_gmeta.workflow}" if leaves else f"flow: {sub_gmeta.workflow}"
                out.append(line)
        else:
            out.extend(_render_command_block(full, help_meta.get(full), sub.help or ""))
    if gmeta and gmeta.extra_exit_codes:
        out.extend(["", f"EXIT CODES: (see root; + {gmeta.extra_exit_codes})"])
    return "\n".join(out).rstrip() + "\n"


def _is_global_opt(p: click.Parameter, global_opts: frozenset[str]) -> bool:
    names = set(p.opts) | set(p.secondary_opts)
    return bool(names & global_opts)


def format_leaf_full(cmd: click.Command, ctx: click.Context, path: str) -> str:
    help_meta: dict[str, HelpMeta] = _CATALOG["help_meta"]  # type: ignore[assignment]
    global_opts: frozenset[str] = _CATALOG.get("global_options", _DEFAULT_GLOBAL_OPTIONS)  # type: ignore[assignment]
    meta = help_meta.get(path)
    summary = meta.summary if meta else ((cmd.help or "").splitlines() or [""])[0]
    arg_str = " ".join(_param_label(p) for p in cmd.params if _is_argument(p))
    out = [
        f"NAME: {ctx.command_path} — {summary}",
        f"USAGE: {ctx.command_path} [OPTIONS]" + (f" {arg_str}" if arg_str else ""),
    ]
    if meta:
        safety_line = f"SAFETY: [{', '.join(meta.safety)}]"
        if meta.constraints and meta.constraints != "none":
            safety_line += f" | CONSTRAINTS: {meta.constraints}"
        out.append(safety_line)
        if meta.output_shape:
            out.append(f"OUTPUT: {meta.output_shape}")
        if meta.env_vars:
            env_line = (
                meta.env_vars
                if "precedence:" in meta.env_vars
                else f"{meta.env_vars} (precedence: flag > env > default)"
            )
            out.append(f"ENV: {env_line}")
    args_list = [p for p in cmd.params if _is_argument(p)]
    opts_list = [
        p
        for p in cmd.params
        if not _is_argument(p) and not getattr(p, "hidden", False) and not _is_global_opt(p, global_opts)
    ]
    if args_list:
        out.extend(["", "ARGUMENTS"])
        for p in args_list:
            req = "required" if p.required else f"optional, default={p.default}"
            out.append(f"  {_param_label(p):<20} ({req}) {getattr(p, 'help', '') or ''}")
    if opts_list:
        out.extend(["", "OPTIONS"])
        for p in opts_list:
            req = (
                "required"
                if p.required
                else (f"default={p.default}" if p.default is not None and p.default is not False else "optional")
            )
            out.append(f"  {_param_label(p):<30} [{req}] {getattr(p, 'help', '') or ''}")
    if meta and meta.examples:
        out.extend(["", f"EXAMPLES: {' ; '.join(meta.examples)}"])
    if meta and meta.extra_exit_codes:
        out.append(f"EXIT CODES: (see root; + {meta.extra_exit_codes})")
    return "\n".join(out).rstrip() + "\n"


def _param_json(p: click.Parameter) -> dict[str, object]:
    return {
        "name": _param_label(p),
        "required": bool(p.required),
        "default": p.default if p.default is not None and p.default is not False else None,
        "help": getattr(p, "help", "") or "",
    }


def format_leaf_json(cmd: click.Command, ctx: click.Context, path: str) -> str:
    help_meta: dict[str, HelpMeta] = _CATALOG["help_meta"]  # type: ignore[assignment]
    global_opts: frozenset[str] = _CATALOG.get("global_options", _DEFAULT_GLOBAL_OPTIONS)  # type: ignore[assignment]
    meta = help_meta.get(path)
    summary = meta.summary if meta else ((cmd.help or "").splitlines() or [""])[0]
    arg_str = " ".join(_param_label(p) for p in cmd.params if _is_argument(p))
    payload = {
        "name": ctx.command_path,
        "kind": "leaf",
        "summary": summary,
        "usage": f"{ctx.command_path} [OPTIONS]" + (f" {arg_str}" if arg_str else ""),
        "safety": list(meta.safety) if meta else ["read-only"],
        "constraints": meta.constraints if meta and meta.constraints != "none" else "",
        "output": meta.output_shape if meta else "",
        "env": meta.env_vars if meta else "",
        "arguments": [_param_json(p) for p in cmd.params if _is_argument(p)],
        "options": [
            _param_json(p)
            for p in cmd.params
            if not _is_argument(p) and not getattr(p, "hidden", False) and not _is_global_opt(p, global_opts)
        ],
        "examples": list(meta.examples) if meta else [],
    }
    return json.dumps(payload, indent=2) + "\n"


def format_group_json(group: click.Group, ctx: click.Context, path: str) -> str:
    help_meta: dict[str, HelpMeta] = _CATALOG["help_meta"]  # type: ignore[assignment]
    group_meta: dict[str, GroupMeta] = _CATALOG["group_meta"]  # type: ignore[assignment]
    gmeta = group_meta.get(path)
    subs: list[dict[str, object]] = []
    for name in group.list_commands(ctx):
        sub = group.get_command(ctx, name)
        if sub is None or sub.hidden:
            continue
        full = f"{path} {name}".strip()
        if _is_group(sub):
            sg = group_meta.get(full)
            subs.append(
                {
                    "name": full,
                    "kind": "group",
                    "summary": sg.summary if sg else ((sub.help or "").splitlines() or [""])[0],
                }
            )
        else:
            m = help_meta.get(full)
            subs.append(
                {
                    "name": full,
                    "kind": "leaf",
                    "summary": m.summary if m else ((sub.help or "").splitlines() or [""])[0],
                    "safety": list(m.safety) if m else ["read-only"],
                    "examples": list(m.examples) if m else [],
                }
            )
    payload = {
        "name": ctx.command_path,
        "kind": "group",
        "summary": gmeta.summary if gmeta else ((group.help or "").splitlines() or [""])[0],
        "usage": f"{ctx.command_path} SUBCOMMAND [ARGS]...",
        "workflow": gmeta.workflow if gmeta else "",
        "subcommands": subs,
    }
    return json.dumps(payload, indent=2) + "\n"


def format_root_json(group: click.Group, ctx: click.Context) -> str:
    help_meta: dict[str, HelpMeta] = _CATALOG["help_meta"]  # type: ignore[assignment]
    group_meta: dict[str, GroupMeta] = _CATALOG["group_meta"]  # type: ignore[assignment]
    workflows: tuple[tuple[str, str], ...] = _CATALOG["workflows"]  # type: ignore[assignment]
    contract: tuple[tuple[str, str], ...] = _CATALOG["contract_gotchas"]  # type: ignore[assignment]
    prog = ctx.info_name or "gitsmith"
    cmds: list[dict[str, object]] = []
    for name in group.list_commands(ctx):
        sub = group.get_command(ctx, name)
        if sub is None or sub.hidden:
            continue
        if _is_group(sub):
            gm = group_meta.get(name)
            cmds.append(
                {
                    "name": name,
                    "kind": "group",
                    "summary": gm.summary if gm else ((sub.help or "").splitlines() or [""])[0],
                }
            )
        else:
            m = help_meta.get(name)
            cmds.append(
                {
                    "name": name,
                    "kind": "leaf",
                    "summary": m.summary if m else ((sub.help or "").splitlines() or [""])[0],
                    "safety": list(m.safety) if m else ["read-only"],
                }
            )
    payload = {
        "name": prog,
        "usage": f"{prog} [GLOBAL OPTIONS] COMMAND [ARGS]...",
        "workflows": [{"title": t, "chain": c} for t, c in workflows],
        "commands": cmds,
        "contract": {k: v for k, v in contract},
    }
    return json.dumps(payload, indent=2) + "\n"


class RichHelpCommand(typer.core.TyperCommand):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        cleaned, mode = preprocess_help_args(list(args))
        if mode is not None:
            ctx.find_root().meta["help_mode"] = mode
        return super().parse_args(ctx, cleaned)

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        mode = resolve_help_mode(ctx)
        if mode in {"full", "json"}:
            path = ctx.command_path.split(" ", 1)[1] if " " in ctx.command_path else ""
            formatter.write(format_leaf_json(self, ctx, path) if mode == "json" else format_leaf_full(self, ctx, path))
            return
        super().format_help(ctx, formatter)
        formatter.write(f"\n{COMPACT_TIP}\n")


class RichHelpGroup(typer.core.TyperGroup):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        cleaned, mode = preprocess_help_args(list(args))
        if mode is not None:
            ctx.find_root().meta["help_mode"] = mode
        return super().parse_args(ctx, cleaned)

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        cmd = super().get_command(ctx, cmd_name)
        if cmd is not None:
            upgrade_command_tree(cmd)
        return cmd

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        mode = resolve_help_mode(ctx)
        if mode in {"full", "json"}:
            path = ctx.command_path.split(" ", 1)[1] if " " in ctx.command_path else ""
            if mode == "json":
                formatter.write(format_root_json(self, ctx) if not path else format_group_json(self, ctx, path))
            else:
                formatter.write(format_root_full(self, ctx) if not path else format_group_full(self, ctx, path))
            return
        super().format_help(ctx, formatter)
        formatter.write(f"\n{COMPACT_TIP}\n")


def upgrade_command_tree(cmd: click.Command) -> None:
    if isinstance(cmd, typer.core.TyperGroup) and not isinstance(cmd, RichHelpGroup):
        cmd.__class__ = RichHelpGroup
    elif isinstance(cmd, typer.core.TyperCommand) and not isinstance(cmd, RichHelpCommand):
        cmd.__class__ = RichHelpCommand
    cs = dict(cmd.context_settings or {})
    cs["help_option_names"] = ["-h", "--help"]
    cmd.context_settings = cs
    if _is_group(cmd):
        for sub in (cmd.commands or {}).values():
            upgrade_command_tree(sub)
