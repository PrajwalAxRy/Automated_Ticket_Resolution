"""`emit()` -- the one function every phase uses to say anything.

Ordering is the whole point: **persist, then publish**. If we published first and
crashed before the insert, a live viewer would have seen an event that a refresh
could never reproduce. Doing it this way makes the DB a strict superset of what
any client saw.

`persist=False` is for streaming deltas only. Live viewers get typing; refreshers
get finished blocks; the events table stays ~20x smaller.
"""

from __future__ import annotations

import time
from typing import Any

from . import config, db, registry

# --- Event taxonomy (plan §2). Keep this list closed; the UI switches on it. ---

RUN_CREATED = "run.created"
RUN_STATE = "run.state"
RUN_DONE = "run.done"
RUN_ERROR = "run.error"

PHASE_START = "phase.start"
PHASE_END = "phase.end"

AGENT_TEXT = "agent.text"
AGENT_THINKING = "agent.thinking"
AGENT_DELTA = "agent.delta"          # never persisted

TOOL_USE = "tool.use"
TOOL_RESULT = "tool.result"
TOOL_DENIED = "tool.denied"

PROC_LINE = "proc.line"
FINGERPRINT = "fingerprint"
DIVERGENCE = "divergence"            # emitted one per finding -- it is the money shot
VERDICT = "verdict"
ARTIFACT = "artifact"
COST = "cost"

KEEPALIVE = "keepalive"


def clip(text: str, limit: int = config.EVENT_CLIP_BYTES) -> tuple[str, bool]:
    """Clip a tool result for the event stream. Full output belongs in an artifact."""
    if text is None:
        return "", False
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n… [clipped, {len(text)} bytes total]", True


async def emit(
    run_id: str,
    type_: str,
    data: dict[str, Any] | None = None,
    phase: str | None = None,
    persist: bool = True,
) -> dict:
    """Record an event and hand it to live subscribers.

    Returns the event dict (with `seq` set when persisted, `None` when not) so
    callers can log or assert on it.
    """
    data = data or {}
    if persist:
        event = await db.insert_event(run_id, type_, data, phase=phase)
    else:
        event = {
            "seq": None,
            "run_id": run_id,
            "phase": phase,
            "type": type_,
            "ts": time.time(),
            "data": data,
        }
    registry.handle(run_id).publish(event)
    return event
