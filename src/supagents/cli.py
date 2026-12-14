"""Stdlib argparse command-line interface for supagents."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from supagents.cli_output import (
    build_json_payload,
    emit_json,
    print_source_issues,
    render_build_summary,
    silence_broken_pipe,
    style,
    write_err,
    write_out,
    write_table,
)
from supagents.cli_parser import build_cli_parser

if TYPE_CHECKING:
    from supagents.config import Config, Scope
    from supagents.core import BuildSummary


class UsageError(Exception):
    """Raised on invalid CLI argument combinations (exits 2)."""


class OperationalError(Exception):
    """Raised on operational failures (exits 1)."""


@dataclass(slots=True)
class RunContext:
    """Validated runtime options for one CLI invocation."""

    config: Config
    scope: Scope
    explicit_scope: bool
    targets: set[str] | None
    source_dir: Path | None
    effective_source_dir: Path
    cwd: Path
    quiet: bool
    as_json: bool
    no_color: bool = False
    allow_custom_output: bool = False


def _prepare(args: argparse.Namespace) -> RunContext:
    """Resolve scope, config, target filter, and source directory."""
    global_scope = bool(args.global_scope)
    project_scope = bool(args.project_scope)
    if global_scope and project_scope:
        raise UsageError("--global and --project are mutually exclusive.")

    from supagents.config import Config, ConfigError, detect_scope, source_root

    try:
        cwd = Path.cwd()
        scope: Scope = "global" if global_scope else "project" if project_scope else detect_scope(cwd)
    except (OSError, RuntimeError) as e:
        raise OperationalError(f"cannot determine working directory or scope: {e}") from e
    explicit_scope = global_scope or project_scope

    resolved_source_dir: Path | None = None
    if args.source_dir is not None:
        try:
            resolved_source_dir = args.source_dir.expanduser()
        except RuntimeError as e:
            raise UsageError(f"source directory cannot be expanded: {e}") from e

    try:
        config = Config.load(args.config)
    except ConfigError as e:
        raise OperationalError(str(e)) from e

    targets: set[str] | None = None
    if raw_targets := args.target:
        normalized = {t.upper() for t in raw_targets}
        if unknown := normalized - set(config.targets):
            raise UsageError(
                f"unknown target(s): {', '.join(sorted(unknown))}. Known: {', '.join(sorted(config.targets))}."
            )
        targets = normalized

    try:
        effective_source_dir = (resolved_source_dir or source_root(scope, cwd)).absolute()
    except (OSError, RuntimeError) as e:
        raise OperationalError(f"cannot resolve source directory: {e}") from e

    ctx = RunContext(
        config=config,
        scope=scope,
        explicit_scope=explicit_scope,
        targets=targets,
        source_dir=resolved_source_dir,
        effective_source_dir=effective_source_dir,
        cwd=cwd,
        quiet=bool(args.quiet),
        as_json=bool(args.as_json),
        no_color=bool(getattr(args, "no_color", False)),
        allow_custom_output=bool(getattr(args, "allow_custom_output", False)),
    )
    if not ctx.quiet and not ctx.as_json:
        origin = "explicit" if explicit_scope else "auto-detected"
        write_err(f"Scope: {scope} ({origin}); sources: {effective_source_dir}")
    return ctx


def _collect_diffs(summary: BuildSummary, *, no_color: bool) -> dict[str, str]:
    from supagents.render import output_diff

    diffs: dict[str, str] = {}
    changed = {plan.output_path: plan.rendered for plan in summary.plans if plan.output_path in summary.written}
    changed.update(dict.fromkeys(summary.orphans, ""))
    for path, content in changed.items():
        try:
            diffs[str(path)] = output_diff(path, content)
        except (OSError, UnicodeError) as e:
            summary.fatal_errors.append((path, str(e)))
            write_err(f"{style('ERROR', 'red', sys.stderr, no_color=no_color)} Could not preview {path}: {e}")
    return diffs


def _run_build_or_check(ctx: RunContext, *, dry_run: bool, check: bool, diff: bool, strict: bool, verbose: bool) -> int:
    from supagents import core

    no_write = dry_run or check or diff
    summary = (
        core.check(
            ctx.scope,
            ctx.config,
            cwd=ctx.cwd,
            targets=ctx.targets,
            source_dir=ctx.source_dir,
            allow_custom_output=ctx.allow_custom_output,
        )
        if check
        else core.build(
            scope=ctx.scope,
            config=ctx.config,
            cwd=ctx.cwd,
            dry_run=no_write,
            targets=ctx.targets,
            source_dir=ctx.source_dir,
            strict=strict,
            allow_custom_output=ctx.allow_custom_output,
        )
    )

    print_source_issues(summary.sources, no_color=ctx.no_color)
    for path, msg in summary.fatal_errors:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {msg}")
    if summary.fatal_errors and (no_write or not summary.written):
        return 1

    diffs = (
        _collect_diffs(summary, no_color=ctx.no_color)
        if diff and not summary.fatal_errors and not summary.error_count
        else {}
    )
    if summary.orphan_scan_skipped:
        write_err("Orphan scan skipped: resolve source errors or warnings to determine ownership.")

    failed = bool(
        summary.fatal_errors
        or summary.error_count
        or (strict and summary.warning_count)
        or (check and (summary.written or summary.orphans))
    )
    try:
        if ctx.as_json:
            if summary.fatal_errors:
                return 1
            emit_json(
                build_json_payload(
                    summary,
                    failed=failed,
                    check=check,
                    scope=ctx.scope,
                    source_dir=ctx.effective_source_dir,
                    no_write=no_write,
                    diff=diff,
                    diffs=diffs,
                )
            )
        elif not ctx.quiet:
            render_build_summary(summary, diffs, no_write=no_write, verbose=verbose, no_color=ctx.no_color)
    except BrokenPipeError:
        silence_broken_pipe()
    return 1 if failed else 0


def _confirm_auto_global_clean(orphans: Sequence[Path], *, no_input: bool, no_color: bool = False) -> bool:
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


def _emit_clean_output(ctx: RunContext, processed: Sequence[str], *, dry_run: bool, failed: bool) -> None:
    if ctx.as_json:
        if failed:
            return
        emit_json(
            {
                "ok": True,
                "command": "clean",
                "scope": ctx.scope,
                "source_dir": str(ctx.effective_source_dir),
                "dry_run": dry_run,
                "removed": list(processed),
            }
        )
        return
    if ctx.quiet:
        return
    if not processed and not failed:
        write_out(style("Nothing to clean.", "dim", sys.stdout, no_color=ctx.no_color))
        return
    verb, color = ("would remove", "cyan") if dry_run else ("removed", "red")
    for item in processed:
        write_out(f"{style(verb, color, sys.stdout, no_color=ctx.no_color)} {item}")


def _handle_build(args: argparse.Namespace) -> int:
    if bool(args.dry_run) and bool(args.check):
        raise UsageError("--dry-run and --check are mutually exclusive.")
    return _run_build_or_check(
        _prepare(args),
        dry_run=bool(args.dry_run),
        check=bool(args.check),
        diff=bool(args.diff),
        strict=bool(args.strict),
        verbose=bool(args.verbose),
    )


def _handle_check(args: argparse.Namespace) -> int:
    return _run_build_or_check(
        _prepare(args),
        dry_run=False,
        check=True,
        diff=bool(args.diff),
        strict=bool(args.strict),
        verbose=bool(args.verbose),
    )


def _handle_clean(args: argparse.Namespace) -> int:
    from supagents import core

    ctx = _prepare(args)
    dry_run = bool(args.dry_run)
    plan = core.plan_clean(
        ctx.scope,
        ctx.config,
        cwd=ctx.cwd,
        targets=ctx.targets,
        source_dir=ctx.source_dir,
        allow_custom_output=ctx.allow_custom_output,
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
        and not bool(args.yes)
        and not _confirm_auto_global_clean(plan.orphans, no_input=bool(args.no_input), no_color=ctx.no_color)
    ):
        return 1

    processed: list[str] = []
    failed = False
    for path in plan.orphans:
        if not dry_run and (err := core.unlink_orphan(path)) is not None:
            write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {err}")
            failed = True
            break
        processed.append(str(path))

    try:
        _emit_clean_output(ctx, processed, dry_run=dry_run, failed=failed)
    except BrokenPipeError:
        silence_broken_pipe()
    return 1 if failed else 0


def _handle_init(args: argparse.Namespace) -> int:
    from supagents import core
    from supagents.frontmatter import SOURCE_FILENAME_RE

    name = str(args.name)
    stem = name.removesuffix(".md")
    if not SOURCE_FILENAME_RE.match(f"{stem}.md"):
        raise UsageError(f"name {name!r} must match ^[a-z0-9][a-z0-9_-]*$ (lowercase letters, digits, '-_').")

    ctx = _prepare(args)
    dry_run = bool(args.dry_run)
    result = core.init_source(
        stem,
        ctx.scope,
        ctx.config,
        ctx.cwd,
        targets=ctx.targets,
        source_dir=ctx.source_dir,
        force=bool(args.force),
        dry_run=dry_run,
    )
    if result.error is not None:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)}: {result.error}")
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
                    "path": str(result.path),
                    "targets": result.targets,
                }
            )
        elif not ctx.quiet:
            verb, color = ("would create", "cyan") if dry_run else ("created", "green")
            write_out(f"{style(verb, color, sys.stdout, no_color=ctx.no_color)} {result.path}")
    except BrokenPipeError:
        silence_broken_pipe()
    return 0


def _handle_list(args: argparse.Namespace) -> int:
    from supagents import core, sources

    ctx = _prepare(args)
    collected, _, fatal_errors = sources.collect_sources(ctx.scope, ctx.config, ctx.cwd, ctx.source_dir)
    for path, msg in fatal_errors:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {msg}")
    if fatal_errors:
        return 1

    rows = [
        (src.name, plan.target_name, str(plan.output_path))
        for src in collected
        for plan in core.plan_source(
            src, ctx.config, ctx.scope, ctx.cwd, ctx.targets, allow_custom_output=ctx.allow_custom_output
        )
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
                    "items": [{"source": name, "target": target, "output": output} for name, target, output in rows],
                }
            )
            return 0
        if not ctx.quiet:
            if not rows:
                if not has_errors:
                    write_out(style("No sources found.", "dim", sys.stdout, no_color=ctx.no_color))
            else:
                write_table(
                    ("SOURCE", "TARGET", "OUTPUT"),
                    rows,
                    cell_style=lambda _r, col, _v: "bold" if col == 0 else ("cyan" if col == 1 else ""),
                    no_color=ctx.no_color,
                )
    except BrokenPipeError:
        silence_broken_pipe()
    return 1 if has_errors else 0


def build_parser() -> argparse.ArgumentParser:
    """Define the full CLI parser tree."""
    return build_cli_parser(
        {
            "build": _handle_build,
            "check": _handle_check,
            "clean": _handle_clean,
            "init": _handle_init,
            "list": _handle_list,
        },
    )


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point invoked by the ``supagents`` console script or ``python -m supagents``."""
    parser = build_parser()
    active_parser = parser
    code = 0
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    try:
        args = parser.parse_args(raw_argv)
        active_parser = getattr(args, "parser", parser)
        code = args.handler(args)
        sys.stdout.flush()
    except SystemExit:
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            silence_broken_pipe()
        raise
    except UsageError as e:
        active_parser.error(str(e))
    except OperationalError as e:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color='--no-color' in raw_argv)}: {e}")
        raise SystemExit(1) from None
    except BrokenPipeError:
        silence_broken_pipe()
        if code:
            raise SystemExit(code) from None
        return
    except KeyboardInterrupt as e:
        raise SystemExit(130) from e
    if code:
        raise SystemExit(code)
