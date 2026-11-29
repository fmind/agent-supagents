"""Orchestrate subagent build, drift check, and orphan cleanup plans."""

import stat
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path

from supagents.config import Config, Scope, TargetConfig, output_dir, source_root
from supagents.render import (
    MARKER_PREFIX,
    MARKER_SUFFIX,
    atomic_write,
    has_marker,
    marker_line,
    output_diff,
    render,
    resolve_output_path,
)
from supagents.render import current_umask as _current_umask
from supagents.sources import (
    ParseError,
    Source,
    collect_sources,
    compute_body,
    compute_frontmatter,
)

__all__ = [
    "MARKER_PREFIX",
    "MARKER_SUFFIX",
    "BuildSummary",
    "CleanPlan",
    "Plan",
    "_current_umask",
    "atomic_write",
    "build",
    "check",
    "has_marker",
    "marker_line",
    "output_diff",
    "plan_clean",
    "plan_source",
    "render",
    "resolve_output_path",
]


@dataclass(slots=True)
class Plan:
    """A single (source x target) emission plan."""

    source: Source
    target_name: str
    target: TargetConfig
    output_path: Path
    rendered: str


@dataclass(slots=True)
class BuildSummary:
    """Aggregated results from a build or check run."""

    sources: list[Source] = field(default_factory=list)
    plans: list[Plan] = field(default_factory=list)
    written: list[Path] = field(default_factory=list)
    skipped_unchanged: list[Path] = field(default_factory=list)
    orphans: list[Path] = field(default_factory=list)
    fatal_errors: list[tuple[Path, str]] = field(default_factory=list)
    orphan_scan_skipped: bool = False

    @property
    def error_count(self) -> int:
        return sum(len(s.errors) for s in self.sources)

    @property
    def warning_count(self) -> int:
        return sum(len(s.warnings) for s in self.sources)


@dataclass(slots=True)
class CleanPlan:
    """Aggregated orphan scan and causal diagnostics for ``clean``."""

    orphans: list[Path] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    fatal_errors: list[tuple[Path, str]] = field(default_factory=list)

    @property
    def has_blockers(self) -> bool:
        return bool(self.fatal_errors) or any(s.errors or s.warnings for s in self.sources)


def _effective_source_dir(scope: Scope, cwd: Path, source_dir: Path | None) -> Path:
    return source_dir if source_dir is not None else source_root(scope, cwd)


def _append_unique(items: list[str], message: str) -> None:
    if message not in items:
        items.append(message)


def plan_source(
    source: Source,
    config: Config,
    scope: Scope,
    cwd: Path,
    targets: AbstractSet[str] | None = None,
) -> list[Plan]:
    """Compute every ``Plan`` (source x target) that would be emitted."""
    plans: list[Plan] = []
    scope_root = cwd if scope == "project" else Path.home()
    scope_root_resolved = scope_root.resolve()
    for tname, block in source.targets.items():
        if targets is not None and tname not in targets:
            continue
        target = config.targets[tname]
        try:
            out_path = resolve_output_path(source, target, scope, cwd, block.output)
            resolved = out_path.resolve()
        except (OSError, ValueError, RuntimeError) as e:
            _append_unique(source.errors, f"{tname}: invalid output path: {e}")
            continue
        if block.output is not None:
            try:
                resolved.relative_to(scope_root_resolved)
            except ValueError:
                _append_unique(
                    source.warnings,
                    f"target {tname!r} OUTPUT {block.output!r} resolves outside "
                    f"{scope_root} ({out_path}); verify this is intentional",
                )
        fm = compute_frontmatter(source.shared_frontmatter, block.frontmatter)
        body = compute_body(source.body, block.append_body)
        if tname == "CODEX" and any(
            not isinstance(fm.get(key), str) or not fm[key].strip()
            for key in ("name", "description")
        ):
            _append_unique(source.errors, "CODEX requires non-empty name and description strings")
            continue
        try:
            rendered = render(source.rel_path, fm, body, target)
        except ParseError as e:
            _append_unique(source.errors, f"{tname}: {e}")
            continue
        plans.append(
            Plan(
                source=source,
                target_name=tname,
                target=target,
                output_path=out_path,
                rendered=rendered,
            )
        )
    return plans


