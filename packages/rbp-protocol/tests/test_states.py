"""Parametrized unit tests for instance and lease state machines."""

from __future__ import annotations

import pytest
from rbp_protocol import (
    INSTANCE_TRANSITIONS,
    LEASE_TRANSITIONS,
    ErrorCode,
    InstanceState,
    InvalidStateTransitionError,
    LeaseState,
    assert_transition,
)

ALL_INSTANCE_PAIRS = [(src, dst) for src in InstanceState for dst in InstanceState]
ALL_LEASE_PAIRS = [(src, dst) for src in LeaseState for dst in LeaseState]


@pytest.mark.parametrize(("src", "dst"), ALL_INSTANCE_PAIRS)
def test_instance_state_transitions(src: InstanceState, dst: InstanceState) -> None:
    if dst in INSTANCE_TRANSITIONS[src]:
        assert assert_transition(src, dst) == dst
    else:
        with pytest.raises(InvalidStateTransitionError) as exc_info:
            assert_transition(src, dst)
        assert exc_info.value.code == ErrorCode.INVALID_STATE_TRANSITION


@pytest.mark.parametrize(("src", "dst"), ALL_LEASE_PAIRS)
def test_lease_state_transitions(src: LeaseState, dst: LeaseState) -> None:
    if dst in LEASE_TRANSITIONS[src]:
        assert assert_transition(src, dst) == dst
    else:
        with pytest.raises(InvalidStateTransitionError) as exc_info:
            assert_transition(src, dst)
        assert exc_info.value.code == ErrorCode.INVALID_STATE_TRANSITION
