"""In-process run registry and the global repo lock.

Deliberately *not* FastAPI `BackgroundTasks`: those hand back no handle, so there
is no way to cancel a run. A module-level dict of `RunHandle` costs ten lines and
buys cancel, approval gating, and live subscriber fan-out.

Single process, `--workers 1`. Multiple uvicorn workers would each get their own
copy of this dict and silently drop half the events.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

#: One run at a time. The worktree, the fork remote and the disk are all shared,
#: and a second concurrent run buys nothing on a single-box demo. Callers that
#: cannot acquire it should show "queued behind run X" rather than block silently.
REPO_LOCK = asyncio.Lock()


@dataclass
class RunHandle:
    run_id: str
    task: asyncio.Task | None = None

    #: Live SSE subscribers. Each is an unbounded queue of event dicts; a slow
    #: consumer costs memory, not correctness, because the DB is the real log.
    subscribers: set[asyncio.Queue] = field(default_factory=set)

    #: Set by POST /approve to release AWAITING_APPROVAL (PR push + JIRA comment).
    approval: asyncio.Event = field(default_factory=asyncio.Event)

    #: Set by POST /cancel. The pipeline checks it between phases; the task is
    #: also hard-cancelled, this is for a clean state write on the way out.
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)

    def publish(self, event: dict) -> None:
        """Fan out to live subscribers. Never raises -- delivery is best-effort by
        design, since a reconnect replays from SQLite."""
        for q in list(self.subscribers):
            try:
                q.put_nowait(event)
            except Exception:
                self.subscribers.discard(q)


RUNS: dict[str, RunHandle] = {}


def handle(run_id: str) -> RunHandle:
    """Get or create the handle for a run. Creating on demand means an SSE client
    can subscribe to a run that was started before this process booted (it will
    get pure DB replay, which is exactly right)."""
    h = RUNS.get(run_id)
    if h is None:
        h = RunHandle(run_id=run_id)
        RUNS[run_id] = h
    return h


def drop(run_id: str) -> None:
    RUNS.pop(run_id, None)