def _inspect_existing_output(path: Path, existing: dict[Path, str]) -> str | None:
    try:
        is_symlink = path.is_symlink()
        exists = path.exists() if not is_symlink else False
        is_file = path.is_file() if exists else False
    except OSError as e:
        return f"cannot inspect existing output: {e}"
    if is_symlink:
        return "refusing to replace a symlink"
    if exists and not is_file:
        return "existing output is not a regular file"
    if not exists:
        return None
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "existing output is not a readable UTF-8 file"
    if not has_marker(content):
        return "refusing to overwrite a file not generated by supagents"
    existing[path] = content
    return None


def _validate_plans(summary: BuildSummary, inputs: set[Path]) -> dict[Path, str]:
    outputs: set[Path] = set()
    existing: dict[Path, str] = {}
    for plan in summary.plans:
        path = plan.output_path
        resolved = path.resolve()
        if resolved in inputs:
            problem: str | None = "output would overwrite a source"
        elif resolved in outputs:
            problem = "multiple outputs resolve to the same path"
        else:
            problem = _inspect_existing_output(path, existing)
        outputs.add(resolved)
        if problem:
            summary.fatal_errors.append((path, problem))
    return existing


def _build_with_partials(
    scope: Scope,
    config: Config,
    cwd: Path,
    *,
    dry_run: bool,
    targets: AbstractSet[str] | None,
    source_dir: Path | None,
    strict: bool,
) -> tuple[BuildSummary, list[Path]]:
    summary = BuildSummary()
    summary.sources, partial_paths, summary.fatal_errors = collect_sources(
        scope, config, cwd, source_dir
    )

    for src in summary.sources:
        summary.plans.extend(plan_source(src, config, scope, cwd, targets))
    inputs = {src.path.resolve() for src in summary.sources}
    if not summary.fatal_errors:
        inputs.update(p.resolve() for p in partial_paths)
    existing = _validate_plans(summary, inputs)
    if summary.fatal_errors or summary.error_count or (strict and summary.warning_count):
        return summary, partial_paths
    for plan in summary.plans:
        if existing.get(plan.output_path) == plan.rendered:
            summary.skipped_unchanged.append(plan.output_path)
            continue
        if dry_run:
            summary.written.append(plan.output_path)
            continue
        try:
            atomic_write(plan.output_path, plan.rendered, skip_if_unchanged=False)
        except OSError as e:
            summary.fatal_errors.append((plan.output_path, f"write failed: {e}"))
            break
        summary.written.append(plan.output_path)
    return summary, partial_paths


def build(
    scope: Scope,
    config: Config | None = None,
    cwd: Path | None = None,
    dry_run: bool = False,
    targets: AbstractSet[str] | None = None,
    source_dir: Path | None = None,
    strict: bool = False,
) -> BuildSummary:
    """Run the build for all sources in ``scope``."""
    resolved_config = config or Config.load()
    resolved_cwd = cwd or Path.cwd()
    summary, _ = _build_with_partials(
        scope,
        resolved_config,
        resolved_cwd,
        dry_run=dry_run,
        targets=targets,
        source_dir=source_dir,
        strict=strict,
    )
    return summary


def _collect_expected_outputs(
    sources: list[Source],
    partial_paths: list[Path],
    scope: Scope,
    config: Config,
    cwd: Path,
) -> set[Path]:
    expected: set[Path] = set()
    for src in sources:
        for name, block in src.targets.items():
            try:
                expected.add(
                    resolve_output_path(
                        src, config.targets[name], scope, cwd, block.output
                    ).resolve()
                )
            except (OSError, ValueError, RuntimeError) as e:
                raise ParseError(f"{src.path}: {name}: invalid output path: {e}") from e
    expected.update(src.path.resolve() for src in sources)
    expected.update(p.resolve() for p in partial_paths)
    return expected


