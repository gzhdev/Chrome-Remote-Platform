"""Domain enums and validated state machine transitions for RBP."""

from __future__ import annotations

from enum import StrEnum
from typing import overload

from rbp_protocol.errors import ErrorCode


class PrincipalType(StrEnum):
    USER = "user"
    SERVICE_ACCOUNT = "service_account"


class PrincipalRole(StrEnum):
    PLATFORM_ADMIN = "platform_admin"
    PROJECT_ADMIN = "project_admin"
    OPERATOR = "operator"


class ProfileMode(StrEnum):
    PERSISTENT = "persistent"
    EPHEMERAL = "ephemeral"


class ProfileStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DELETING = "DELETING"
    DELETED = "DELETED"


class ProfileAclRole(StrEnum):
    USER = "user"
    MANAGER = "manager"


class NodeState(StrEnum):
    PENDING = "PENDING"
    ONLINE = "ONLINE"
    DEGRADED = "DEGRADED"
    OFFLINE = "OFFLINE"


class InstanceState(StrEnum):
    CREATING = "CREATING"
    STARTING = "STARTING"
    READY = "READY"
    BUSY = "BUSY"
    UNHEALTHY = "UNHEALTHY"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


OCCUPIED_INSTANCE_STATES: frozenset[InstanceState] = frozenset(
    {
        InstanceState.CREATING,
        InstanceState.STARTING,
        InstanceState.READY,
        InstanceState.BUSY,
        InstanceState.UNHEALTHY,
        InstanceState.STOPPING,
    }
)


INSTANCE_TRANSITIONS: dict[InstanceState, frozenset[InstanceState]] = {
    InstanceState.CREATING: frozenset({InstanceState.STARTING, InstanceState.FAILED}),
    InstanceState.STARTING: frozenset({InstanceState.READY, InstanceState.FAILED}),
    InstanceState.READY: frozenset({InstanceState.BUSY, InstanceState.STOPPING, InstanceState.UNHEALTHY}),
    InstanceState.BUSY: frozenset({InstanceState.READY, InstanceState.UNHEALTHY, InstanceState.STOPPING}),
    InstanceState.UNHEALTHY: frozenset({InstanceState.READY, InstanceState.FAILED, InstanceState.STOPPING}),
    InstanceState.STOPPING: frozenset({InstanceState.STOPPED}),
    InstanceState.FAILED: frozenset({InstanceState.STOPPED}),
    InstanceState.STOPPED: frozenset(),
}


class LeaseState(StrEnum):
    REQUESTED = "REQUESTED"
    WAITING = "WAITING"
    ACTIVE = "ACTIVE"
    GRACE = "GRACE"
    RELEASING = "RELEASING"
    REVOKING = "REVOKING"
    RELEASED = "RELEASED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


ACTIVE_LEASE_STATES: frozenset[LeaseState] = frozenset(
    {
        LeaseState.ACTIVE,
        LeaseState.GRACE,
        LeaseState.RELEASING,
        LeaseState.REVOKING,
    }
)

TERMINAL_LEASE_STATES: frozenset[LeaseState] = frozenset(
    {
        LeaseState.RELEASED,
        LeaseState.CANCELLED,
        LeaseState.FAILED,
    }
)


LEASE_TRANSITIONS: dict[LeaseState, frozenset[LeaseState]] = {
    LeaseState.REQUESTED: frozenset({LeaseState.WAITING, LeaseState.ACTIVE, LeaseState.FAILED}),
    LeaseState.WAITING: frozenset({LeaseState.ACTIVE, LeaseState.CANCELLED, LeaseState.FAILED}),
    LeaseState.ACTIVE: frozenset(
        {LeaseState.GRACE, LeaseState.RELEASING, LeaseState.REVOKING, LeaseState.FAILED}
    ),
    LeaseState.GRACE: frozenset({LeaseState.ACTIVE, LeaseState.RELEASING, LeaseState.REVOKING}),
    LeaseState.RELEASING: frozenset({LeaseState.RELEASED}),
    LeaseState.REVOKING: frozenset({LeaseState.RELEASED}),
    LeaseState.RELEASED: frozenset(),
    LeaseState.CANCELLED: frozenset(),
    LeaseState.FAILED: frozenset(),
}


class AcquisitionState(StrEnum):
    WAITING = "WAITING"
    FULFILLED = "FULFILLED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


class TunnelState(StrEnum):
    CONNECTING = "CONNECTING"
    OPEN = "OPEN"
    CLOSED = "CLOSED"


class CaptureState(StrEnum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class InvalidStateTransitionError(ValueError):
    """Raised when an illegal instance or lease state transition is attempted."""

    code: ErrorCode = ErrorCode.INVALID_STATE_TRANSITION

    def __init__(self, entity: str, current: StrEnum, target: StrEnum) -> None:
        self.entity = entity
        self.current = current
        self.target = target
        super().__init__(f"Invalid {entity} transition: {current.value} -> {target.value}")


@overload
def assert_transition(current: InstanceState, target: InstanceState) -> InstanceState: ...


@overload
def assert_transition(current: LeaseState, target: LeaseState) -> LeaseState: ...


def assert_transition(
    current: InstanceState | LeaseState,
    target: InstanceState | LeaseState,
) -> InstanceState | LeaseState:
    """Validate a state machine transition and return target, or raise InvalidStateTransitionError."""
    if isinstance(current, InstanceState) and isinstance(target, InstanceState):
        if target not in INSTANCE_TRANSITIONS[current]:
            raise InvalidStateTransitionError("instance", current, target)
        return target
    if isinstance(current, LeaseState) and isinstance(target, LeaseState):
        if target not in LEASE_TRANSITIONS[current]:
            raise InvalidStateTransitionError("lease", current, target)
        return target
    raise TypeError(f"Mismatched state types: {type(current).__name__} -> {type(target).__name__}")
