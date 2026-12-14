"""Parse Markdown sources, ``_*.md`` partials, and DAG inheritance."""

import errno
import os
import stat
from collections.abc import Set as AbstractSet
from copy import deepcopy
from pathlib import Path

from ruamel.yaml.comments import CommentedMap

from supagents.config import DEFAULT_TARGETS, Config, Scope, scope_root_dir, source_root
from supagents.frontmatter import (
    BODY_SLOT,
    DIRECTIVES,
    PARTIAL_FILENAME_RE,
    SOURCE_FILENAME_RE,
    InheritedPartialError,
    ParseError,
    Source,
    TargetBlock,
    compute_body,
    compute_frontmatter,
    parse_extends,
    parse_frontmatter,
    split_frontmatter,
)
from supagents.fs import (
    NonRegularFileError,
    check_parent_dirs,
    escapes_scope,
    has_control_chars,
    read_regular_utf8,
)

__all__ = [
    "collect_sources",
    "iter_markdown_files",
    "merge_sources",
    "parse_source",
    "resolve_inheritance",
]


def _parse_target_block(name: str, value: object, src: Source) -> TargetBlock | None:
    """Parse one target block, appending warnings/errors to ``src``."""
    if value is None:
        return TargetBlock(frontmatter=CommentedMap())
    if not isinstance(value, CommentedMap):
        src.warnings.append(f"target {name!r} must be a YAML mapping (got {type(value).__name__}); skipping")
        return None

    fm = CommentedMap()
    output: str | None = None
    append_body: str | None = None
    for k, v in value.items():
        if not isinstance(k, str):
            src.warnings.append(f"non-string key {k!r} in target {name!r} ignored")
            continue
        if not k.isupper():
            fm[k] = v
            continue
        match k:
            case "OUTPUT":
                if not isinstance(v, str) or not v.strip() or has_control_chars(v):
                    src.errors.append(
                        f"directive 'OUTPUT' in target {name!r} must be a non-empty path string "
                        f"without control characters; skipping this target's emit"
                    )
                    return None
                output = v
            case "APPEND_BODY":
                if v is None:
                    append_body = ""
                elif isinstance(v, str):
                    append_body = v
                else:
                    src.warnings.append(f"directive 'APPEND_BODY' in target {name!r} must be a string; ignored")
            case _:
                src.warnings.append(f"unknown directive {k!r} in target {name!r} (known: {', '.join(DIRECTIVES)})")
    return TargetBlock(frontmatter=fm, output=output, append_body=append_body)


def _populate_source_fields(src: Source, fm: CommentedMap, known_targets: AbstractSet[str]) -> None:
    for key, value in fm.items():
        if not isinstance(key, str):
            src.warnings.append(f"non-string top-level key {key!r} ignored")
            continue
        if key == "extends":
            continue
        if not key.isupper():
            src.shared_frontmatter[key] = value
            continue
        if key not in known_targets:
            src.warnings.append(f"unknown top-level key {key!r} (known targets: {', '.join(sorted(known_targets))})")
            continue
        if value is False:
            src.disabled_targets.add(key)
            continue
        block = _parse_target_block(key, value, src)
        if block is not None:
            src.targets[key] = block
        else:
            src.disabled_targets.add(key)


def _read_source_file(path: Path, *, kind: str, partial: bool, allowed_root: Path | None) -> str:
    if allowed_root is not None and not path.resolve().is_relative_to(allowed_root):
        raise ParseError(f"{kind} resolves outside allowed root: {path.name}")
    try:
        return read_regular_utf8(path, follow_symlinks=not partial)
    except NonRegularFileError as e:
        raise ParseError(f"{kind} is not a regular file: {path.name}") from e
    except OSError as e:
        if partial and e.errno == errno.ELOOP:
            raise ParseError(f"refusing symlinked partial: {path.name}") from e
        raise


