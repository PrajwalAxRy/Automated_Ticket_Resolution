#!/usr/bin/env python
"""M1 gate: four tables exist, illegal transitions raise, a worktree round-trips.

Run:  .venv/bin/python scripts/m1_gate.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config, db, state, worktree  # noqa: E402

OK, FAIL = "  ok  ", " FAIL "
failures: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"{OK if cond else FAIL} {label}{(' — ' + detail) if detail else ''}")
    if not cond:
        failures.append(label)


async def main() -> int:
    config.ensure_dirs()
    conn = db.connect()

    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}
    check("schema: four tables", {"runs", "phases", "events", "artifacts"} <= tables,
          ", ".join(sorted(tables)))
    check("pragma: WAL", conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal")
    check("pragma: foreign_keys on", conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1)

    # --- state machine -------------------------------------------------------
    check("transition QUEUED->RUNNING", state.transition("QUEUED", "RUNNING") == "RUNNING")
    check("transition ANALYZED->RUNNING (fix upgrade)",
          state.transition("ANALYZED", "RUNNING") == "RUNNING")
    try:
        state.transition("DONE", "RUNNING")
        check("illegal DONE->RUNNING raises", False)
    except state.IllegalTransition:
        check("illegal DONE->RUNNING raises", True)
    try:
        state.transition("QUEUED", "DONE")
        check("illegal QUEUED->DONE raises", False)
    except state.IllegalTransition:
        check("illegal QUEUED->DONE raises", True)

    # --- run row + global event seq ------------------------------------------
    run_id = await db.create_run(intake_kind="text", ticket_text="m1 gate probe")
    e1 = await db.insert_event(run_id, "run.created", {"n": 1})
    e2 = await db.insert_event(run_id, "phase.start", {"n": 2}, phase="intake")
    check("events: global monotonic seq", e2["seq"] == e1["seq"] + 1, f"{e1['seq']} -> {e2['seq']}")
    check("events_since replay", len(db.events_since(run_id, e1["seq"])) == 1)

    pid = await db.start_phase(run_id, "intake", model=config.MODEL_HAIKU)
    await db.end_phase(pid, "ok", cost_usd=0.01, num_turns=3)
    check("phases: row closes", db.list_phases(run_id)[0]["status"] == "ok")

    await db.update_run(run_id, state="RUNNING", verdict="FIXABLE", sev_total=7)
    check("runs: denormalised verdict", db.get_run(run_id)["verdict"] == "FIXABLE")

    # --- preflight + worktree round trip -------------------------------------
    pf = await worktree.preflight()
    check("preflight: disk", pf["disk_ok"], f"{pf['free_gib']} GiB free")
    check("preflight: audit oracle present", pf["audit_script"])
    check("preflight: repo clean", pf["repo_clean"])
    print(f"       publish branch: {pf['publish_branch']} · upstream write access: "
          f"{pf['can_push']}  (remotes: {pf['remotes']})")

    wt = await worktree.create(run_id)
    try:
        check("worktree: created", wt.path.is_dir(), str(wt.path))
        check("worktree: no venv (honest repro)", not list(wt.path.glob("venv_*")))
        check("worktree: oracle present in worktree", (wt.path / config.AUDIT_SCRIPT).exists())
        check("worktree: listed by git", str(wt.path) in await worktree.list_worktrees())
    finally:
        await worktree.remove(run_id)
    check("worktree: removed", not wt.path.exists())
    check("worktree: unlisted by git", str(wt.path) not in await worktree.list_worktrees())
    check("worktree: source repo still clean", await worktree.repo_is_clean())

    # tidy the probe row; ON DELETE CASCADE should take events/phases with it
    async with db.write_lock():
        conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
        conn.commit()
    check("cascade: events deleted with run", not db.events_since(run_id))

    print()
    if failures:
        print(f"FAIL  {len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("OK   M1 gate passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
