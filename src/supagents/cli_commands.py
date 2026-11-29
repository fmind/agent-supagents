"""Clean, init, and list subcommand implementations for the supagents CLI."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from supagents.cli_output import (
    OutFn,
    emit_json,
    print_source_issues,
    silence_broken_pipe,
    style,
    write_err,
    write_table,
)

if TYPE_CHECKING:
    from supagents.cli import RunContext

_INIT_TARGET_DEFAULTS: dict[str, dict[str, object]] = {
    "CLAUDE": {"model": "inherit"},
    "GEMINI": {"kind": "local", "tools": ["*"]},
    "AGY": {"subagent": True, "model": "inherit"},
    "CURSOR": {"model": "inherit", "readonly": False},
    "OPENCODE": {"mode": "subagent"},
    "KILO": {"mode": "subagent"},
}

_INIT_TEMPLATE = """\
---
{frontmatter}\
---

# {title}

You are the specialized {name} agent. TODO — describe persona and capabilities.
"""


def _confirm_auto_global_clean(
    orphans: Sequence[Path], *, no_input: bool, no_color: bool = False
) -> bool:
    count = len(orphans)
    if no_input or not getattr(sys.stdin, "isatty", lambda: False)():
        write_err(
            f"{style('ERROR', 'red', sys.stderr, no_color=no_color)}: refusing to remove {count} "
            "global orphan(s) under auto-detected global scope without --global or --yes. "
            "Preview with 'supagents clean --global --dry-run'."
        )
        return False
    for path in orphans:
        write_err(f"  {path}")
    write_err(f"Remove {count} global orphan(s) under auto-detected global scope? [y/N]: ", end="")
    with suppress(BrokenPipeError):
        sys.stderr.flush()
    if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
        write_err("Aborted.")
        return False
    return True


def run_clean(ctx: RunContext, *, dry_run: bool, yes: bool, no_input: bool, out: OutFn) -> int:
    """Execute the ``clean`` subcommand."""
    from supagents import core

    plan = core.plan_clean(
        ctx.scope, ctx.config, cwd=ctx.cwd, targets=ctx.targets, source_dir=ctx.source_dir
    )
    if plan.has_blockers:
        print_source_issues(plan.sources, no_color=ctx.no_color)
        for path, msg in plan.fatal_errors:
            write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {msg}")
        write_err(
            f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)}: cannot clean while "
            "sources have errors or warnings. Run 'supagents check --strict' to inspect and "
            "resolve issues."
        )
        return 1

    if (
        plan.orphans
        and not dry_run
        and ctx.scope == "global"
        and not ctx.explicit_scope
        and not yes
        and not _confirm_auto_global_clean(plan.orphans, no_input=no_input, no_color=ctx.no_color)
    ):
        return 1

    processed: list[str] = []
    for path in plan.orphans:
        if not dry_run:
            try:
                path.unlink()
            except OSError as e:
                write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {e}")
                return 1
        processed.append(str(path))

    try:
        if ctx.as_json:
            emit_json(
                {
                    "ok": True,
                    "command": "clean",
                    "scope": ctx.scope,
                    "source_dir": str(ctx.effective_source_dir),
                    "dry_run": dry_run,
                    "removed": processed,
                }
            )
        elif not ctx.quiet:
            if not processed:
                out(style("Nothing to clean.", "dim", sys.stdout, no_color=ctx.no_color))
            else:
                verb, color = ("would remove", "cyan") if dry_run else ("removed", "red")
                for item in processed:
                    out(f"{style(verb, color, sys.stdout, no_color=ctx.no_color)} {item}")
    except BrokenPipeError:
        silence_broken_pipe()
    return 0


def _validate_init_target(target_path: Path, *, force: bool) -> str | None:
    try:
        is_symlink = target_path.is_symlink()
        exists = target_path.exists() if not is_symlink else False
        is_file = target_path.is_file() if exists else False
    except OSError as e:
        return f"cannot inspect {target_path}: {e}"
    if is_symlink:
        return f"refusing to replace a symlink: {target_path}"
    if exists and not is_file:
        return f"{target_path} exists and is not a regular file."
    if exists and not force:
        return f"{target_path} already exists. Use --force to overwrite."
    return None


def run_init(
    ctx: RunContext,
    *,
    stem: str,
    force: bool,
    dry_run: bool,
    out: OutFn,
) -> int:
    """Execute the ``init`` subcommand."""
    from ruamel.yaml.comments import CommentedMap

    from supagents import core, sources
    from supagents.config import DEFAULT_TARGETS

    selected = sorted(ctx.targets) if ctx.targets is not None else list(DEFAULT_TARGETS)
    frontmatter = CommentedMap(
        name=stem, description="TODO — describe when this agent should be invoked."
    )
    for key in selected:
        frontmatter[key] = _INIT_TARGET_DEFAULTS.get(key, {})
    root = ctx.source_dir or ctx.effective_source_dir
    target_path = root / f"{stem}.md"
    if (problem := _validate_init_target(target_path, force=force)) is not None:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)}: {problem}")
        return 1
    title = stem.replace("-", " ").replace("_", " ").title()
    content = _INIT_TEMPLATE.format(
        name=stem, title=title, frontmatter=sources.dump_yaml(frontmatter)
    )
    if not dry_run:
        try:
            core.atomic_write(target_path, content)
        except OSError as e:
            write_err(
                f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)}: "
                f"could not initialize {target_path}: {e}"
            )
            return 1

    try:
        if ctx.as_json:
            emit_json(
                {
                    "ok": True,
                    "command": "init",
                    "scope": ctx.scope,
                    "source_dir": str(ctx.effective_source_dir),
                    "dry_run": dry_run,
                    "path": str(target_path),
                    "targets": selected,
                }
            )
        elif not ctx.quiet:
            verb, color = ("would create", "cyan") if dry_run else ("created", "green")
            out(f"{style(verb, color, sys.stdout, no_color=ctx.no_color)} {target_path}")
    except BrokenPipeError:
        silence_broken_pipe()
    return 0


def run_list(ctx: RunContext, *, out: OutFn) -> int:
    """Execute the ``list`` subcommand."""
    from supagents import core, sources

    collected, _, fatal_errors = sources.collect_sources(
        ctx.scope, ctx.config, ctx.cwd, ctx.source_dir
    )
    for path, msg in fatal_errors:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {msg}")
    if fatal_errors:
        return 1

    rows = [
        (src.name, plan.target_name, str(plan.output_path))
        for src in collected
        for plan in core.plan_source(src, ctx.config, ctx.scope, ctx.cwd, ctx.targets)
    ]
    print_source_issues(collected, no_color=ctx.no_color)
    has_errors = any(src.errors for src in collected)

    try:
        if ctx.as_json:
            if has_errors:
                return 1
            emit_json(
                {
                    "ok": True,
                    "command": "list",
                    "scope": ctx.scope,
                    "source_dir": str(ctx.effective_source_dir),
                    "items": [
                        {"source": name, "target": target, "output": output}
                        for name, target, output in rows
                    ],
                }
            )
            return 0
        if not ctx.quiet:
            if not rows:
                if not has_errors:
                    out(style("No sources found.", "dim", sys.stdout, no_color=ctx.no_color))
            else:
                write_table(
                    ("SOURCE", "TARGET", "OUTPUT"),
                    rows,
                    out=out,
                    cell_style=lambda _r, col, _v: (
                        "bold" if col == 0 else ("cyan" if col == 1 else "")
                    ),
                    no_color=ctx.no_color,
                )
    except BrokenPipeError:
        silence_broken_pipe()
    return 1 if has_errors else 0