def _parse_single(
    path: Path,
    root: Path,
    known_targets: AbstractSet[str],
    *,
    partial: bool = False,
    allowed_root: Path | None = None,
) -> tuple[Source, list[str]]:
    """Parse one concrete source or ``_*.md`` partial without resolving ``extends``."""
    pattern = PARTIAL_FILENAME_RE if partial else SOURCE_FILENAME_RE
    kind = "partial" if partial else "source"
    if not pattern.match(path.name):
        raise ParseError(f"{kind} filename must match {pattern.pattern} (got {path.name!r})")

    raw_text = _read_source_file(path, kind=kind, partial=partial, allowed_root=allowed_root)
    fm_text, body = split_frontmatter(raw_text.removeprefix("\ufeff"))
    fm = parse_frontmatter(fm_text)
    extends_list = parse_extends(fm["extends"]) if "extends" in fm else []

    if not partial and not extends_list and not body.strip():
        raise ParseError("body must contain non-whitespace content")
    if partial and body.count(BODY_SLOT) > 1:
        raise ParseError("partial body may contain at most one {{BODY}} placeholder")

    try:
        rel_path = Path(os.path.normpath(path.absolute())).relative_to(Path(os.path.normpath(root.absolute())))
    except ValueError:
        rel_path = Path(path.name)

    src = Source(path=path, name=path.stem, rel_path=rel_path, shared_frontmatter=CommentedMap(), body=body)
    _populate_source_fields(src, fm, known_targets)
    if partial and (src.errors or src.warnings):
        raise ParseError(f"invalid partial {path.name}: {(src.errors or src.warnings)[0]}")
    return src, extends_list


def _merge_body(base_body: str, child_body: str, *, is_partial: bool) -> str:
    c_stripped = child_body.strip()
    if not base_body.strip():
        return child_body if c_stripped else ""
    if BODY_SLOT not in base_body:
        return compute_body(base_body, child_body) if c_stripped else base_body
    if not c_stripped:
        if not is_partial:
            raise ParseError("body must contain non-whitespace content when partial uses {{BODY}}")
        return base_body
    c_trimmed = child_body.strip("\n")
    if is_partial and BODY_SLOT not in child_body:
        merged = base_body.replace(BODY_SLOT, f"{c_trimmed}\n\n{BODY_SLOT}", 1).strip("\n")
    else:
        merged = base_body.replace(BODY_SLOT, c_trimmed, 1).strip("\n")
    if is_partial and merged.count(BODY_SLOT) > 1:
        raise ParseError("merged partial body may contain at most one {{BODY}} placeholder")
    return merged


def merge_sources(base: Source, child: Source, *, is_partial: bool) -> Source:
    """Merge ``base`` and ``child`` sources with ``child`` taking precedence."""
    shared = compute_frontmatter(base.shared_frontmatter, child.shared_frontmatter)
    merged_targets: dict[str, TargetBlock] = {
        k: deepcopy(v) for k, v in base.targets.items() if k not in child.disabled_targets
    }
    for tname, cblock in child.targets.items():
        if tname in merged_targets:
            bblock = merged_targets[tname]
            merged_append = (
                compute_body(bblock.append_body, cblock.append_body) if bblock.append_body else cblock.append_body
            )
            merged_targets[tname] = TargetBlock(
                frontmatter=compute_frontmatter(bblock.frontmatter, cblock.frontmatter),
                output=cblock.output if cblock.output is not None else bblock.output,
                append_body=merged_append,
            )
        else:
            merged_targets[tname] = deepcopy(cblock)

    return Source(
        path=child.path,
        name=child.name,
        rel_path=child.rel_path,
        shared_frontmatter=shared,
        body=_merge_body(base.body, child.body, is_partial=is_partial),
        targets=merged_targets,
        warnings=list(dict.fromkeys([*base.warnings, *child.warnings])),
        errors=list(dict.fromkeys([*base.errors, *child.errors])),
        disabled_targets=(base.disabled_targets - set(child.targets)) | child.disabled_targets,
    )


def _get_raw_source(
    target_path: Path,
    root: Path,
    known_targets: AbstractSet[str],
    cache: dict[Path, tuple[Source, list[str]]],
    *,
    is_part: bool,
    allowed_root: Path | None = None,
) -> tuple[Source, list[str]]:
    if not is_part:
        return _parse_single(target_path, root, known_targets, partial=False, allowed_root=allowed_root)
    if target_path.is_symlink():
        raise ParseError(f"refusing symlinked partial: {target_path.name}")
    resolved = target_path.resolve()
    if resolved not in cache:
        cache[resolved] = _parse_single(target_path, root, known_targets, partial=True)
    return cache[resolved]


