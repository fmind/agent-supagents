"""Stdlib argparse command-line interface for supagents."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from supagents.cli_commands import run_clean, run_init, run_list
from supagents.cli_output import (
    build_json_payload,
    emit_json,
    print_source_issues,
    render_build_summary,
    silence_broken_pipe,
    style,
    write_err,
)
from supagents.cli_parser import build_cli_parser

if TYPE_CHECKING:
    from supagents.config import Config, Scope
    from supagents.core import BuildSummary


class UsageError(Exception):
    """Raised on invalid CLI argument combinations (exits 2)."""


class OperationalError(Exception):
    """Raised on operational failures (exits 1)."""


@dataclass(frozen=True, slots=True)
class CommonOptions:
    """Typed shared CLI options unpacked from ``argparse.Namespace``."""

    global_scope: bool
    project_scope: bool
    targets: tuple[str, ...]
    config: Path | None
    source_dir: Path | None
    quiet: bool
    as_json: bool
    no_color: bool = False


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


def _out(text: str = "", *, end: str = "\n") -> None:
    sys.stdout.write(f"{text}{end}")


def _common_options(args: argparse.Namespace) -> CommonOptions:
    raw_targets: list[str] | None = args.target
    return CommonOptions(
        global_scope=bool(args.global_scope),
        project_scope=bool(args.project_scope),
        targets=tuple(raw_targets) if raw_targets else (),
        config=args.config,
        source_dir=args.source_dir,
        quiet=bool(args.quiet),
        as_json=bool(args.as_json),
        no_color=bool(getattr(args, "no_color", False)),
    )


def _prepare(opts: CommonOptions) -> RunContext:
    """Resolve scope, config, target filter, and source directory."""
    if opts.global_scope and opts.project_scope:
        raise UsageError("--global and --project are mutually exclusive.")

    from supagents.config import Config, ConfigError, detect_scope, source_root

    try:
        cwd = Path.cwd()
        scope: Scope = (
            "global"
            if opts.global_scope
            else "project"
            if opts.project_scope
            else detect_scope(cwd)
        )
    except (OSError, RuntimeError) as e:
        raise OperationalError(f"cannot determine working directory or scope: {e}") from e
    explicit_scope = opts.global_scope or opts.project_scope

    resolved_source_dir: Path | None = None
    if opts.source_dir is not None:
        try:
            resolved_source_dir = opts.source_dir.expanduser()
        except RuntimeError as e:
            raise UsageError(f"source directory cannot be expanded: {e}") from e

    try:
        config = Config.load(opts.config)
    except ConfigError as e:
        raise OperationalError(str(e)) from e

    targets: set[str] | None = None
    if opts.targets:
        normalized = {t.upper() for t in opts.targets}
        if unknown := normalized - set(config.targets):
            raise UsageError(
                f"unknown target(s): {', '.join(sorted(unknown))}. "
                f"Known: {', '.join(sorted(config.targets))}."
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
        quiet=opts.quiet,
        as_json=opts.as_json,
        no_color=opts.no_color,
    )
    if not ctx.quiet and not ctx.as_json:
        origin = "explicit" if explicit_scope else "auto-detected"
        write_err(f"Scope: {scope} ({origin}); sources: {effective_source_dir}")
    return ctx


def _collect_diffs(summary: BuildSummary, *, no_color: bool) -> dict[str, str]:
    from supagents import core

    diffs: dict[str, str] = {}
    changed = {
        plan.output_path: plan.rendered
        for plan in summary.plans
        if plan.output_path in summary.written
    }
    changed.update(dict.fromkeys(summary.orphans, ""))
    for path, content in changed.items():
        try:
            diffs[str(path)] = core.output_diff(path, content)
        except (OSError, UnicodeError) as e:
            summary.fatal_errors.append((path, str(e)))
            write_err(
                f"{style('ERROR', 'red', sys.stderr, no_color=no_color)} "
                f"Could not preview {path}: {e}"
            )
    return diffs


def _run_build_or_check(
    ctx: RunContext, *, dry_run: bool, check: bool, diff: bool, strict: bool, verbose: bool
) -> int:
    from supagents import core

    no_write = dry_run or check or diff
    summary = (
        core.check(
            ctx.scope, ctx.config, cwd=ctx.cwd, targets=ctx.targets, source_dir=ctx.source_dir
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
        )
    )

    print_source_issues(summary.sources, no_color=ctx.no_color)
    for path, msg in summary.fatal_errors:
        write_err(f"{style('ERROR', 'red', sys.stderr, no_color=ctx.no_color)} {path}: {msg}")
    if summary.fatal_errors and not summary.written:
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
            render_build_summary(
                summary, diffs, no_write=no_write, verbose=verbose, no_color=ctx.no_color, out=_out
            )
    except BrokenPipeError:
        silence_broken_pipe()
    return 1 if failed else 0


def _handle_build(args: argparse.Namespace) -> int:
    if bool(args.dry_run) and bool(args.check):
        raise UsageError("--dry-run and --check are mutually exclusive.")
    return _run_build_or_check(
        _prepare(_common_options(args)),
        dry_run=bool(args.dry_run),
        check=bool(args.check),
        diff=bool(args.diff),
        strict=bool(args.strict),
        verbose=bool(args.verbose),
    )


def _handle_check(args: argparse.Namespace) -> int:
    return _run_build_or_check(
        _prepare(_common_options(args)),
        dry_run=False,
        check=True,
        diff=bool(args.diff),
        strict=bool(args.strict),
        verbose=bool(args.verbose),
    )


def _handle_clean(args: argparse.Namespace) -> int:
    return run_clean(
        _prepare(_common_options(args)),
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
        no_input=bool(args.no_input),
        out=_out,
    )


def _handle_init(args: argparse.Namespace) -> int:
    from supagents import sources

    name = str(args.name)
    stem = name.removesuffix(".md")
    if not sources.SOURCE_FILENAME_RE.match(f"{stem}.md"):
        raise UsageError(
            f"name {name!r} must match ^[a-z0-9][a-z0-9_-]*$ (lowercase letters, digits, '-_')."
        )
    return run_init(
        _prepare(_common_options(args)),
        stem=stem,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
        out=_out,
    )


def _handle_list(args: argparse.Namespace) -> int:
    return run_list(_prepare(_common_options(args)), out=_out)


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
        out=_out,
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
