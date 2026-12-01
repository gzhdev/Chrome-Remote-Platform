"""Node tag validation and effective capacity helpers."""

from __future__ import annotations

import re

from rbp_protocol import ErrorCode

from rbp_control.errors import AppError

TAG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9:._-]{0,62}$")


def validate_tags(tags: list[str]) -> list[str]:
    """Validate and deduplicate node tags while preserving order."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for tag in tags:
        if not TAG_PATTERN.fullmatch(tag):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                f"Invalid node tag {tag!r}: must match {TAG_PATTERN.pattern}",
            )
        if tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    return cleaned


def compute_effective_capacity(reported_max: int, policy_max: int | None) -> int:
    """Compute effective node instance capacity = min(reported, policy) when policy is set."""
    if policy_max is None:
        return reported_max
    return min(reported_max, policy_max)
