"""FastAPI surface.

    uvicorn app.main:app --workers 1        # --workers 1 is not optional

More than one worker gives each its own copy of the in-memory registry, so half
the SSE subscribers would attach to a process that is not running the run and
would see only DB replay, never live events. `--reload` is likewise off during a
demo: saving a file kills in-flight runs.

The browser talks to *this* app directly over CORS. Do not proxy SSE through
Next.js -- it buffers, and you will not notice until the stream looks frozen on
stage.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, events, fakepipeline, pipeline, registry, sse, state, worktree

app = FastAPI(title="Autonomous Digital Development Engineer", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # one box, no auth, no cookies -- see plan §5 cut list
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def _startup() -> None:
    config.ensure_dirs()
    db.connect()
    # A restart loses every in-memory task handle. Reconcile before anything can
    # subscribe, so the UI never shows a run spinning against a task that died.
    orphans = await db.reconcile_orphans()
    if orphans:
        print(f"[startup] failed {len(orphans)} interrupted run(s): {', '.join(orphans)}")


# --- Readiness ---------------------------------------------------------------


@app.get("/api/preflight")
async def api_preflight() -> dict:
    """Feeds the readiness panel: venvs/disk/gh/fork/repo-clean as green-red dots.
    Catches a missing fork remote before you are on stage, not during."""
    try:
        return {"ok": True, **await worktree.preflight()}
    except worktree.PreflightError as exc:
        return {"ok": False, "error": str(exc)}


# --- Runs --------------------------------------------------------------------


@app.get("/api/runs")
async def api_list_runs(limit: int = 50) -> list[dict]:
    return [dict(r) for r in db.list_runs(limit)]


@app.get("/api/runs/{run_id}")
async def api_get_run(run_id: str) -> dict:
    row = db.get_run(run_id)
    if row is None:
        raise HTTPException(404, "no such run")
    phase_rows = [dict(p) for p in db.list_phases(run_id)]
    started = min((p["started_at"] for p in phase_rows), default=row["created_at"])
    ended = max((p["ended_at"] or 0 for p in phase_rows), default=0) or None
    return {
        "run": dict(row),
        "phases": phase_rows,
        "artifacts": [dict(a) for a in db.list_artifacts(run_id)],
        # The token/time/cost readout. Derived, never stored twice.
        "totals": {
            "cost_usd": round(sum(p["cost_usd"] or 0 for p in phase_rows), 4),
            "turns": sum(p["num_turns"] or 0 for p in phase_rows),
            "agent_phases": sum(1 for p in phase_rows if p["model"]),
            "elapsed_s": round((ended - started), 1) if ended else None,
            "events": len(db.events_since(run_id, 0)),
        },
    }


@app.post("/api/runs/{run_id}/cancel")
async def api_cancel(run_id: str) -> dict:
    handle = registry.RUNS.get(run_id)
    if handle is None or handle.task is None or handle.task.done():
        raise HTTPException(409, "run is not in flight")
    handle.cancelled.set()
    handle.task.cancel()
    return {"cancelled": run_id}


@app.post("/api/runs")
async def api_create_run(payload: dict = Body(...)) -> dict:
    """Three intake paths: a JIRA issue URL, a JQL/board URL, or freeform text."""
    text = (payload.get("text") or "").strip()
    url = (payload.get("url") or "").strip()
    if not text and not url:
        raise HTTPException(400, "provide `text` or `url`")

    kind = payload.get("kind") or ("jira" if url else "text")
    run_id = await db.create_run(
        intake_kind=kind,
        ticket_url=url or None,
        ticket_key=(payload.get("ticket_key") or _key_from_url(url)) or None,
        ticket_text=text or None,
        model_dir=(payload.get("model_dir") or "").strip() or None,
        make_target=(payload.get("make_target") or "").strip() or None,
    )
    await events.emit(run_id, events.RUN_CREATED, {"run_id": run_id, "state": state.QUEUED,
                                                   "kind": kind})
    handle = registry.handle(run_id)
    handle.task = asyncio.create_task(pipeline.start_analyze(run_id))
    return {"run_id": run_id}


@app.post("/api/runs/{run_id}/fix")
async def api_fix(run_id: str) -> dict:
    """Upgrade an ANALYZED run in place -- same row, same run_id, same SSE stream."""
    row = db.get_run(run_id)
    if row is None:
        raise HTTPException(404, "no such run")

    ok, why = pipeline.can_upgrade_to_fix(row)
    if not ok:
        raise HTTPException(409, f"cannot upgrade to fix: {why}")
    if not await pipeline.repo_head_unchanged(row):
        raise HTTPException(409, "the repository HEAD moved since this run was analysed; "
                                 "start a fresh run")

    handle = registry.handle(run_id)
    handle.task = asyncio.create_task(pipeline.start_fix(run_id))
    return {"run_id": run_id, "mode": "fix"}


@app.get("/api/runs/{run_id}/report")
async def api_report(run_id: str) -> dict:
    if db.get_run(run_id) is None:
        raise HTTPException(404, "no such run")
    return {"markdown": pipeline.build_report(run_id),
            "jira_comment": pipeline.build_jira_comment(run_id)}


@app.post("/api/reset-repo")
async def api_reset_repo() -> dict:
    """Insurance: drop stray worktrees so three back-to-back runs leave a clean tree."""
    if registry.REPO_LOCK.locked():
        raise HTTPException(409, "a run is in flight")
    return await pipeline.reset_repo()


def _key_from_url(url: str) -> str | None:
    import re
    match = re.search(r"([A-Z][A-Z0-9]+-\d+)", url or "")
    return match.group(1) if match else None


@app.post("/api/runs/{run_id}/approve")
async def api_approve(run_id: str) -> dict:
    """Releases AWAITING_APPROVAL. One button, two publish actions (PR + JIRA)."""
    handle = registry.RUNS.get(run_id)
    if handle is None:
        raise HTTPException(404, "no such in-flight run")
    handle.approval.set()
    return {"approved": run_id}


# --- Trace -------------------------------------------------------------------


@app.get("/api/runs/{run_id}/events")
async def api_events(
    run_id: str,
    request: Request,
    last_event_id: str | None = Query(None),
    last_event_id_header: str | None = Header(None, alias="Last-Event-ID"),
) -> StreamingResponse:
    if db.get_run(run_id) is None:
        raise HTTPException(404, "no such run")
    after = sse.parse_last_event_id(last_event_id_header, last_event_id)
    return StreamingResponse(
        sse.stream(run_id, after),
        media_type="text/event-stream",
        headers=sse.SSE_HEADERS,
    )


# --- Dev harness (M2): a pipeline that only sleeps ---------------------------


@app.post("/api/dev/fake-run")
async def api_fake_run() -> dict:
    """Start a scripted 20-event run. Exercises SSE, the state machine and cancel
    without spending a cent."""
    run_id = await db.create_run(
        intake_kind="text",
        ticket_text="benchmark-cpu-fp32 dies immediately on example-model; should produce a benchmark.",
        model_dir="models/example-model",
        make_target="benchmark-cpu-fp32",
    )
    await events.emit(run_id, events.RUN_CREATED, {"run_id": run_id, "state": state.QUEUED})

    handle = registry.handle(run_id)
    handle.task = asyncio.create_task(fakepipeline.run_fake(run_id))
    return {"run_id": run_id}


@app.post("/api/runs/{run_id}/replay")
async def api_replay(run_id: str, speed: float = 3.0) -> dict:
    """Replay a stored run at up to 3x with the original inter-event deltas.

    The safety net is *the same code path as the live product*: `events` is a
    complete ordered log, so a replayed run is visually indistinguishable from a
    live one. It is labelled REPLAY in the UI, and honestly so -- if the box is
    wedged at showtime, last night's real run still demos.
    """
    stored = db.events_since(run_id, 0)
    if not stored:
        raise HTTPException(404, "no stored events for that run")

    new_id = await db.create_run(intake_kind="text",
                                 ticket_text=f"REPLAY of {run_id}",
                                 mode="replay")

    async def play() -> None:
        handle = registry.handle(new_id)
        previous = stored[0]["ts"]
        for event in stored:
            gap = min(max(event["ts"] - previous, 0.0) / max(speed, 0.1), 3.0)
            previous = event["ts"]
            await asyncio.sleep(gap)
            if handle.cancelled.is_set():
                return
            await events.emit(new_id, event["type"], {**event["data"], "_replay": True},
                              phase=event["phase"])

    registry.handle(new_id).task = asyncio.create_task(play())
    return {"run_id": new_id, "replay_of": run_id, "events": len(stored), "speed": speed}


_STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return (_STATIC / "index.html").read_text()


@app.get("/dev", response_class=HTMLResponse)
async def dev_page() -> str:
    """Bare-bones trace viewer used for the M2 gate.

    Its only job is the refresh test: it stores the last event id, so reloading
    mid-stream must replay the full history and then keep streaming.
    """
    return (_STATIC / "dev.html").read_text()
