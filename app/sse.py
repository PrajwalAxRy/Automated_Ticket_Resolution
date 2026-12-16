"""Server-sent events: the load-bearing hour.

The ordering below is the entire trick, and it has no race:

    1. subscribe to the live queue
    2. *then* replay from SQLite
    3. drop anything from the live queue we already replayed (by `seq`)
    4. stream

Subscribing first means an event produced during the replay read is buffered
rather than lost; deduping by the global `seq` means the client never sees it
twice. Do it in the other order and there is a window that drops events -- a bug
that only shows up under load, i.e. on stage.

Deltas arrive with `seq is None` (never persisted). They are always forwarded and
never deduped: live viewers see typing, refreshers see finished blocks.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from . import db, events, registry

KEEPALIVE_SECONDS = 15

#: Headers that stop every buffering layer between here and the browser.
#: `X-Accel-Buffering: no` is for nginx; `no-transform` stops proxies rewriting.
SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def format_event(event: dict) -> str:
    """One event dict -> one SSE frame.

    Persisted events carry an `id:` so the browser sends `Last-Event-ID` on
    reconnect. Deltas deliberately do not -- resuming from a delta id would be
    meaningless, since deltas are not in the DB.
    """
    lines = []
    if event.get("seq") is not None:
        lines.append(f"id: {event['seq']}")
    lines.append(f"event: {event['type']}")
    lines.append(f"data: {json.dumps(event, default=str)}")
    return "\n".join(lines) + "\n\n"


def _terminal_event(event: dict) -> bool:
    return event["type"] in (events.RUN_DONE, events.RUN_ERROR)


async def stream(run_id: str, last_event_id: int = 0) -> AsyncIterator[str]:
    handle = registry.handle(run_id)
    queue: asyncio.Queue = asyncio.Queue()
    handle.subscribers.add(queue)          # (1) subscribe first

    try:
        # (2) replay everything the client has not seen.
        backlog = db.events_since(run_id, last_event_id)
        highest = last_event_id
        for event in backlog:
            highest = event["seq"]
            yield format_event(event)
            if _terminal_event(event):
                return                      # run already finished; nothing to stream

        # A client can connect before the run row has produced anything.
        yield ": subscribed\n\n"

        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"     # comment frame: costs nothing, keeps NAT open
                continue

            seq = event.get("seq")
            if seq is not None:
                if seq <= highest:          # (3) already replayed -- drop the overlap
                    continue
                highest = seq

            yield format_event(event)       # (4)
            if _terminal_event(event):
                return
    finally:
        handle.subscribers.discard(queue)


def parse_last_event_id(header: str | None, query: str | None) -> int:
    """`Last-Event-ID` header wins; `?last_event_id=` is the manual-testing escape
    hatch. Anything unparseable means "start from the beginning", which is always
    safe -- replay is idempotent."""
    for candidate in (header, query):
        if candidate:
            try:
                return max(0, int(candidate))
            except (TypeError, ValueError):
                continue
    return 0
