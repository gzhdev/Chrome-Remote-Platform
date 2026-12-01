"""Safe Profile / Download directory validation preventing traversal, symlinks, and junctions."""

from __future__ import annotations

import ctypes
import os
import re
import sys
from pathlib import Path

from rbp_protocol import ErrorCode

UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


class UnsafePathError(ValueError):
    """Raised when a profile or instance ID fails path confinement checks."""

    def __init__(self, message: str) -> None:
        self.code = ErrorCode.VALIDATION_FAILED
        super().__init__(message)


def validate_uuid_segment(value: str) -> str:
    """Validate that value is strictly a canonical lowercase UUID segment."""
    if not isinstance(value, str) or not value:
        raise UnsafePathError("Profile/Instance ID must be a non-empty string")
    if any(ch in value for ch in ("/", "\\", ":", "\x00", "..", " ")):
        raise UnsafePathError(f"Unsafe characters in identifier: {value!r}")
    if value.upper() in _WINDOWS_RESERVED_NAMES:
        raise UnsafePathError(f"Reserved device name rejected: {value!r}")
    if not UUID_PATTERN.fullmatch(value):
        raise UnsafePathError(f"Identifier must be canonical lowercase UUID: {value!r}")
    return value


def is_reparse_point_or_symlink(path: Path) -> bool:
    """Detect POSIX symlinks AND Windows symlinks/NTFS directory junctions."""
    if os.path.islink(path):
        return True
    if sys.platform == "win32" and path.exists():
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        if attrs != INVALID_FILE_ATTRIBUTES and (attrs & FILE_ATTRIBUTE_REPARSE_POINT):
            return True
    return False


def resolve_safe_subdir(root_dir: Path, segment: str) -> Path:
    """Resolve root_dir / segment safely without allowing symlinks, junctions, or escape."""
    validate_uuid_segment(segment)
    root_resolved = root_dir.resolve()
    # Ensure root itself is not a junction/symlink
    if root_dir.exists() and is_reparse_point_or_symlink(root_dir):
        raise UnsafePathError(f"Root directory {root_dir} cannot be a symlink or junction")

    candidate = root_dir / segment
    if candidate.exists() and is_reparse_point_or_symlink(candidate):
        raise UnsafePathError(f"Target path {candidate} cannot be a symlink or junction")

    resolved = candidate.resolve()
    if not resolved.is_relative_to(root_resolved) or resolved == root_resolved:
        raise UnsafePathError(f"Resolved path {resolved} escapes root {root_resolved}")
    return resolved
