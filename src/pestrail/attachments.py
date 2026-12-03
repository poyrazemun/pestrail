"""Local file validation for attachment uploads."""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path

from .client import MAX_UPLOAD_BYTES, TestRailError, read_limited

#: TestRail's documented maximum attachment size (single source: client.MAX_UPLOAD_BYTES).
MAX_ATTACHMENT_BYTES = MAX_UPLOAD_BYTES


class AttachmentError(TestRailError):
    """Raised when a local file may not be uploaded."""


def validate_attachment_path(
    raw_path: str,
    roots: Sequence[Path],
    *,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
    allow_any_path: bool = False,
) -> Path:
    """Resolve ``raw_path`` and check it is an existing, allowed, not-too-large regular file.

    * ``~`` is expanded.
    * Relative paths are resolved against the attachment roots (the first root where the
      file exists wins), never against the server's working directory, which MCP clients
      set unpredictably. Without roots, relative paths are rejected.
    * Symlinks and ``..`` are resolved *before* the root check, so a link inside a root that
      points outside it is rejected.
    * If ``roots`` is empty, uploads are refused unless ``allow_any_path`` is set (explicit
      opt-in to uploading any readable file).
    """
    if not raw_path or not raw_path.strip():
        raise AttachmentError("A file path is required.")
    if "\x00" in raw_path:
        raise AttachmentError("Invalid file path.")
    if not roots and not allow_any_path:
        raise AttachmentError(
            "Uploads require TESTRAIL_ATTACHMENT_ROOTS (or "
            "TESTRAIL_ALLOW_ANY_ATTACHMENT_PATH=true to allow any readable file)."
        )

    candidate = Path(raw_path.strip().strip('"')).expanduser()
    if not candidate.is_absolute():
        candidate = _resolve_relative(candidate, raw_path, roots)

    # Text-only checks first: nothing outside the roots is ever touched on disk. On
    # Windows, merely resolving \\host\share\file opens a network connection that can send
    # the user's NTLM credentials to that host, and different errors for missing,
    # protected or existing files would reveal what exists on the machine.
    if not _inside_roots(candidate, roots):
        raise _outside(raw_path, roots)

    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise AttachmentError(f"File not found: {raw_path}") from exc
    except (OSError, RuntimeError) as exc:
        raise AttachmentError(f"Cannot access file {raw_path}: {type(exc).__name__}") from exc

    # Checked again after resolving: a symlink or junction inside a root may point outside.
    if roots and not any(_is_within(resolved, root) for root in roots):
        raise _outside(raw_path, roots)

    if not resolved.is_file():
        raise AttachmentError(f"Not a regular file: {raw_path}")

    size = resolved.stat().st_size
    if size > max_bytes:
        raise AttachmentError(
            f"File {resolved.name} is {size / 1024 / 1024:.1f} MB; "
            f"TestRail's limit is {max_bytes // 1024 // 1024} MB."
        )
    return resolved


def read_attachment(path: Path, roots: Sequence[Path], limit: int) -> bytes:
    """Read a validated file for upload, closing the gap between the check and the read.

    validate_attachment_path checked the file by name, and something could replace it (or
    a folder on its way) with a link to another file before it is read. So the file is
    opened first, then its name is resolved and checked against the roots again, and the
    opened file must be that very file (same device and file ID). Never more than
    ``limit`` + 1 bytes are read.
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOCTTY", 0)
    # O_NONBLOCK: a pipe put in the file's place must not hang the read (no effect on
    # regular files, which is all that is accepted below).
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise AttachmentError(f"Cannot open file {path.name}: {type(exc).__name__}") from exc
    changed = f"File {path.name} changed while it was being read."
    with os.fdopen(fd, "rb") as fh:
        opened = os.fstat(fh.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise AttachmentError(f"Not a regular file: {path.name}")
        try:
            current = path.resolve(strict=True)
            named = current.stat()
        except (OSError, RuntimeError) as exc:
            raise AttachmentError(changed) from exc
        outside = roots and not any(_is_within(current, root) for root in roots)
        if outside or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise AttachmentError(changed)
        return read_limited(fh, limit, path.name)


def _resolve_relative(candidate: Path, raw_path: str, roots: Sequence[Path]) -> Path:
    if not roots:
        raise AttachmentError(
            f"Relative path {raw_path!r} is not supported: use an absolute path "
            "(or set TESTRAIL_ATTACHMENT_ROOTS so relative paths are resolved against it)."
        )
    # Only roots that contain the joined path are searched, so "..\\x" can't be used to
    # probe for files outside them.
    inside = [root / candidate for root in roots if _inside_roots(root / candidate, [root])]
    if not inside:
        raise _outside(raw_path, roots)
    for joined in inside:
        if joined.exists():
            return joined
    searched = ", ".join(str(r) for r in roots)
    raise AttachmentError(f"File not found: {raw_path} (searched in: {searched})")


def _outside(raw_path: str, roots: Sequence[Path]) -> AttachmentError:
    """The one refusal for anything outside the roots (no hint whether it exists)."""
    if not roots:
        return AttachmentError(
            f"File {raw_path} is on a network share; uploads from network paths need an "
            "attachment root on that share (TESTRAIL_ATTACHMENT_ROOTS)."
        )
    allowed = ", ".join(str(r) for r in roots)
    return AttachmentError(
        f"File {raw_path} is outside the allowed attachment directories "
        f"(TESTRAIL_ATTACHMENT_ROOTS): {allowed}"
    )


def _lexical(path: Path) -> Path:
    """Absolute, normalized path computed from the text alone (no filesystem access)."""
    return Path(os.path.abspath(path))


def _is_network_path(path: Path) -> bool:
    """UNC (\\\\host\\share), device (\\\\.\\) and \\\\?\\ paths on Windows: opening them may
    reach another machine. POSIX has no such paths (a leading // is a local path)."""
    return os.name == "nt" and str(path).startswith(("\\\\", "//"))


def _inside_roots(path: Path, roots: Sequence[Path]) -> bool:
    """Whether ``path`` lies inside one of ``roots``, decided without revealing anything
    about files outside them. Without roots (explicit opt-in), only network paths fail.

    * Network paths are compared as text only and must be inside a root on that share, so
      no other host is ever contacted.
    * Local paths are normalized by the local filesystem without requiring the file to
      exist (resolve(strict=False): symlinks, junctions, 8.3 short names), so a missing,
      protected or existing file outside the roots gets the same answer.
    """
    lexical = _lexical(path)
    if _is_network_path(lexical):
        return any(
            _is_network_path(_lexical(root)) and lexical.is_relative_to(_lexical(root))
            for root in roots
        )
    if not roots:
        return True
    try:
        normalized = path.resolve(strict=False)
    except (OSError, RuntimeError):
        normalized = lexical
    return any(_is_within(normalized, root) for root in roots)


def _is_within(path: Path, root: Path) -> bool:
    try:
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    # is_relative_to compares whole path parts, so "/data/logs2" is not inside "/data/logs".
    # WindowsPath comparisons are case-insensitive, matching NTFS semantics.
    return path.is_relative_to(root_resolved)
