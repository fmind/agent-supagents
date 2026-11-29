"""Argparse parser definitions for the supagents CLI."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from supagents.cli_output import OutFn

_ROOT_EPILOG = """\
Examples:
  supagents init reviewer --project --target claude --target codex
  supagents build --project --diff
  supagents build --project --strict
  supagents check --project --strict --json
  supagents clean --project --dry-run

Streams:
  stdout  Command output (--json is pretty on TTYs, compact on pipes)
  stderr  Warnings and errors; honors NO_COLOR and --no-color

Exit codes:
  0    Success
  1    Operational error (drift, source/config/I/O error, strict warning, or refused write)
  2    CLI usage error (invalid flags, unknown --target, or missing subcommand)
  130  Interrupted (SIGINT)
"""

Handler = Callable[[argparse.Namespace], int]


def _configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    if sys.version_info >= (3, 14):
        parser.suggest_on_error = True
    return parser


class _VersionAction(argparse.Action):
    """Print package version lazily without importing importlib.metadata at startup."""

    def __init__(
        self,
        option_strings: Sequence[str],
        dest: str = argparse.SUPPRESS,
        default: object = argparse.SUPPRESS,
        help: str | None = None,  # noqa: A002 - argparse.Action parameter name
        out: OutFn | None = None,
    ) -> None:
        self._out = out
        super().__init__(
            option_strings=option_strings, dest=dest, default=default, nargs=0, help=help
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        del namespace, values, option_string
        from supagents import __version__

        if self._out is not None:
            self._out(f"supagents {__version__}")
        else:
            sys.stdout.write(f"supagents {__version__}\n")
        parser.exit(0)


def _non_empty_path(raw: str) -> Path:
    """Reject empty or NUL-containing path arguments before Path('') becomes '.'."""
    if not raw or not raw.strip() or "\0" in raw:
        raise argparse.ArgumentTypeError("path must be non-empty and contain no NUL bytes")
    return Path(raw)


def _add_shared_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-g",
        "--global",
        dest="global_scope",
        action="store_true",
        help="Operate on global scope (~/.agents/supagents/).",
    )
    parser.add_argument(
        "-p",
        "--project",
        dest="project_scope",
        action="store_true",
        help="Operate on project scope (./.agents/supagents/).",
    )
    parser.add_argument(
        "-t",
        "--target",
        action="append",
        metavar="TARGET",
        help="Operate only on the named target(s); repeatable, case-insensitive.",
    )
    parser.add_argument(
        "-c",
        "--config",
        type=_non_empty_path,
        metavar="FILE",
        help="Path to a supagents config file (default: $XDG_CONFIG_HOME/supagents/config.yaml).",
    )
    parser.add_argument(
        "--source-dir",
        type=_non_empty_path,
        metavar="DIR",
        help="Override the source directory; scope still selects outputs.",
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress routine status output."
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit one machine-readable JSON object on stdout.",
    )
    parser.add_argument(
        "--no-color",
        dest="no_color",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable ANSI color output.",
    )


def _add_subcommand(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    name: str,
    *,
    help_text: str,
    description: str,
    epilog: str,
    handler: Handler,
) -> argparse.ArgumentParser:
    sub = _configure_parser(
        subparsers.add_parser(
            name,
            help=help_text,
            description=description,
            epilog=epilog,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            allow_abbrev=False,
        )
    )
    sub.set_defaults(handler=handler, parser=sub)
    return sub


def build_cli_parser(handlers: Mapping[str, Handler], *, out: OutFn) -> argparse.ArgumentParser:
    """Define the full CLI parser tree wired to ``handlers``."""
    parser = _configure_parser(
        argparse.ArgumentParser(
            prog="supagents",
            description=(
                "Maintain shared subagent instructions and generate native coding-tool "
                "configurations."
            ),
            epilog=_ROOT_EPILOG,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            allow_abbrev=False,
        )
    )
    parser.add_argument("--version", action=_VersionAction, out=out, help="Show version and exit.")
    parser.add_argument(
        "--no-color", dest="no_color", action="store_true", help="Disable ANSI color output."
    )
    subparsers = parser.add_subparsers(title="commands", metavar="COMMAND", required=True)

    p_build = _add_subcommand(
        subparsers,
        "build",
        help_text="Compile sources to target outputs.",
        description=(
            "Compile sources to target outputs (mutating unless --dry-run, --check, or --diff)."
        ),
        epilog=(
            "Examples:\n  supagents build --project --diff\n  supagents build --project --strict"
        ),
        handler=handlers["build"],
    )
    _add_shared_options(p_build)
    p_build.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview actions without writing or removing files.",
    )
    p_build.add_argument(
        "--check",
        action="store_true",
        help="Check missing, modified, and obsolete outputs without writing. Useful in CI.",
    )
    p_build.add_argument(
        "--diff", action="store_true", help="Show unified content diffs without writing."
    )
    p_build.add_argument(
        "--strict",
        action="store_true",
        help="Fail on source warnings; build writes nothing on warnings.",
    )
    p_build.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Also print source-to-output mappings and unchanged files.",
    )

    p_check = _add_subcommand(
        subparsers,
        "check",
        help_text="Check missing, modified, and obsolete outputs without writing (read-only).",
        description="Check missing, modified, and obsolete outputs without writing (read-only).",
        epilog=(
            "Examples:\n"
            "  supagents check --project --strict\n"
            "  supagents check --project --strict --json"
        ),
        handler=handlers["check"],
    )
    _add_shared_options(p_check)
    p_check.add_argument("--strict", action="store_true", help="Fail on source warnings.")
    p_check.add_argument(
        "--diff",
        action="store_true",
        help="Show unified content diffs for missing, modified, and obsolete outputs.",
    )
    p_check.add_argument("-v", "--verbose", action="store_true", help="Also print unchanged files.")

    p_clean = _add_subcommand(
        subparsers,
        "clean",
        help_text="Remove orphaned outputs (marker-bearing files no longer produced).",
        description="Remove orphaned outputs (mutating unless --dry-run).",
        epilog="Examples:\n  supagents clean --project --dry-run\n  supagents clean --global --yes",
        handler=handlers["clean"],
    )
    _add_shared_options(p_clean)
    p_clean.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview actions without writing or removing files.",
    )
    p_clean.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation when removing auto-detected global orphans.",
    )
    p_clean.add_argument(
        "--no-input", action="store_true", help="Never prompt for confirmation on stdin."
    )

    p_init = _add_subcommand(
        subparsers,
        "init",
        help_text="Scaffold a new source file with target boilerplate.",
        description=(
            "Scaffold a new source file with target boilerplate (mutating unless --dry-run)."
        ),
        epilog=(
            "Examples:\n"
            "  supagents init reviewer --project --dry-run\n"
            "  supagents init reviewer --project --target claude --target codex"
        ),
        handler=handlers["init"],
    )
    p_init.add_argument(
        "name",
        metavar="NAME",
        help="Source name (lowercase letters, digits, '-' or '_'). '.md' optional.",
    )
    _add_shared_options(p_init)
    p_init.add_argument(
        "-f", "--force", action="store_true", help="Overwrite the file if it already exists."
    )
    p_init.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview actions without writing or removing files.",
    )

    p_list = _add_subcommand(
        subparsers,
        "list",
        help_text="List defined sources and the outputs each would produce (read-only).",
        description="List defined sources and the outputs each would produce (read-only).",
        epilog="Examples:\n  supagents list --project\n  supagents list --project --json",
        handler=handlers["list"],
    )
    _add_shared_options(p_list)

    return parser
