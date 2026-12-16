#!/usr/bin/env python
"""M2 gate: the trace spine survives a mid-stream disconnect.

This is the automated half of the gate. The other half is manual and
non-negotiable: open /dev in a real browser, start a run, and hit reload while it
is streaming. curl will not catch Next.js/nginx buffering; a browser will.

Run (server must already be up):
    .venv/bin/python scripts/m2_gate.py [base_url]
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8848"
OK, FAIL = "  ok  ", " FAIL "
failures: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"{OK if cond else FAIL} {label}{(' — ' + detail) if detail else ''}")
    if not cond:
        failures.append(label)


def post(path: str) -> dict:
    req = urllib.request.Request(BASE + path, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def read_stream(run_id: str, seconds: float, last_event_id: int | None = None) -> list[dict]:
    """Consume the SSE endpoint for `seconds`, then hang up like a closed tab."""
    req = urllib.request.Request(f"{BASE}/api/runs/{run_id}/events")
    if last_event_id is not None:
        req.add_header("Last-Event-ID", str(last_event_id))

    got: list[dict] = []
    deadline = time.time() + seconds
    resp = urllib.request.urlopen(req, timeout=seconds + 5)
    try:
        check_headers(resp)
        buf = ""
        while time.time() < deadline:
            chunk = resp.fp.read1(4096)
            if not chunk:
                break
            buf += chunk.decode(errors="replace")
            while "\n\n" in buf:
                frame, buf = buf.split("\n\n", 1)
                for line in frame.splitlines():
                    if line.startswith("data: "):
                        got.append(json.loads(line[6:]))
    finally:
        resp.close()
    return got


_headers_checked = False


def check_headers(resp) -> None:
    global _headers_checked
    if _headers_checked:
        return
    _headers_checked = True
    ct = resp.headers.get("Content-Type", "")
    check("headers: text/event-stream", ct.startswith("text/event-stream"), ct)
    check("headers: X-Accel-Buffering: no", resp.headers.get("X-Accel-Buffering") == "no")
    check("headers: no-cache", "no-cache" in (resp.headers.get("Cache-Control") or ""))


def main() -> int:
    run_id = post("/api/dev/fake-run")["run_id"]
    print(f"       run {run_id}\n")

    # --- first connection: watch a while, then hang up mid-stream ------------
    first = read_stream(run_id, seconds=3.0)
    check("stream: events arrive live", len(first) >= 4, f"{len(first)} events")
    check("stream: not yet finished", not any(e["type"] == "run.done" for e in first))
    last_seq = max(e["seq"] for e in first if e.get("seq") is not None)
    print(f"       disconnected after seq {last_seq}\n")

    # --- reconnect with Last-Event-ID: resume, no gap, no duplicate ----------
    resumed = read_stream(run_id, seconds=12.0, last_event_id=last_seq)
    rseqs = [e["seq"] for e in resumed if e.get("seq") is not None]
    check("resume: got events", bool(rseqs), f"{len(rseqs)} events")
    check("resume: no duplicates of what we saw", all(s > last_seq for s in rseqs),
          f"min={min(rseqs) if rseqs else '-'} > {last_seq}")
    check("resume: contiguous with the first leg", rseqs and rseqs[0] == last_seq + 1)
    check("resume: strictly increasing", rseqs == sorted(set(rseqs)))
    check("resume: reached run.done", any(e["type"] == "run.done" for e in resumed))

    # --- the union is exactly the DB ----------------------------------------
    seen = {e["seq"] for e in first if e.get("seq") is not None} | set(rseqs)
    stored = {e["seq"] for e in db.events_since(run_id, 0)}
    check("no gap: union of both legs == DB", seen == stored,
          f"seen {len(seen)}, db {len(stored)}")
    check("event count is the scripted 20 (+state/created/done)", len(stored) >= 20,
          f"{len(stored)} persisted")

    # --- full replay: what a browser refresh does (no Last-Event-ID) ---------
    replay = read_stream(run_id, seconds=8.0)
    rep_seqs = [e["seq"] for e in replay if e.get("seq") is not None]
    check("refresh: replays full history from SQLite", set(rep_seqs) == stored,
          f"{len(rep_seqs)} replayed")
    check("refresh: closes on terminal event", any(e["type"] == "run.done" for e in replay))

    # --- deltas are never persisted -----------------------------------------
    check("deltas: none persisted",
          not any(e["type"] == "agent.delta" for e in db.events_since(run_id, 0)))

    print()
    if failures:
        print(f"FAIL  {len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("OK   M2 gate passed (automated half)")
    print("     Now do the manual half: open /dev, start a run, hit reload mid-stream.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
