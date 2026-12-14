"""Low-level filesystem, path containment, control-character, and atomic write helpers."""

import errno
import os
import stat
import tempfile
import threading
from pathlib import Path

_UMASK_LOCK = threading.Lock()


class NonRegularFileError(OSError):
    """Raised when a path exists but is not a regular file."""


def has_control_chars(text: str) -> bool:
    """Return True if ``text`` contains ASCII C0/C1 controls or Unicode line separators."""
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or ch in ("\u2028", "\u2029") for ch in text)


def read_regular_utf8(path: Path, *, follow_symlinks: bool = False) -> str:
    """Open ``path`` atomically, reject non-regular files, and decode as UTF-8."""
    if not follow_symlinks and not hasattr(os, "O_NOFOLLOW") and path.is_symlink():
        raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(path))
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if not follow_symlinks:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NonRegularFileError(errno.EINVAL, "not a regular file", str(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        return stream.read()


def escapes_scope(path: Path, scope_dir: Path, *, enforce_always: bool = False) -> bool:
    """Return True when ``path`` resolves outside ``scope_dir`` unexpectedly."""
    resolved_scope = scope_dir.resolve()
    if enforce_always:
        return not path.resolve().is_relative_to(resolved_scope)
    lexical_path = Path(os.path.normpath(path))
    lexical_scope = Path(os.path.normpath(scope_dir))
    if lexical_path.is_relative_to(lexical_scope):
        return not path.resolve().is_relative_to(resolved_scope)
    return False


def _base_ancestor_symlinks(base: Path) -> set[Path]:
    """Collect symlink components that are ancestors of ``base`` itself (e.g., macOS ``/var``)."""
    norm_base = Path(os.path.normpath(base.absolute()))
    allowed: set[Path] = set()
    cur = Path(norm_base.anchor)
    for part in norm_base.parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            allowed.add(cur)
            cur = cur.resolve()
    return allowed


def find_symlink_under(path: Path, base: Path) -> Path | None:
    """Return the first symlink traversed along ``path`` outside ``base``'s own ancestors."""
    allowed = _base_ancestor_symlinks(base)
    abs_path = path.absolute()
    cur = Path(abs_path.anchor)
    for part in abs_path.parts[1:]:
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        if cur.is_symlink():
            if cur in allowed:
                cur = cur.resolve()
            else:
                return cur
    return None


def check_parent_dirs(parent: Path) -> str | None:
    """Reject broken symlinks or non-directory ancestors along ``parent``."""
    for cur in (parent, *parent.parents):
        if cur.is_symlink() and not cur.exists():
            return f"refusing broken symlink in source path: {cur}"
        if cur.exists():
            return None if cur.is_dir() else f"{cur} exists and is not a directory."
    return None


def current_umask() -> int:
    """Return the process umask without leaving a fail-open window."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("Umask:"):
                return int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    with _UMASK_LOCK:
        umask = os.umask(0o077)
        try:
            return umask
        finally:
            os.umask(umask)


def atomic_write(path: Path, content: str, *, skip_if_unchanged: bool = True) -> bool:
    """Write ``content`` to ``path`` atomically with fsync. Return True if changed."""
    if skip_if_unchanged and path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except (OSError, UnicodeError):
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as tf:
            tmp = Path(tf.name)
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        tmp.chmod(0o666 & ~current_umask())
        tmp.replace(path)
    except BaseException:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise
    return True
