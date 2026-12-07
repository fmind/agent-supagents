"""Frontmatter models, YAML round-trip helpers, and body/extends utilities."""

import re
from copy import deepcopy
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError
from ruamel.yaml.events import AliasEvent

SOURCE_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.md$")
PARTIAL_FILENAME_RE = re.compile(r"^_[a-z0-9][a-z0-9_-]*\.md$")
BODY_SLOT = "{{BODY}}"
DIRECTIVES: tuple[str, ...] = ("OUTPUT", "APPEND_BODY")


class ParseError(Exception):
    """Raised when a source or partial cannot be parsed and must be skipped."""


class InheritedPartialError(ParseError):
    """Raised when a source or partial depends on an already-reported partial failure."""


@dataclass(slots=True)
class TargetBlock:
    """One target's parsed frontmatter and directives."""

    frontmatter: CommentedMap
    output: str | None = None
    append_body: str | None = None


@dataclass(slots=True)
class Source:
    """A parsed source file ready to be rendered for each target."""

    path: Path
    name: str
    rel_path: Path
    shared_frontmatter: CommentedMap
    body: str
    targets: dict[str, TargetBlock] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    disabled_targets: set[str] = field(default_factory=set)


def _make_yaml() -> YAML:
    yaml = YAML(typ="rt", pure=True)
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.preserve_quotes = True
    yaml.width = 4096
    composer = yaml.composer
    compose_node = composer.compose_node

    def _compose_no_alias(parent: object, index: object) -> object:
        if yaml.parser.check_event(AliasEvent):
            raise YAMLError("YAML aliases are not supported")
        return compose_node(parent, index)

    composer.compose_node = _compose_no_alias
    return yaml


def dump_yaml(data: CommentedMap) -> str:
    """Dump a frontmatter mapping using project conventions."""
    sio = StringIO()
    try:
        _make_yaml().dump(data, sio)
    except (YAMLError, RecursionError) as e:
        raise ParseError(f"frontmatter cannot be represented as YAML: {e}") from e
    return sio.getvalue()


def split_frontmatter(text: str) -> tuple[str, str]:
    """Split source text into ``(frontmatter, body)``."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines[0].rstrip() != "---":
        raise ParseError("source must begin with '---' frontmatter delimiter")
    for i, line in enumerate(lines[1:], start=1):
        if line.rstrip() == "---":
            return "\n".join(lines[1:i]), "\n".join(lines[i + 1 :]).strip("\n")
    raise ParseError("missing closing '---' frontmatter delimiter")


def parse_frontmatter(text: str) -> CommentedMap:
    """Load YAML frontmatter as a ``CommentedMap`` (empty if blank)."""
    if not text.strip():
        return CommentedMap()
    try:
        result = _make_yaml().load(text)
    except (YAMLError, RecursionError) as e:
        raise ParseError(f"invalid YAML frontmatter: {e}") from e
    if result is None:
        return CommentedMap()
    if not isinstance(result, CommentedMap):
        raise ParseError("frontmatter must be a YAML mapping at the top level")
    return result


def compute_frontmatter(shared: CommentedMap, target_fm: CommentedMap) -> CommentedMap:
    """Merge shared + target frontmatter; target overrides; shared keys keep their position."""
    out = CommentedMap()
    for mapping in (shared, target_fm):
        for k, v in mapping.items():
            out[k] = deepcopy(v)
    return out


def compute_body(shared_body: str, append_body: str | None) -> str:
    """Concatenate shared body + optional ``APPEND_BODY``, separated by one blank line."""
    if not append_body:
        return shared_body
    tail = append_body.strip("\n")
    if not tail:
        return shared_body
    return f"{shared_body.rstrip('\n')}\n\n{tail}"


def parse_extends(value: object) -> list[str]:
    """Normalize and validate an ``extends`` partial reference or list."""
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, list) and value and all(isinstance(item, str) for item in value):
        items = list(value)
    else:
        raise ParseError("'extends' must be a partial name or non-empty list of partial names")
    out: list[str] = []
    for raw in items:
        if not raw or raw != raw.strip() or "/" in raw or "\\" in raw:
            raise ParseError(f"invalid partial reference in 'extends': {raw!r}")
        filename = raw if raw.endswith(".md") else f"{raw}.md"
        if not PARTIAL_FILENAME_RE.match(filename):
            raise ParseError(f"invalid partial reference in 'extends': {raw!r}; expected '_name' or '_name.md'")
        out.append(filename)
    return out
