"""Orchestrate subagent build, drift check, orphan cleanup, and source scaffolding."""

import errno
from collections.abc import Set as AbstractSet
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from ruamel.yaml.comments import CommentedMap

from supagents.config import Config, Scope, TargetConfig, output_dir, scope_root_dir, source_root
from supagents.frontmatter import SOURCE_FILENAME_RE, ParseError, Source, compute_body, compute_frontmatter, dump_yaml
from supagents.fs import (
    NonRegularFileError,
    atomic_write,
    check_parent_dirs,
    escapes_scope,
    find_symlink_under,
    read_regular_utf8,
)
from supagents.render import has_marker, render, resolve_output_path
from supagents.sources import collect_sources

__all__ = [
    "BuildSummary",
    "CleanPlan",
    "InitResult",
    "Plan",
    "build",
    "check",
    "init_source",
    "plan_clean",
    "plan_source",
    "unlink_orphan",
]

_SENSITIVE_OUTPUT_PARTS = frozenset({".cargo", ".git", ".ssh", ".venv"})

_INIT_TARGET_DEFAULTS: dict[str, dict[str, object]] = {
    "AGY": {"subagent": True, "model": "inherit"},
    "CLAUDE": {"model": "inherit"},
    "CURSOR": {"model": "inherit", "readonly": False},
    "GEMINI": {"kind": "local", "tools": ["*"]},
    "KILO": {"mode": "subagent"},
    "OPENCODE": {"mode": "subagent"},
}

_INIT_TEMPLATE = """\
---
{frontmatter}\
---

# {title}

You are the specialized {name} agent. TODO — describe persona and capabilities.
"""


