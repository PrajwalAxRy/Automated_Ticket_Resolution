#!/usr/bin/env python
"""End-to-end: a real Analyze run, and optionally the Fix upgrade on top of it.

    .venv/bin/python scripts/e2e.py            # analyze only
    .venv/bin/python scripts/e2e.py --fix      # analyze, then upgrade to fix

Deliberately drives the HTTP API rather than calling the pipeline directly, so
this exercises the same path the browser does.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db  # noqa: E402

BASE = "http://127.0.0.1:8848"

# A Tier A defect, described the way a person would: symptom and expectation
# only. The environment claims (gfx1151 / GPK) are what the divergence join
# fires on -- this box is gfx1150 / PNR.
TICKET = (
    "make benchmark-cpu-fp32 in models/example-model dies immediately after checkout on our "
    "gfx1151 (GPK) machine running ROCm 7.2. Expected: it runs the benchmark and writes "
    "results under runs/. The gpu equivalent target works fine on the same checkout."
)


def post(path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def get(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return json.loads(r.read())


def wait_for(run_id: str, states: set[str], timeout: float) -> str:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        row = get(f"/api/runs/{run_id}")["run"]
        if row["state"] != last:
            last = row["state"]
            print(f"       state: {last}")
        if row["state"] in states:
            return row["state"]
        time.sleep(3)
    return last or "TIMEOUT"


def main() -> int:
    want_fix = "--fix" in sys.argv

    print("Starting Analyze…")
    run_id = post("/api/runs", {"kind": "text", "text": TICKET,
                                "model_dir": "models/example-model",
                                "make_target": "benchmark-cpu-fp32"})["run_id"]
    print(f"       run {run_id}\n")

    state = wait_for(run_id, {"ANALYZED", "BLOCKED", "FAILED"}, timeout=900)
    row = get(f"/api/runs/{run_id}")["run"]
    divs = json.loads(row["divergence"] or "[]")
    claims = json.loads(row["ticket_claims"] or "[]")

    print()
    print(f"  state            {state}")
    print(f"  verdict          {row['verdict']}")
    print(f"  severity         {row['sev_total']}/10   ai_fixable={bool(row['ai_fixable'])}")
    print(f"  cost             ${row['cost_usd']:.3f}")
    print(f"  claims extracted {len(claims)}")
    print(f"  divergences      {len(divs)}")
    for d in divs:
        print(f"      {d['field']}: ticket {d['claimed']!r} vs machine {d['observed']!r}")
    if row["error"]:
        print(f"  error            {row['error']}")

    denials = [e for e in db.events_since(run_id, 0) if e["type"] == "tool.denied"]
    print(f"  blocked commands {len(denials)}")
    print(f"  events persisted {len(db.events_since(run_id, 0))}")

    ok = state == "ANALYZED" and row["verdict"] == "FIXABLE" and len(divs) >= 1
    print(f"\n  {'ok  ' if len(divs) >= 1 else 'FAIL'} divergence rendered (the money shot)")
    print(f"  {'ok  ' if state == 'ANALYZED' else 'FAIL'} reached ANALYZED")
    print(f"  {'ok  ' if row['sev_total'] is not None else 'FAIL'} severity scored")

    if want_fix and state == "ANALYZED" and row["verdict"] == "FIXABLE":
        print("\nUpgrading to Fix…")
        post(f"/api/runs/{run_id}/fix")
        state = wait_for(run_id, {"AWAITING_APPROVAL", "BLOCKED", "FAILED", "DONE"}, timeout=1800)
        row = get(f"/api/runs/{run_id}")["run"]
        print(f"\n  state   {state}")
        print(f"  cost    ${row['cost_usd']:.3f}")
        if state == "AWAITING_APPROVAL":
            print("       approving…")
            post(f"/api/runs/{run_id}/approve")
            state = wait_for(run_id, {"DONE", "FAILED", "BLOCKED"}, timeout=300)
            row = get(f"/api/runs/{run_id}")["run"]
            print(f"  published to {row['pr_url']}")
        ok = ok and state == "DONE"
        print(f"  {'ok  ' if state == 'DONE' else 'FAIL'} fix path reached DONE")

    print(f"\n  report:\n")
    print("\n".join("    " + l for l in get(f"/api/runs/{run_id}/report")["markdown"].splitlines()[:30]))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