def _visit_partial(
    partial_path: Path,
    root: Path,
    known_targets: AbstractSet[str],
    cache: dict[Path, tuple[Source, list[str]]],
    failed_partials: AbstractSet[Path] | None,
    visiting: tuple[Path, ...],
    seen: set[Path],
    ordered: list[Source],
) -> None:
    if failed_partials is not None and partial_path in failed_partials:
        raise InheritedPartialError(f"inherited partial failed: {partial_path.name}")
    if not partial_path.is_symlink() and not partial_path.is_file():
        raise ParseError(f"extended partial does not exist: {partial_path.name}")
    raw_src, parent_refs = _get_raw_source(partial_path, root, known_targets, cache, is_part=True)
    resolved = partial_path.resolve()
    if resolved in visiting:
        cycle = " -> ".join(p.name for p in (*visiting, resolved))
        raise ParseError(f"cyclic partial inheritance: {cycle}")
    if resolved in seen:
        return
    next_visiting = (*visiting, resolved)
    for ref in parent_refs:
        _visit_partial(root / ref, root, known_targets, cache, failed_partials, next_visiting, seen, ordered)
    seen.add(resolved)
    ordered.append(raw_src)


def resolve_inheritance(
    path: Path,
    root: Path,
    known_targets: AbstractSet[str],
    *,
    partial: bool,
    raw_cache: dict[Path, tuple[Source, list[str]]] | None = None,
    failed_partials: AbstractSet[Path] | None = None,
    allowed_root: Path | None = None,
) -> Source:
    """Parse ``path`` and apply deduplicated post-order ``extends`` ancestors."""
    cache = raw_cache if raw_cache is not None else {}
    raw_leaf, leaf_extends = _get_raw_source(
        path, root, known_targets, cache, is_part=partial, allowed_root=allowed_root
    )
    if not leaf_extends:
        return raw_leaf

    visiting = (path.resolve(),)
    seen: set[Path] = set()
    ancestors: list[Source] = []
    for ref in leaf_extends:
        _visit_partial(root / ref, root, known_targets, cache, failed_partials, visiting, seen, ancestors)

    acc = ancestors[0]
    for ancestor in ancestors[1:]:
        acc = merge_sources(acc, ancestor, is_partial=True)
    merged = merge_sources(acc, raw_leaf, is_partial=partial)
    if not partial and not merged.body.strip():
        raise ParseError("body must contain non-whitespace content")
    return merged


def parse_source(path: Path, root: Path, known_targets: AbstractSet[str] | None = None) -> Source:
    """Read and parse a concrete source file into a ``Source`` value."""
    targets: AbstractSet[str] = DEFAULT_TARGETS.keys() if known_targets is None else known_targets
    return resolve_inheritance(path, root, targets, partial=False)


def iter_markdown_files(root: Path, *, partial: bool = False) -> list[Path]:
    """Enumerate concrete sources (``partial=False``) or ``_*.md`` partials (``partial=True``)."""
    return sorted(
        path
        for path in root.iterdir()
        if path.suffix == ".md"
        and path.name.startswith("_") is partial
        and (path.is_symlink() or stat.S_ISREG(path.stat().st_mode))
    )


def _resolve_collect_root(
    scope: Scope, cwd: Path, source_dir: Path | None, *, require_exists: bool
) -> tuple[Path | None, Path | None, list[tuple[Path, str]]]:
    if source_dir is None:
        root = source_root(scope, cwd)
        scope_dir = scope_root_dir(scope, cwd)
        try:
            exists_or_link = root.exists() or root.is_symlink()
            if exists_or_link and escapes_scope(root, scope_dir, enforce_always=True):
                return None, None, [(root, f"source directory resolves outside {scope_dir}")]
            if (parent_err := check_parent_dirs(root)) is not None:
                return None, None, [(root, parent_err)]
            if require_exists and not root.is_dir():
                return None, None, [(root, "source directory does not exist")]
            return root, scope_dir.resolve(), []
        except (OSError, RuntimeError) as e:
            return None, None, [(root, str(e))]
    try:
        root = source_dir.expanduser()
        is_dir = root.is_dir()
        allowed_root = root.resolve() if is_dir else None
    except (OSError, RuntimeError) as e:
        return None, None, [(source_dir, str(e))]
    if not is_dir:
        return None, None, [(root, "source directory does not exist")]
    return root, allowed_root, []