class _OrphanScanError(Exception):
    """Internal error carrying the failing path during orphan scanning."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path
        self.message = message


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


@dataclass(slots=True)
class InitResult:
    """Outcome of scaffolding a new source file."""

    path: Path
    targets: list[str]
    error: str | None = None


def _append_unique(items: list[str], message: str) -> None:
    if message not in items:
        items.append(message)


def _check_output_directive(
    out_path: Path,
    target: TargetConfig,
    tname: str,
    config: Config,
    scope_dir: Path,
    scope: Scope,
    cwd: Path,
    output_directive: str,
    *,
    allow_custom_output: bool,
) -> str | None:
    if not out_path.name.endswith(target.filename_suffix):
        return f"target {tname!r} OUTPUT {output_directive!r} must end with {target.filename_suffix!r}"
    resolved_out = out_path.resolve()
    rel_parts = resolved_out.relative_to(scope_dir.resolve()).parts
    if any(part.casefold() in _SENSITIVE_OUTPUT_PARTS for part in rel_parts):
        return f"target {tname!r} OUTPUT {output_directive!r} targets protected directory ({out_path})"
    if not allow_custom_output:
        target_dir = output_dir(target, scope, cwd)
        if escapes_scope(target_dir, scope_dir, enforce_always=False):
            return f"target {tname!r} output path resolves outside {scope_dir} ({target_dir})"
        if (
            scope == "project"
            and tname not in config.explicit_project_targets
            and (link := find_symlink_under(target_dir, scope_dir)) is not None
        ):
            return f"target {tname!r} refuses symlinked output directory: {link}"
        if not resolved_out.is_relative_to(target_dir.resolve()):
            return (
                f"target {tname!r} OUTPUT {output_directive!r} must stay inside {target_dir} "
                f"(pass --allow-custom-output to override)"
            )
    return None


def _check_output_path(
    out_path: Path,
    target: TargetConfig,
    tname: str,
    config: Config,
    scope: Scope,
    cwd: Path,
    output_directive: str | None,
    *,
    allow_custom_output: bool,
) -> str | None:
    scope_dir = scope_root_dir(scope, cwd)
    if escapes_scope(out_path, scope_dir, enforce_always=output_directive is not None):
        if output_directive is not None:
            return f"target {tname!r} OUTPUT {output_directive!r} resolves outside {scope_dir} ({out_path})"
        return f"target {tname!r} output path resolves outside {scope_dir} ({out_path})"
    if (
        scope == "project"
        and (output_directive is not None or tname not in config.explicit_project_targets)
        and (link := find_symlink_under(out_path.parent, scope_dir)) is not None
    ):
        return f"target {tname!r} refuses symlinked output directory: {link}"
    if output_directive is not None:
        return _check_output_directive(
            out_path,
            target,
            tname,
            config,
            scope_dir,
            scope,
            cwd,
            output_directive,
            allow_custom_output=allow_custom_output,
        )
    return None


def plan_source(
    source: Source,
    config: Config,
    scope: Scope,
    cwd: Path,
    targets: AbstractSet[str] | None = None,
    *,
    allow_custom_output: bool = False,
) -> list[Plan]:
    """Compute every ``Plan`` (source x target) that would be emitted."""
    plans: list[Plan] = []
    for tname, block in source.targets.items():
        if targets is not None and tname not in targets:
            continue
        target = config.targets[tname]
        try:
            out_path = resolve_output_path(source, target, scope, cwd, block.output)
            path_error = _check_output_path(
                out_path,
                target,
                tname,
                config,
                scope,
                cwd,
                block.output,
                allow_custom_output=allow_custom_output,
            )
            if path_error is None and ".." in out_path.parts:
                out_path = out_path.parent.resolve() / out_path.name
        except (OSError, ValueError, RuntimeError) as e:
            _append_unique(source.errors, f"{tname}: invalid output path: {e}")
            continue
        if path_error is not None:
            _append_unique(source.errors, path_error)
            continue
        fm = compute_frontmatter(source.shared_frontmatter, block.frontmatter)
        body = compute_body(source.body, block.append_body)
        if tname == "CODEX" and any(
            not isinstance(fm.get(key), str) or not fm[key].strip() for key in ("name", "description")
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
        content = read_regular_utf8(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except NonRegularFileError:
        return "existing output is not a regular file"
    except UnicodeError:
        return "existing output is not a readable UTF-8 file"
    except OSError as e:
        if e.errno == errno.ELOOP:
            return "refusing to replace a symlink"
        return f"cannot inspect existing output: {e}"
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
    require_exists: bool = False,
    allow_custom_output: bool = False,
) -> tuple[BuildSummary, list[Path]]:
    summary = BuildSummary()
    summary.sources, partial_paths, summary.fatal_errors = collect_sources(
        scope, config, cwd, source_dir, require_exists=require_exists
    )

    for src in summary.sources:
        summary.plans.extend(plan_source(src, config, scope, cwd, targets, allow_custom_output=allow_custom_output))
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
    *,
    allow_custom_output: bool = False,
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
        allow_custom_output=allow_custom_output,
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
                expected.add(resolve_output_path(src, config.targets[name], scope, cwd, block.output).resolve())
            except (OSError, ValueError, RuntimeError) as e:
                raise _OrphanScanError(src.path, f"{name}: invalid output path: {e}") from e
    expected.update(src.path.resolve() for src in sources)
    expected.update(p.resolve() for p in partial_paths)
    return expected


def _list_target_dir(out_dir: Path, scope_dir: Path, *, allow_symlink_dir: bool) -> tuple[list[Path], Path] | None:
    try:
        if escapes_scope(out_dir, scope_dir, enforce_always=False):
            raise _OrphanScanError(out_dir, f"output directory resolves outside {scope_dir}")
        if not allow_symlink_dir and (link := find_symlink_under(out_dir, scope_dir)) is not None:
            raise _OrphanScanError(link, f"refusing symlinked output directory: {link}")
        return sorted(out_dir.iterdir()), out_dir.resolve()
    except FileNotFoundError as e:
        if out_dir.is_symlink():
            raise _OrphanScanError(out_dir, str(e)) from e
        return None
    except (OSError, RuntimeError) as e:
        raise _OrphanScanError(out_dir, str(e)) from e


def _scan_target_dir(
    out_dir: Path,
    target: TargetConfig,
    scope_dir: Path,
    expected: set[Path],
    orphans: dict[Path, Path],
    *,
    allow_symlink_dir: bool,
) -> None:
    listed = _list_target_dir(out_dir, scope_dir, allow_symlink_dir=allow_symlink_dir)
    if listed is None:
        return
    candidates, out_dir_resolved = listed
    for candidate in candidates:
        if not candidate.name.endswith(target.filename_suffix):
            continue
        resolved_candidate = out_dir_resolved / candidate.name
        if resolved_candidate in expected or resolved_candidate in orphans:
            continue
        try:
            content = read_regular_utf8(candidate, follow_symlinks=False)
        except (NonRegularFileError, FileNotFoundError, UnicodeError):
            continue
        except OSError as e:
            if e.errno == errno.ELOOP:
                continue
            raise _OrphanScanError(candidate, str(e)) from e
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
    try:
        scope_dir = scope_root_dir(scope, cwd)
    except (OSError, RuntimeError) as e:
        raise _OrphanScanError(cwd, str(e)) from e
    orphans: dict[Path, Path] = {}
    for tname, target in config.targets.items():
        if targets is not None and tname not in targets:
            continue
        raw_dir = target.project_path if scope == "project" else target.global_path
        try:
            out_dir = output_dir(target, scope, cwd)
        except (OSError, RuntimeError) as e:
            raise _OrphanScanError(raw_dir, str(e)) from e
        allow_symlink_dir = scope != "project" or tname in config.explicit_project_targets
        _scan_target_dir(out_dir, target, scope_dir, expected, orphans, allow_symlink_dir=allow_symlink_dir)
    return sorted(orphans.values())


def check(
    scope: Scope,
    config: Config | None = None,
    cwd: Path | None = None,
    targets: AbstractSet[str] | None = None,
    source_dir: Path | None = None,
    *,
    allow_custom_output: bool = False,
) -> BuildSummary:
    """Check expected outputs and configured directories for drift without writes."""
    resolved_config = config or Config.load()
    resolved_cwd = cwd or Path.cwd()
    summary, partial_paths = _build_with_partials(
        scope,
        resolved_config,
        resolved_cwd,
        dry_run=True,
        targets=targets,
        source_dir=source_dir,
        strict=False,
        require_exists=True,
        allow_custom_output=allow_custom_output,
    )
    if summary.fatal_errors or summary.error_count or summary.warning_count:
        summary.orphan_scan_skipped = True
        return summary
    try:
        summary.orphans = _scan_orphans(summary.sources, partial_paths, scope, resolved_config, resolved_cwd, targets)
    except _OrphanScanError as e:
        summary.orphan_scan_skipped = True
        summary.fatal_errors.append((e.path, e.message))
    return summary


def plan_clean(
    scope: Scope,
    config: Config | None = None,
    cwd: Path | None = None,
    targets: AbstractSet[str] | None = None,
    source_dir: Path | None = None,
    *,
    allow_custom_output: bool = False,
) -> CleanPlan:
    """Collect orphaned outputs along with any source/partial diagnostics blocking cleanup."""
    resolved_config = config or Config.load()
    resolved_cwd = cwd or Path.cwd()
    sources, partial_paths, fatal_errors = collect_sources(
        scope, resolved_config, resolved_cwd, source_dir, require_exists=True
    )
    if fatal_errors:
        return CleanPlan(sources=sources, fatal_errors=fatal_errors)
    for src in sources:
        plan_source(src, resolved_config, scope, resolved_cwd, targets, allow_custom_output=allow_custom_output)
    if any(src.errors or src.warnings for src in sources):
        return CleanPlan(sources=sources)
    try:
        orphans = _scan_orphans(sources, partial_paths, scope, resolved_config, resolved_cwd, targets)
    except _OrphanScanError as e:
        return CleanPlan(sources=sources, fatal_errors=[(e.path, e.message)])
    return CleanPlan(orphans=orphans, sources=sources)


def unlink_orphan(path: Path) -> str | None:
    """Re-verify the ownership marker on ``path`` and unlink it, returning an error message on failure."""
    try:
        if not has_marker(read_regular_utf8(path, follow_symlinks=False)):
            return "refusing to remove a file not generated by supagents"
        path.unlink()
    except (OSError, UnicodeError) as e:
        return str(e)
    return None


def _validate_init_target(target_path: Path, *, force: bool, scope_dir: Path | None) -> str | None:
    try:
        if scope_dir is not None and escapes_scope(target_path.parent, scope_dir, enforce_always=True):
            return f"source directory resolves outside {scope_dir}: {target_path.parent}"
        if (parent_problem := check_parent_dirs(target_path.parent)) is not None:
            return parent_problem
        is_symlink = target_path.is_symlink()
        exists = target_path.exists() if not is_symlink else False
        is_file = target_path.is_file() if exists else False
    except (OSError, RuntimeError) as e:
        return f"cannot inspect {target_path}: {e}"
    if is_symlink:
        return f"refusing to replace a symlink: {target_path}"
    if exists and not is_file:
        return f"{target_path} exists and is not a regular file."
    if exists and not force:
        return f"{target_path} already exists. Use --force to overwrite."
    return None


def _select_init_targets(config: Config, targets: AbstractSet[str] | None) -> tuple[list[str], str | None]:
    if targets is None:
        return list(config.targets), None
    normalized = {t.upper() for t in targets}
    if unknown := normalized - set(config.targets):
        return (
            [],
            f"unknown target(s): {', '.join(sorted(unknown))}. Known: {', '.join(sorted(config.targets))}.",
        )
    return sorted(normalized), None


def init_source(
    stem: str,
    scope: Scope,
    config: Config,
    cwd: Path,
    *,
    targets: AbstractSet[str] | None = None,
    source_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> InitResult:
    """Validate and scaffold a new source file (or preview when ``dry_run`` is True)."""
    if not SOURCE_FILENAME_RE.match(f"{stem}.md"):
        return InitResult(
            path=Path(f"{stem}.md"),
            targets=[],
            error=f"name {stem!r} must match ^[a-z0-9][a-z0-9_-]*$ (lowercase letters, digits, '-_').",
        )
    selected, target_err = _select_init_targets(config, targets)
    if target_err is not None:
        return InitResult(path=Path(f"{stem}.md"), targets=[], error=target_err)
    try:
        resolved_src_dir = source_dir.expanduser() if source_dir is not None else None
        effective_dir = (resolved_src_dir or source_root(scope, cwd)).absolute()
        scope_dir = scope_root_dir(scope, cwd) if resolved_src_dir is None else None
    except (OSError, RuntimeError) as e:
        return InitResult(path=Path(f"{stem}.md"), targets=selected, error=f"cannot resolve source directory: {e}")
    target_path = effective_dir / f"{stem}.md"
    if (problem := _validate_init_target(target_path, force=force, scope_dir=scope_dir)) is not None:
        return InitResult(path=target_path, targets=selected, error=problem)
    frontmatter = CommentedMap(name=stem, description="TODO — describe when this agent should be invoked.")
    for key in selected:
        frontmatter[key] = deepcopy(_INIT_TARGET_DEFAULTS.get(key, {}))
    title = stem.replace("-", " ").replace("_", " ").title()
    content = _INIT_TEMPLATE.format(name=stem, title=title, frontmatter=dump_yaml(frontmatter))
    if not dry_run:
        try:
            atomic_write(target_path, content)
        except OSError as e:
            return InitResult(path=target_path, targets=selected, error=f"could not initialize {target_path}: {e}")
    return InitResult(path=target_path, targets=selected)