def _scan_target_dir(
    out_dir: Path, target: TargetConfig, expected: set[Path], orphans: dict[Path, Path]
) -> None:
    try:
        candidates = sorted(out_dir.iterdir())
    except FileNotFoundError:
        if out_dir.is_symlink():
            raise
        return
    out_dir_resolved = out_dir.resolve()
    for candidate in candidates:
        if not candidate.name.endswith(target.filename_suffix) or candidate.is_symlink():
            continue
        resolved_candidate = out_dir_resolved / candidate.name
        if resolved_candidate in expected or resolved_candidate in orphans:
            continue
        if not stat.S_ISREG(candidate.stat().st_mode):
            continue
        try:
            content = candidate.read_text(encoding="utf-8")
        except UnicodeError:
            continue
        if has_marker(content):
            orphans[resolved_candidate] = candidate


def _scan_orphans(
    sources: list[Source],
    partial_paths: list[Path],
    scope: Scope,
    config: Config,
    cwd: Path,
    targets: AbstractSet[str] | None,
) -> list[Path]:
    expected = _collect_expected_outputs(sources, partial_paths, scope, config, cwd)
    orphans: dict[Path, Path] = {}
    for tname, target in config.targets.items():
        if targets is not None and tname not in targets:
            continue
        _scan_target_dir(output_dir(target, scope, cwd), target, expected, orphans)
    return sorted(orphans.values())


def check(
    scope: Scope,
    config: Config | None = None,
    cwd: Path | None = None,
    targets: AbstractSet[str] | None = None,
    source_dir: Path | None = None,
) -> BuildSummary:
    """Check expected outputs and configured directories for drift without writes."""
    resolved_config = config or Config.load()
    resolved_cwd = cwd or Path.cwd()
    effective_source_dir = _effective_source_dir(scope, resolved_cwd, source_dir)
    summary, partial_paths = _build_with_partials(
        scope,
        resolved_config,
        resolved_cwd,
        dry_run=True,
        targets=targets,
        source_dir=effective_source_dir,
        strict=False,
    )
    if summary.fatal_errors or summary.error_count or summary.warning_count:
        summary.orphan_scan_skipped = True
        return summary
    try:
        summary.orphans = _scan_orphans(
            summary.sources, partial_paths, scope, resolved_config, resolved_cwd, targets
        )
    except (ParseError, OSError, ValueError, RuntimeError) as e:
        summary.fatal_errors.append((effective_source_dir, str(e)))
    return summary


def plan_clean(
    scope: Scope,
    config: Config | None = None,
    cwd: Path | None = None,
    targets: AbstractSet[str] | None = None,
    source_dir: Path | None = None,
) -> CleanPlan:
    """Collect orphaned outputs along with any source/partial diagnostics blocking cleanup."""
    resolved_config = config or Config.load()
    resolved_cwd = cwd or Path.cwd()
    effective_source_dir = _effective_source_dir(scope, resolved_cwd, source_dir)
    sources, partial_paths, fatal_errors = collect_sources(
        scope, resolved_config, resolved_cwd, effective_source_dir
    )
    if fatal_errors:
        return CleanPlan(sources=sources, fatal_errors=fatal_errors)
    for src in sources:
        plan_source(src, resolved_config, scope, resolved_cwd, targets)
    if any(src.errors or src.warnings for src in sources):
        return CleanPlan(sources=sources)
    try:
        orphans = _scan_orphans(
            sources, partial_paths, scope, resolved_config, resolved_cwd, targets
        )
    except (ParseError, OSError, ValueError, RuntimeError) as e:
        return CleanPlan(sources=sources, fatal_errors=[(effective_source_dir, str(e))])
    return CleanPlan(orphans=orphans, sources=sources)
