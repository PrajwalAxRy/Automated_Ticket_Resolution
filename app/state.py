"""The run state machine.

Small enough to hold in your head, strict enough that an illegal transition is a
crash at the call site rather than a run that quietly ends in a state the UI has
no card for.

    QUEUED ─▶ RUNNING ─┬─▶ ANALYZED ──▶ RUNNING      (Fix upgrade, same row)
                       ├─▶ AWAITING_APPROVAL ─▶ PUBLISHING ─▶ DONE
                       ├─▶ BLOCKED   (out of scope / not reproduced / human required)
                       └─▶ FAILED    (infra, budget, turns, timeout)
"""

from __future__ import annotations

QUEUED = "QUEUED"
RUNNING = "RUNNING"
ANALYZED = "ANALYZED"
AWAITING_APPROVAL = "AWAITING_APPROVAL"
PUBLISHING = "PUBLISHING"
DONE = "DONE"
BLOCKED = "BLOCKED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"

#: States from which nothing further happens. The worktree is removed on entry to
#: any of these, and the run row stops being writable.
TERMINAL = frozenset({DONE, BLOCKED, FAILED, CANCELLED})

_LEGAL: dict[str, frozenset[str]] = {
    QUEUED: frozenset({RUNNING, FAILED, CANCELLED}),
    # ANALYZED is the Analyze-mode resting state; RUNNING re-entry is the Fix upgrade.
    RUNNING: frozenset({ANALYZED, AWAITING_APPROVAL, BLOCKED, FAILED, CANCELLED}),
    ANALYZED: frozenset({RUNNING, BLOCKED, FAILED, CANCELLED}),
    AWAITING_APPROVAL: frozenset({PUBLISHING, BLOCKED, FAILED, CANCELLED}),
    PUBLISHING: frozenset({DONE, FAILED, CANCELLED}),
    DONE: frozenset(),
    BLOCKED: frozenset(),
    FAILED: frozenset(),
    CANCELLED: frozenset(),
}

ALL_STATES = frozenset(_LEGAL)


class IllegalTransition(RuntimeError):
    """Raised when code tries to move a run somewhere the machine does not go."""


def can_transition(current: str, nxt: str) -> bool:
    return nxt in _LEGAL.get(current, frozenset())


def transition(current: str, nxt: str) -> str:
    """Validate and return `nxt`, or raise.

    Returns the new state so call sites can write `run.state = transition(...)`
    and get the check for free rather than as a separate, skippable line.
    """
    if current not in _LEGAL:
        raise IllegalTransition(f"unknown current state {current!r}")
    if nxt not in _LEGAL:
        raise IllegalTransition(f"unknown target state {nxt!r}")
    if not can_transition(current, nxt):
        legal = ", ".join(sorted(_LEGAL[current])) or "(terminal)"
        raise IllegalTransition(f"{current} -> {nxt} is not legal; allowed: {legal}")
    return nxt


def is_terminal(state: str) -> bool:
    return state in TERMINAL