def _validate_partial_postorder(
    ppath: Path,
    *,
    root: Path,
    known_targets: AbstractSet[str],
    raw_cache: dict[Path, tuple[Source, list[str]]],
    partial_set: AbstractSet[Path],
    failed: set[Path],
    validated: set[Path],
    fatal_errors: list[tuple[Path, str]],
    stack: tuple[Path, ...],
) -> None:
    if ppath in failed or ppath in validated:
        return
    _, parent_refs = raw_cache[ppath.resolve()]
    for ref in parent_refs:
        parent = root / ref
        if parent in stack:
            cycle_paths = stack[stack.index(parent) :]
            cycle = " -> ".join(p.name for p in (*cycle_paths, parent))
            fatal_errors.append((cycle_paths[0], f"cyclic partial inheritance: {cycle}"))
            failed.update(cycle_paths)
            return
        if parent in partial_set:
            _validate_partial_postorder(
                parent,
                root=root,
                known_targets=known_targets,
                raw_cache=raw_cache,
                partial_set=partial_set,
                failed=failed,
                validated=validated,
                fatal_errors=fatal_errors,
                stack=(*stack, parent),
            )
        if parent in failed:
            failed.add(ppath)
            return
    try:
        resolve_inheritance(
            ppath,
            root,
            known_targets,
            partial=True,
            raw_cache=raw_cache,
            failed_partials=failed,
        )
    except (ParseError, OSError, UnicodeError) as e:
        fatal_errors.append((ppath, str(e)))
        failed.add(ppath)
    else:
        validated.add(ppath)


def _validate_partials(
    partial_paths: list[Path],
    root: Path,
    known_targets: AbstractSet[str],
    fatal_errors: list[tuple[Path, str]],
) -> tuple[dict[Path, tuple[Source, list[str]]], set[Path]]:
    raw_cache: dict[Path, tuple[Source, list[str]]] = {}
    failed: set[Path] = set()
    for ppath in partial_paths:
        if ppath.is_symlink():
            fatal_errors.append((ppath, f"refusing symlinked partial: {ppath.name}"))
            failed.add(ppath)
            continue
        try:
            raw_cache[ppath.resolve()] = _parse_single(ppath, root, known_targets, partial=True)
        except (ParseError, OSError, UnicodeError) as e:
            fatal_errors.append((ppath, str(e)))
            failed.add(ppath)
    partial_set = set(partial_paths)
    validated: set[Path] = set()
    for ppath in partial_paths:
        _validate_partial_postorder(
            ppath,
            root=root,
            known_targets=known_targets,
            raw_cache=raw_cache,
            partial_set=partial_set,
            failed=failed,
            validated=validated,
            fatal_errors=fatal_errors,
            stack=(ppath,),
        )
    return raw_cache, failed


def collect_sources(
    scope: Scope,
    config: Config,
    cwd: Path,
    source_dir: Path | None = None,
    *,
    require_exists: bool = False,
) -> tuple[list[Source], list[Path], list[tuple[Path, str]]]:
    """Parse every source and partial in ``scope``.

    Returns ``(sources, partial_paths, fatal_errors)``.
    """
    root, allowed_root, root_errors = _resolve_collect_root(scope, cwd, source_dir, require_exists=require_exists)
    if root is None:
        return [], [], root_errors
    try:
        paths = iter_markdown_files(root, partial=False)
        partial_paths = iter_markdown_files(root, partial=True)
    except FileNotFoundError as e:
        if source_dir is None and not root.exists() and not root.is_symlink():
            return [], [], []
        return [], [], [(root, str(e))]
    except OSError as e:
        return [], [], [(root, str(e))]

    known_targets = set(config.targets)
    fatal_errors: list[tuple[Path, str]] = []
    raw_cache, failed_partials = _validate_partials(partial_paths, root, known_targets, fatal_errors)
    sources: list[Source] = []
    for path in paths:
        try:
            src = resolve_inheritance(
                path,
                root,
                known_targets,
                partial=False,
                raw_cache=raw_cache,
                failed_partials=failed_partials,
                allowed_root=allowed_root,
            )
        except InheritedPartialError:
            continue
        except (ParseError, OSError, UnicodeError) as e:
            fatal_errors.append((path, str(e)))
            continue
        sources.append(src)
    return sources, partial_paths, fatal_errors
