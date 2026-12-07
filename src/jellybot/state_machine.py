"""Request state machine. The only legal way to change a request's state."""

from __future__ import annotations

from .models import TERMINAL_STATES
from .models import RequestState as S

_CANCELLABLE = {
    S.RESOLVING,
    S.AWAITING_IDENTITY,
    S.SEARCHING,
    S.AWAITING_APPROVAL,
    S.AWAITING_EXCEPTION,
    S.GRABBING,
    S.QUEUED,
    S.DOWNLOADING,
    S.STALLED,
}

# States in which the owner has approved an exact release (the only way into GRABBING).
APPROVAL_STATES = frozenset({S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION})

TRANSITIONS: dict[S, frozenset[S]] = {
    S.RESOLVING: frozenset({S.SEARCHING, S.AWAITING_IDENTITY, S.FAILED, S.CANCELLED}),
    S.AWAITING_IDENTITY: frozenset({S.SEARCHING, S.REJECTED, S.CANCELLED}),
    S.SEARCHING: frozenset({S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION, S.FAILED, S.CANCELLED}),
    S.AWAITING_APPROVAL: frozenset({S.GRABBING, S.SEARCHING, S.REJECTED, S.CANCELLED}),
    S.AWAITING_EXCEPTION: frozenset({S.GRABBING, S.SEARCHING, S.REJECTED, S.CANCELLED}),
    # GRABBING: approved release missing/changed in the *arr -> re-proposed (back to an approval state).
    S.GRABBING: frozenset({S.QUEUED, S.AWAITING_APPROVAL, S.AWAITING_EXCEPTION, S.FAILED, S.CANCELLED}),
    S.QUEUED: frozenset({S.DOWNLOADING, S.IMPORTING, S.STALLED, S.FAILED, S.CANCELLED, S.SEARCHING}),
    # DOWNLOADING -> SEARCHING: the owner swapped the release (/alt); the old torrent is removed first.
    S.DOWNLOADING: frozenset({S.STALLED, S.IMPORTING, S.FAILED, S.CANCELLED, S.SEARCHING}),
    S.STALLED: frozenset({S.DOWNLOADING, S.IMPORTING, S.SEARCHING, S.FAILED, S.CANCELLED}),
    S.IMPORTING: frozenset({S.CHECKING_SUBTITLES, S.AVAILABLE, S.FAILED}),
    # Missing SRT never fails playable media: CHECKING_SUBTITLES only goes to AVAILABLE.
    S.CHECKING_SUBTITLES: frozenset({S.AVAILABLE}),
    S.AVAILABLE: frozenset(),
    S.FAILED: frozenset({S.SEARCHING}),  # owner-approved retry only (searches again, re-proposes)
    S.REJECTED: frozenset(),
    S.CANCELLED: frozenset(),
}

assert all(src in APPROVAL_STATES for src, dst in TRANSITIONS.items() if S.GRABBING in dst), \
    "GRABBING must only be reachable from an owner-approval state"
assert set(TRANSITIONS) == set(S), "every state needs a transition entry"
assert all(not TRANSITIONS[t] or t is S.FAILED for t in TERMINAL_STATES)


class IllegalTransition(Exception):
    def __init__(self, current: S, target: S):
        super().__init__(f"illegal transition {current.value} -> {target.value}")
        self.current = current
        self.target = target


def can_transition(current: S, target: S) -> bool:
    return target in TRANSITIONS[current]


def check_transition(current: S, target: S) -> None:
    if not can_transition(current, target):
        raise IllegalTransition(current, target)


def is_cancellable(state: S) -> bool:
    return state in _CANCELLABLE


# Discord-facing label for each state (never reveals internals).
PUBLIC_LABEL: dict[S, str] = {
    S.RESOLVING: "Checking title",
    S.AWAITING_IDENTITY: "Awaiting approval",
    S.SEARCHING: "Searching",
    S.AWAITING_APPROVAL: "Awaiting approval",
    S.AWAITING_EXCEPTION: "Awaiting approval",
    S.GRABBING: "Starting download",
    S.QUEUED: "Queued",
    S.DOWNLOADING: "Downloading",
    S.STALLED: "Stalled",
    S.IMPORTING: "Importing",
    S.CHECKING_SUBTITLES: "Checking subtitles",
    S.AVAILABLE: "Available",
    S.FAILED: "Failed",
    S.REJECTED: "Rejected",
    S.CANCELLED: "Cancelled",
}
