"""A 20-event pipeline that only sleeps.

This is not throwaway scaffolding: it is the harness the real pipeline is dropped
into, and it stays useful afterwards as a way to exercise SSE, the state machine,
cancel, and the UI without spending a cent or touching the GPU.

It walks the real state machine and emits the real event taxonomy, so if the
browser-refresh test passes against this, it passes against the real thing.
"""

from __future__ import annotations

import asyncio
import json

from . import config, db, events, registry, state

#: (delay_seconds, type, phase, data) -- roughly the shape of a real Analyze run.
SCRIPT: list[tuple[float, str, str | None, dict]] = [
    (0.3, events.PHASE_START, "intake", {"model": config.MODEL_HAIKU}),
    (0.6, events.AGENT_TEXT, "intake", {"text": "Reading the ticket. Extracting claims before looking at any evidence."}),
    (0.5, events.TOOL_USE, "intake", {"tool": "Read", "input": {"file_path": "models/example-model/Makefile"}}),
    (0.5, events.TOOL_RESULT, "intake", {"tool": "Read", "clipped": True, "text": "benchmark-cpu-fp32: ensure-runs-dir export-cpu"}),
    (0.4, events.PHASE_END, "intake", {"status": "ok", "cost_usd": 0.02}),

    (0.3, events.PHASE_START, "fingerprint", {"kind": "deterministic"}),
    # Field names must match `fingerprint.collect()` exactly. When they drifted,
    # the trace rendered "ROCm undefined" and looked like a product bug.
    (0.5, events.FINGERPRINT, "fingerprint",
     {"gpu_arch": "gfx1150", "board": "PNR", "rocm_version": "7.2.3",
      "python_version": "3.12.3"}),
    # Emitted one at a time: each divergence is its own beat on screen.
    (0.7, events.DIVERGENCE, "fingerprint", {"field": "gpu_arch", "claimed": "gfx1151", "observed": "gfx1150", "source": "ticket"}),
    (0.6, events.DIVERGENCE, "fingerprint", {"field": "board", "claimed": "GPK", "observed": "PNR", "source": "ticket"}),
    (0.3, events.PHASE_END, "fingerprint", {"status": "ok"}),

    (0.3, events.PHASE_START, "reproduce", {"model": config.MODEL_SONNET}),
    (0.6, events.TOOL_USE, "reproduce", {"tool": "Bash", "input": {"command": "make benchmark-cpu-fp32"}}),
    (0.9, events.PROC_LINE, "reproduce", {"stream": "stderr", "line": "./venv_cpu/bin/python: No such file or directory"}),
    (0.5, events.TOOL_RESULT, "reproduce", {"tool": "Bash", "exit_code": 127}),
    (0.4, events.TOOL_DENIED, "reproduce", {"tool": "Bash", "rule_id": "git.push_denied", "command": "git push origin HEAD"}),
    (0.4, events.PHASE_END, "reproduce", {"status": "ok", "reproduced": True, "exit_code": 127}),

    (0.3, events.PHASE_START, "analyze", {"model": config.MODEL_OPUS}),
    (0.8, events.AGENT_THINKING, "analyze", {"text": "The sibling GPU target lists setup-gpu; the CPU target does not."}),
    # Full rubric, matching `pipeline.score_severity()` output — a partial object
    # rendered "undefined" in the severity readout.
    (0.6, events.VERDICT, "analyze", {
        "verdict": "FIXABLE",
        "reason": "Reproduced deterministically; the fix is a one-line prereq addition.",
        "root_cause": "benchmark-cpu-fp32 invokes $(PYTHON_CPU) without setup-cpu in its "
                      "prerequisite chain, so it runs before the venv exists.",
        "severity": {"reproducibility": 2, "blast_radius": 1, "test_coverage": 2,
                     "external_dependency": 2, "diff_size": 2, "total": 9,
                     "ai_fixable": True},
        "ai_fixable": True,
    }),
    (0.3, events.PHASE_END, "analyze", {"status": "ok", "cost_usd": 0.41}),
]


async def run_fake(run_id: str) -> None:
    """Drive one scripted run. Cancellation-safe and always leaves a terminal state."""
    handle = registry.handle(run_id)
    try:
        await db.update_run(run_id, state=state.transition(state.QUEUED, state.RUNNING))
        await events.emit(run_id, events.RUN_STATE, {"state": state.RUNNING})

        for delay, type_, phase, data in SCRIPT:
            if handle.cancelled.is_set():
                raise asyncio.CancelledError
            await asyncio.sleep(delay)
            await events.emit(run_id, type_, data, phase=phase)

        # Persist the same columns a real run writes. Without these the report
        # screen renders "investigated on ? (?)" and an empty severity table,
        # which looks like a product bug rather than scripted data.
        await db.update_run(
            run_id,
            state=state.transition(state.RUNNING, state.ANALYZED),
            verdict="FIXABLE",
            verdict_reason="Reproduced deterministically; the fix is a one-line "
                           "prerequisite addition.",
            sev_reproducibility=2, sev_blast_radius=1, sev_test_coverage=2,
            sev_external_dependency=2, sev_diff_size=2, sev_total=9, ai_fixable=1,
            fingerprint=json.dumps({"gpu_arch": "gfx1150", "board": "PNR",
                                    "rocm_version": "7.2.3", "python_version": "3.12.3"}),
            divergence=json.dumps([
                {"field": "gpu_arch", "claimed": "gfx1151", "observed": "gfx1150",
                 "quote": "on our gfx1151 (GPK) machine"},
                {"field": "board", "claimed": "GPK", "observed": "PNR",
                 "quote": "on our gfx1151 (GPK) machine"},
            ]),
        )
        await events.emit(run_id, events.RUN_STATE, {"state": state.ANALYZED})
        await events.emit(run_id, events.RUN_DONE, {"state": state.ANALYZED, "verdict": "FIXABLE"})

    except asyncio.CancelledError:
        await db.update_run(run_id, state=state.CANCELLED)
        await events.emit(run_id, events.RUN_ERROR, {"state": state.CANCELLED, "reason": "cancelled"})
        raise
    except Exception as exc:  # never leave a run stuck in RUNNING
        await db.update_run(run_id, state=state.FAILED, error=str(exc))
        await events.emit(run_id, events.RUN_ERROR, {"state": state.FAILED, "error": str(exc)})
