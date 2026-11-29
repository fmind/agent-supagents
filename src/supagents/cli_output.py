"""Terminal styling, table/JSON formatting, and build summary rendering."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from supagents.core import BuildSummary
    from supagents.sources import Source

_ANSI_CODES = {
    "bold": "1",
    "dim": "2",
    "header": "1;34",
    "red": "1;31",
    "green": "1;32",
    "yellow": "1;33",
    "cyan": "36",
}

OutFn = Callable[..., None]


def use_color(stream: TextIO, *, no_color: bool = False) -> bool:
    """Enable ANSI color on TTYs or FORCE_COLOR when --no-color, NO_COLOR, and TERM allow it."""
    if no_color or os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR") not in (None, "", "0") or os.environ.get(
        "CLICOLOR_FORCE"
    ) not in (None, "", "0"):
        return True
    if os.environ.get("TERM") == "dumb":
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def style(text: str, style_name: str, stream: TextIO, *, no_color: bool = False) -> str:
    """Wrap ``text`` in an ANSI escape code when ``stream`` supports color."""
    if not style_name or not text or not use_color(stream, no_color=no_color):
        return text
    return f"\033[{_ANSI_CODES[style_name]}m{text}\033[0m"


def write_err(text: str = "", *, end: str = "\n") -> None:
    """Write a line to stderr while tolerating closed pipes."""
    with suppress(BrokenPipeError):
        sys.stderr.write(f"{text}{end}")


def silence_broken_pipe() -> None:
    """Redirect stdout to /dev/null on BrokenPipeError to silence interpreter exit noise."""
    if sys.stdout is not None and sys.stdout is sys.__stdout__:
        with Path(os.devnull).open("wb") as devnull:
            os.dup2(devnull.fileno(), sys.stdout.fileno())


def emit_json(payload: dict[str, object]) -> None:
    """Emit compact JSON on pipes and indented JSON on TTYs."""
    compact = not bool(getattr(sys.stdout, "isatty", lambda: False)())
    separators = (",", ":") if compact else None
    text = json.dumps(
        payload, indent=None if compact else 2, separators=separators, ensure_ascii=False
    )
    sys.stdout.write(f"{text}\n")


def write_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    out: OutFn,
    cell_style: Callable[[int, int, str], str] | None = None,
    no_color: bool = False,
) -> None:
    """Render an aligned table via ``out`` with bold blue headers on TTYs."""
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    last = len(headers) - 1

    def _fmt(cell: str, col: int, tone: str) -> str:
        styled = style(cell, tone, sys.stdout, no_color=no_color)
        return styled if col == last else f"{styled}{' ' * (widths[col] - len(cell))}"

    out("  ".join(_fmt(h, i, "header") for i, h in enumerate(headers)).rstrip())
    for row_idx, row in enumerate(rows):
        parts = [
            _fmt(cell, i, cell_style(row_idx, i, cell) if cell_style else "")
            for i, cell in enumerate(row)
        ]
        out("  ".join(parts).rstrip())


def print_source_issues(sources: Sequence[Source], *, no_color: bool = False) -> None:
    """Print per-source warnings and errors to stderr verbatim."""
    for src in sources:
        for message in src.warnings:
            write_err(
                f"{style('WARN', 'yellow', sys.stderr, no_color=no_color)} {src.path}: {message}"
            )
        for message in src.errors:
            write_err(
                f"{style('ERROR', 'red', sys.stderr, no_color=no_color)} {src.path}: {message}"
            )


def build_json_payload(
    summary: BuildSummary,
    *,
    failed: bool,
    check: bool,
    scope: str,
    source_dir: Path,
    no_write: bool,
    diff: bool,
    diffs: dict[str, str],
) -> dict[str, object]:
    """Build the machine-readable JSON envelope for ``build`` and ``check``."""
    payload: dict[str, object] = {
        "ok": not failed,
        "command": "check" if check else "build",
        "scope": scope,
        "source_dir": str(source_dir),
        "dry_run": no_write,
        "orphan_scan_skipped": summary.orphan_scan_skipped,
        "written": [str(p) for p in summary.written],
        "unchanged": [str(p) for p in summary.skipped_unchanged],
        "obsolete": [str(p) for p in summary.orphans],
        "warnings": [
            {"source": str(src.path), "message": msg}
            for src in summary.sources
            for msg in src.warnings
        ],
        "errors": [
            {"source": str(src.path), "message": msg}
            for src in summary.sources
            for msg in src.errors
        ],
        "mappings": [
            {"source": str(p.source.path), "target": p.target_name, "output": str(p.output_path)}
            for p in summary.plans
        ],
    }
    if diff:
        payload["diffs"] = diffs
    return payload


def render_build_summary(
    summary: BuildSummary,
    diffs: dict[str, str],
    *,
    no_write: bool,
    verbose: bool,
    no_color: bool,
    out: OutFn,
) -> None:
    """Render human-readable table, unified diffs, and summary counts."""
    verb = "would write" if no_write else "wrote"
    written_set = set(summary.written)
    rows: list[tuple[str, str, str, str]] = []
    for plan in summary.plans:
        if plan.output_path in written_set:
            rows.append((plan.source.name, plan.target_name, verb, str(plan.output_path)))
        elif verbose:
            rows.append((plan.source.name, plan.target_name, "unchanged", str(plan.output_path)))
    rows.extend(("-", "-", "obsolete", str(path)) for path in summary.orphans)
    if rows:
        tones = {"wrote": "green", "would write": "cyan", "obsolete": "yellow", "unchanged": "dim"}

        def _tone(_r: int, col: int, cell: str) -> str:
            if col == 0:
                return "dim" if cell == "-" else "bold"
            if col == 1:
                return "dim" if cell == "-" else "cyan"
            return tones.get(cell, "") if col == 2 else ""

        write_table(
            ("SOURCE", "TARGET", "STATUS", "OUTPUT"),
            rows,
            out=out,
            cell_style=_tone,
            no_color=no_color,
        )
    for rendered_diff in diffs.values():
        out(rendered_diff, end="")

    summary_verb = "would change" if no_write else "written"
    out(
        f"{style('Summary', 'bold', sys.stdout, no_color=no_color)}: "
        f"{len(summary.written)} {summary_verb}, "
        f"{len(summary.skipped_unchanged)} unchanged, "
        f"{len(summary.orphans)} obsolete, "
        f"{summary.warning_count} warnings, "
        f"{len(summary.fatal_errors) + summary.error_count} errors"
    )
