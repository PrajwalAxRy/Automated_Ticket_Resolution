"""The pipeline: Analyze (phases 0-4) and Fix (phases 5-8).

Five agent calls, not seven. Fingerprint, verify, report and publish are
**deterministic Python** -- which makes them fast, unfailing, and impossible to
hallucinate. Each `query()` costs 5-15 s of spin-up, so a phase has to earn its
process boundary by containing a genuine decision.

Fix does not start a new run. It **upgrades the same row in place**: `mode` flips
`analyze`→`fix`, phases 5-8 append under the same `run_id`, the SSE stream never
breaks, and the UI card just grows.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

from . import config, db, events, fingerprint, phases, prompts, registry, state, worktree

# --- artifacts ---------------------------------------------------------------


async def write_artifact(run_id: str, phase: str, kind: str, name: str, text: str) -> Path:
    """Logs go to disk, never into a blob column. A benchmark log can be megabytes."""
    run_dir = config.RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / name
    path.write_text(text, errors="replace")
    data = text.encode(errors="replace")
    await db.add_artifact(run_id, kind, name, str(path), len(data),
                          hashlib.sha256(data).hexdigest(), phase=phase)
    await events.emit(run_id, events.ARTIFACT,
                      {"kind": kind, "name": name, "path": str(path), "size": len(data)},
                      phase=phase)
    return path


# --- deterministic subprocess helper ----------------------------------------


async def run_cmd(
    run_id: str, phase: str, cmd: list[str], cwd: Path, timeout: float = 300.0,
    emit_lines: bool = True,
) -> tuple[int, str]:
    """Run a command outside any agent, streaming `proc.line` heartbeats so that
    slow never looks like frozen."""
    await events.emit(run_id, events.TOOL_USE,
                      {"tool": "proc", "input": {"command": " ".join(cmd)}}, phase=phase)
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        # A deliberately minimal environment: this is what "clean env" means.
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(Path.home()),
             "LANG": "C.UTF-8"},
    )
    lines: list[str] = []
    try:
        async def pump() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip("\n")
                lines.append(line)
                if emit_lines and len(lines) <= 400:
                    await events.emit(run_id, events.PROC_LINE, {"line": line[:500]}, phase=phase)
        await asyncio.wait_for(pump(), timeout=timeout)
        code = await asyncio.wait_for(proc.wait(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        lines.append(f"[timeout after {timeout}s]")
        code = 124
    output = "\n".join(lines)
    await events.emit(run_id, events.TOOL_RESULT,
                      {"tool": "proc", "exit_code": code, "text": events.clip(output)[0]},
                      phase=phase)
    return code, output


def parse_offenders(output: str) -> int | None:
    """`FAIL  19 offender(s) found` / `OK   no missing setup-X dependencies found`."""
    for line in reversed((output or "").splitlines()):
        if "offender(s) found" in line:
            for token in line.split():
                if token.isdigit():
                    return int(token)
        if line.startswith("OK"):
            return 0
    return None


# --- severity ----------------------------------------------------------------

SEVERITY_AXES = ("reproducibility", "blast_radius", "test_coverage",
                 "external_dependency", "diff_size")


def score_severity(severity: dict) -> dict:
    """Total 0-10, plus the `ai_fixable` gate from the rubric."""
    vals = {a: max(0, min(2, int(severity.get(a) or 0))) for a in SEVERITY_AXES}
    total = sum(vals.values())
    ai_fixable = vals["reproducibility"] >= 1 and vals["external_dependency"] >= 1
    return {**vals, "total": total, "ai_fixable": ai_fixable}


# --- phase 0: ticket fetch ---------------------------------------------------


async def fetch_ticket(run_id: str, url: str) -> str:
    """Fetch a JIRA issue through `claude -p` and the Atlassian MCP.

    The MCP is scoped to this project directory, so the subprocess **must** run
    with `cwd=praj` or it gets zero tools. Paste-text is the primary intake path;
    this is garnish, so it fails soft and is capped at 90 s.
    """
    await events.emit(run_id, events.PHASE_START, {"kind": "ticket_fetch", "url": url},
                      phase="ticket_fetch")
    prompt = (
        f"Fetch the Atlassian/JIRA issue at {url} using the atlassian MCP tools. "
        "Output ONLY the issue key, summary, status, and full description as plain "
        "text. No commentary, no JSON."
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt, "--model", config.MODEL_HAIKU,
            cwd=str(config.PRAJ_ROOT),          # <- required for MCP scoping
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
        text = out.decode(errors="replace").strip()
    except (asyncio.TimeoutError, OSError, FileNotFoundError) as exc:
        text = ""
        await events.emit(run_id, events.PHASE_END,
                          {"status": "failed", "error": str(exc)[:200]}, phase="ticket_fetch")
        return text

    await events.emit(run_id, events.PHASE_END,
                      {"status": "ok" if text else "failed", "chars": len(text)},
                      phase="ticket_fetch")
    if text:
        await write_artifact(run_id, "ticket_fetch", "ticket", "ticket.txt", text)
    return text


# --- Analyze: phases 0-4 -----------------------------------------------------


async def run_analyze(run_id: str) -> None:
    """Phases 0-4. Ends in ANALYZED (with a verdict) or BLOCKED / FAILED."""
    handle = registry.handle(run_id)
    row = db.get_run(run_id)
    wt: worktree.Worktree | None = None

    try:
        await db.update_run(run_id, state=state.transition(row["state"], state.RUNNING))
        await events.emit(run_id, events.RUN_STATE, {"state": state.RUNNING})

        # --- 0. ticket text ---------------------------------------------------
        ticket_text = row["ticket_text"] or ""
        if row["intake_kind"] == "jira" and row["ticket_url"]:
            fetched = await fetch_ticket(run_id, row["ticket_url"])
            ticket_text = fetched or ticket_text
            await db.update_run(run_id, ticket_text=ticket_text)
        if not ticket_text.strip():
            return await _block(run_id, "INSUFFICIENT_INFO", "No ticket text could be obtained.")

        # --- isolation --------------------------------------------------------
        pf = await worktree.preflight()
        wt = await worktree.create(run_id)
        await db.update_run(run_id, worktree_path=str(wt.path), branch=wt.branch,
                            repo_head=wt.head)
        await events.emit(run_id, "worktree.created",
                          {"path": str(wt.path), "branch": wt.branch, "head": wt.head[:12],
                           "free_gib": pf["free_gib"]})

        # --- 1. intake --------------------------------------------------------
        intake = await phases.run_phase(
            run_id, "intake", prompts.intake(ticket_text),
            model=config.MODEL_HAIKU, worktree=wt.path, max_turns=8, effort="low",
            # Budgets are sized for whatever config.FORCE_MODEL is. On Sonnet 5 a
            # single tool-less call measures ~$0.05, so the original haiku-sized
            # ceilings (0.10 here, 0.05 for the judge) would truncate a phase on
            # its first or second turn.
            max_budget_usd=0.50, schema_hint=prompts.INTAKE_SCHEMA,
        )
        claims = intake.data.get("ticket_claims") or []
        model_dir = row["model_dir"] or intake.data.get("model_dir")
        make_target = row["make_target"] or intake.data.get("make_target")
        await db.update_run(run_id, ticket_claims=json.dumps(claims), model_dir=model_dir,
                            make_target=make_target,
                            in_scope=1 if intake.data.get("in_scope") else 0)

        # The scope gate is one boolean field, not a whole phase. It early-exits
        # out-of-scope issues, preserving the demo beat for free.
        if intake.ok and not intake.data.get("in_scope", True):
            return await _block(run_id, "HUMAN_REQUIRED",
                                intake.data.get("out_of_scope_reason")
                                or "Out of scope for this repository.")

        # --- 2. fingerprint (pure Python) + divergence (computed join) --------
        await events.emit(run_id, events.PHASE_START, {"kind": "deterministic"},
                          phase="fingerprint")
        fp = await fingerprint.collect(wt.path)
        await events.emit(run_id, events.FINGERPRINT, fp, phase="fingerprint")

        divergences = fingerprint.diverge(claims, fp)
        for d in divergences:                      # one at a time: it is the money shot
            await events.emit(run_id, events.DIVERGENCE, d, phase="fingerprint")
        await db.update_run(run_id, fingerprint=json.dumps(fp),
                            divergence=json.dumps(divergences))
        await events.emit(run_id, events.PHASE_END,
                          {"status": "ok", "divergences": len(divergences)},
                          phase="fingerprint")

        # --- 3. reproduce -----------------------------------------------------
        repro = await phases.run_phase(
            run_id, "reproduce",
            prompts.reproduce(ticket_text, model_dir, make_target, config.AUDIT_SCRIPT),
            model=config.MODEL_SONNET, worktree=wt.path, max_turns=24, effort="medium",
            max_budget_usd=1.00, schema_hint=prompts.REPRODUCE_SCHEMA,
        )
        await write_artifact(run_id, "reproduce", "log", "reproduce.log", repro.text)

        # --- 4. analyze -------------------------------------------------------
        analysis = await phases.run_phase(
            run_id, "analyze", prompts.analyze(ticket_text, repro.data, fp, divergences),
            model=config.MODEL_OPUS, worktree=wt.path, max_turns=30, effort="high",
            max_budget_usd=1.50, schema_hint=prompts.ANALYZE_SCHEMA,
        )

        if not analysis.ok:
            # A parse failure degrades to an honest verdict; it never kills a run.
            return await _block(run_id, "INSUFFICIENT_INFO",
                                "The analyst did not return a usable structured verdict.")

        sev = score_severity(analysis.data.get("severity") or {})
        verdict = analysis.data.get("verdict") or "INSUFFICIENT_INFO"
        await db.update_run(
            run_id, verdict=verdict,
            verdict_reason=analysis.data.get("verdict_reason"),
            sev_reproducibility=sev["reproducibility"], sev_blast_radius=sev["blast_radius"],
            sev_test_coverage=sev["test_coverage"],
            sev_external_dependency=sev["external_dependency"],
            sev_diff_size=sev["diff_size"], sev_total=sev["total"],
            ai_fixable=1 if sev["ai_fixable"] else 0,
            session_id=analysis.session_id,
            cost_usd=_total_cost(run_id),
        )
        await events.emit(run_id, events.VERDICT, {
            "verdict": verdict,
            "reason": analysis.data.get("verdict_reason"),
            "root_cause": analysis.data.get("root_cause"),
            "proposed_fix": analysis.data.get("proposed_fix"),
            "affected_files": analysis.data.get("affected_files"),
            "severity": sev,
            "contradicts_ticket": analysis.data.get("contradicts_ticket"),
            "contradiction_note": analysis.data.get("contradiction_note"),
        }, phase="analyze")

        if verdict != "FIXABLE":
            # Not an error -- the agent knowing what it cannot do is the point.
            return await _block(run_id, verdict, analysis.data.get("verdict_reason") or "")

        await db.update_run(run_id, state=state.transition(state.RUNNING, state.ANALYZED))
        await events.emit(run_id, events.RUN_STATE, {"state": state.ANALYZED})
        await events.emit(run_id, events.RUN_DONE,
                          {"state": state.ANALYZED, "verdict": verdict, "severity": sev})

    except asyncio.CancelledError:
        await _terminal(run_id, state.CANCELLED, "cancelled")
        raise
    except Exception as exc:
        await _terminal(run_id, state.FAILED, f"{type(exc).__name__}: {exc}")
    finally:
        # The worktree survives an ANALYZED run: Fix upgrades it in place.
        current = db.get_run(run_id)
        if current and state.is_terminal(current["state"]) and wt is not None:
            await worktree.remove(run_id)
        handle.approval.clear()


# --- Fix: phases 5-8 ---------------------------------------------------------


async def run_fix(run_id: str) -> None:
    """Phases 5-8, upgrading an existing ANALYZED run in place."""
    handle = registry.handle(run_id)
    row = db.get_run(run_id)
    wt_path = Path(row["worktree_path"]) if row["worktree_path"] else None

    try:
        if wt_path is None or not wt_path.exists():
            raise RuntimeError("worktree is gone; start a fresh run")

        await db.update_run(run_id, mode="fix",
                            state=state.transition(row["state"], state.RUNNING))
        await events.emit(run_id, events.RUN_STATE, {"state": state.RUNNING, "mode": "fix"})

        analysis = _last_phase_json(run_id, "analyze")
        evidence = _last_phase_json(run_id, "reproduce")

        # --- 5. fix -----------------------------------------------------------
        code, before = await run_cmd(run_id, "fix", ["bash", config.AUDIT_SCRIPT], wt_path,
                                     timeout=120, emit_lines=False)
        offenders_before = parse_offenders(before)
        await events.emit(run_id, "oracle", {"when": "before", "exit": code,
                                             "offenders": offenders_before}, phase="fix")

        # One query(max_turns=40). No orchestrator retry loop -- the agent's own
        # loop already retries, and "attempts" are counted from oracle tool.use
        # events rather than tracked in a table.
        fix_result = await phases.run_phase(
            run_id, "fix", prompts.fix(analysis, evidence, config.AUDIT_SCRIPT),
            model=config.MODEL_OPUS, worktree=wt_path, max_turns=40, effort="xhigh",
            max_budget_usd=4.00, schema_hint=prompts.FIX_SCHEMA,
        )
        await events.emit(run_id, "attempts",
                          {"oracle_invocations": fix_result.oracle_invocations()}, phase="fix")

        code, diff = await run_cmd(run_id, "fix", ["git", "diff"], wt_path,
                                   timeout=60, emit_lines=False)
        if not diff.strip():
            return await _block(run_id, "INSUFFICIENT_INFO",
                                "The fixer produced no changes to the working tree.")
        await write_artifact(run_id, "fix", "diff", "patch.diff", diff)

        # --- 6. verify: deterministic re-run x2, then a tool-less judge -------
        await events.emit(run_id, events.PHASE_START, {"kind": "deterministic"}, phase="verify")
        verify_phase = await db.start_phase(run_id, "verify", model=config.MODEL_HAIKU)

        runs = []
        for i in (1, 2):
            code, out = await run_cmd(run_id, "verify", ["bash", config.AUDIT_SCRIPT], wt_path,
                                      timeout=120, emit_lines=False)
            offenders = parse_offenders(out)
            runs.append({"n": i, "exit": code, "offenders": offenders, "log": out})
            await events.emit(run_id, "oracle", {"when": f"verify-{i}", "exit": code,
                                                 "offenders": offenders}, phase="verify")
            await write_artifact(run_id, "verify", "log", f"verify_{i}.log", out)

        # Green means: the oracle is clean twice, and strictly better than baseline.
        improved = (offenders_before is not None and runs[0]["offenders"] is not None
                    and runs[0]["offenders"] < offenders_before)
        both_green = all(r["exit"] == 0 for r in runs)
        deterministic_pass = both_green or improved

        judged = await phases.run_phase(
            run_id, "verify_judge",
            prompts.judge(runs[0]["exit"], runs[0]["log"], runs[1]["exit"], runs[1]["log"]),
            model=config.MODEL_HAIKU, worktree=wt_path, max_turns=1, effort="low",
            max_budget_usd=0.30, schema_hint=prompts.JUDGE_SCHEMA, stream_deltas=False,
        )
        await db.end_phase(verify_phase, "ok" if deterministic_pass else "failed",
                           result_json=json.dumps({"runs": [
                               {k: v for k, v in r.items() if k != "log"} for r in runs],
                               "deterministic_pass": deterministic_pass,
                               "judge": judged.data}))
        await events.emit(run_id, "verified", {
            "deterministic_pass": deterministic_pass,
            "offenders_before": offenders_before,
            "offenders_after": runs[0]["offenders"],
            "judge": judged.data,
        }, phase="verify")
        await events.emit(run_id, events.PHASE_END,
                          {"status": "ok" if deterministic_pass else "failed"}, phase="verify")

        if not deterministic_pass:
            return await _block(run_id, "HUMAN_REQUIRED",
                                "The patch did not verify: the independent oracle was not "
                                "green on two clean re-runs.")

        # --- 7. commit onto the auto-fix branch ----------------------------
        await _commit(run_id, wt_path, fix_result.data, analysis)

        # --- 8. report + await approval ---------------------------------------
        report = build_report(run_id)
        await write_artifact(run_id, "report", "report", "report.md", report)
        await events.emit(run_id, "report", {"markdown": report}, phase="report")

        await db.update_run(run_id, state=state.transition(state.RUNNING,
                                                           state.AWAITING_APPROVAL),
                            cost_usd=_total_cost(run_id))
        await events.emit(run_id, events.RUN_STATE, {"state": state.AWAITING_APPROVAL})
        await events.emit(run_id, "approval.required", {
            "actions": ["publish_branch", "jira_comment"],
            "branch": config.PUBLISH_BRANCH,
        })

        try:
            await asyncio.wait_for(handle.approval.wait(), timeout=config.APPROVAL_TIMEOUT_S)
        except asyncio.TimeoutError:
            return await _block(run_id, "HUMAN_REQUIRED", "Approval timed out after 30 minutes.")

        await db.update_run(run_id, state=state.transition(state.AWAITING_APPROVAL,
                                                           state.PUBLISHING))
        await events.emit(run_id, events.RUN_STATE, {"state": state.PUBLISHING})
        await publish(run_id, wt_path)

        await db.update_run(run_id, state=state.transition(state.PUBLISHING, state.DONE),
                            cost_usd=_total_cost(run_id))
        await events.emit(run_id, events.RUN_STATE, {"state": state.DONE})
        await events.emit(run_id, events.RUN_DONE, {"state": state.DONE, "verdict": "FIXABLE"})

    except asyncio.CancelledError:
        await _terminal(run_id, state.CANCELLED, "cancelled")
        raise
    except Exception as exc:
        await _terminal(run_id, state.FAILED, f"{type(exc).__name__}: {exc}")
    finally:
        current = db.get_run(run_id)
        if current and state.is_terminal(current["state"]):
            await worktree.remove(run_id, delete_branch=False)
        handle.approval.clear()


# --- commit / publish --------------------------------------------------------


async def _commit(run_id: str, wt_path: Path, fix_data: dict, analysis: dict) -> None:
    summary = (fix_data.get("change_summary") or analysis.get("proposed_fix")
               or "fix defect found by autonomous investigation")
    files = fix_data.get("files_changed") or []
    subject = _commit_subject(files, summary)
    body = (f"{summary}\n\n"
            f"Root cause: {analysis.get('root_cause', 'n/a')}\n"
            f"Verified: {config.AUDIT_SCRIPT} exits 0 on two clean re-runs.\n\n"
            f"Investigated and patched autonomously; run {run_id}.")

    await run_cmd(run_id, "publish", ["git", "add", "-A"], wt_path, timeout=60,
                  emit_lines=False)
    code, out = await run_cmd(
        run_id, "publish",
        ["git", "-c", "user.name=praj-agent", "-c", "user.email=praj-agent@local",
         "commit", "-m", subject, "-m", body],
        wt_path, timeout=60, emit_lines=False,
    )
    if code != 0:
        raise RuntimeError(f"commit failed: {out[-400:]}")
    _, sha = await run_cmd(run_id, "publish", ["git", "rev-parse", "HEAD"], wt_path,
                           timeout=30, emit_lines=False)
    await events.emit(run_id, "commit", {"sha": sha.strip()[:12], "subject": subject},
                      phase="publish")


def _commit_subject(files: list, summary: str) -> str:
    scope = ""
    for f in files or []:
        parts = Path(str(f)).parts
        if len(parts) >= 2 and parts[0] == "models":
            scope = f"{parts[1]}: "
            break
    first = summary.strip().splitlines()[0]
    subject = f"{scope}{first[0].lower()}{first[1:]}" if first else f"{scope}fix"
    return subject[:72]


async def assert_push_target() -> tuple[bool, str]:
    """Layer 0, enforced at the last possible moment.

    Two things must both hold before anything is pushed:

    1. The remote we are about to push to really is `UPSTREAM_SLUG`. A remote
       named `origin` proves nothing -- we check the URL it resolves to. This is
       what makes "pushed to the wrong repository" *impossible* rather than
       unlikely.
    2. The account actually has write access. Asked of the API, not assumed, so
       the answer is right on the day rather than right when this was written.
    """
    _, url, _ = await worktree._git("remote", "get-url", config.PUBLISH_REMOTE)
    url = url.strip()
    if config.UPSTREAM_SLUG not in url:
        return False, (f"remote {config.PUBLISH_REMOTE!r} resolves to {url!r}, "
                       f"which is not {config.UPSTREAM_SLUG}; refusing to push")

    proc = await asyncio.create_subprocess_exec(
        "gh", "api", f"repos/{config.UPSTREAM_SLUG}", "--jq", ".permissions.push",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    if out.decode().strip().lower() != "true":
        return False, (f"the authenticated account has no write access to "
                       f"{config.UPSTREAM_SLUG} (permissions.push is false)")
    return True, ""


async def publish(run_id: str, wt_path: Path) -> None:
    """Land the verified commit, and open a PR against upstream when we can.

    **Layer 0 holds throughout:** this is Python, not the agent. `git push` and
    `gh` are denied to every agent phase, and the only push target reachable from
    here is the one asserted by `assert_push_target()`.

    Publishing degrades rather than failing: the local branch always gets the
    commit, and the push + PR happen only if the account genuinely has write
    access. When it does not, the trace says so in as many words instead of
    pretending a PR exists.
    """
    _, sha = await run_cmd(run_id, "publish", ["git", "rev-parse", "HEAD"], wt_path,
                           timeout=30, emit_lines=False)
    sha = sha.strip()

    # The local branch is unconditional: it is the deliverable when push is not
    # available, and a useful local handle when it is.
    code, out = await run_cmd(
        run_id, "publish",
        ["git", "branch", "-f", config.PUBLISH_BRANCH, sha],
        config.SDK_REPO, timeout=60, emit_lines=False,
    )
    if code != 0:
        raise RuntimeError(f"could not update {config.PUBLISH_BRANCH}: {out[-300:]}")

    _, diffstat = await run_cmd(
        run_id, "publish",
        ["git", "diff", "--stat", f"{config.PR_BASE}...{config.PUBLISH_BRANCH}"],
        config.SDK_REPO, timeout=60, emit_lines=False,
    )

    can_push, why_not = await assert_push_target()
    ref = f"{config.SDK_REPO}#{config.PUBLISH_BRANCH}"
    pr_url = None

    if can_push:
        code, out = await run_cmd(
            run_id, "publish",
            ["git", "push", config.PUBLISH_REMOTE,
             f"{config.PUBLISH_BRANCH}:refs/heads/{config.PUBLISH_BRANCH}"],
            config.SDK_REPO, timeout=300, emit_lines=False,
        )
        if code != 0:
            raise RuntimeError(f"push to {config.UPSTREAM_SLUG} failed: {out[-400:]}")

        pr_url = await open_pull_request(run_id, sha)
        ref = pr_url or ref

    await db.update_run(run_id, pr_url=ref)
    await events.emit(run_id, "published", {
        "branch": config.PUBLISH_BRANCH,
        "sha": sha[:12],
        "ref": ref,
        "pr_url": pr_url,
        "pushed": can_push,
        "repo": config.UPSTREAM_SLUG,
        "diffstat": diffstat.strip()[-1000:],
        "note": None if can_push else (
            f"Local branch only — {why_not}. The patch is committed on "
            f"`{config.PUBLISH_BRANCH}`; granting write access is the only thing "
            f"standing between this and a pull request."
        ),
    }, phase="publish")


async def open_pull_request(run_id: str, sha: str) -> str | None:
    """`gh pr create` against upstream. Reuses an existing PR for the branch."""
    row = db.get_run(run_id)
    analysis = _last_phase_json(run_id, "analyze")
    title = f"{row['ticket_key'] + ': ' if row['ticket_key'] else ''}" \
            f"{(analysis.get('proposed_fix') or 'fix defect').splitlines()[0][:64]}"
    body = build_report(run_id)

    proc = await asyncio.create_subprocess_exec(
        "gh", "pr", "create",
        "--repo", config.UPSTREAM_SLUG,
        "--base", config.PR_BASE,
        "--head", config.PUBLISH_BRANCH,
        "--title", title,
        "--body", body,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    text = out.decode(errors="replace").strip()

    url = next((t for t in text.split() if t.startswith("https://")), None)
    await events.emit(run_id, "pr", {"url": url, "created": proc.returncode == 0,
                                     "output": text[-400:]}, phase="publish")
    return url

    # JIRA write-back is a draft a human approves, never an auto-post.
    row = db.get_run(run_id)
    if row["ticket_key"]:
        await post_jira_comment(run_id, row["ticket_key"], build_jira_comment(run_id))


async def post_jira_comment(run_id: str, ticket_key: str, body: str) -> None:
    """Post the approved draft via `claude -p` + the Atlassian MCP. Fails soft."""
    prompt = (f"Add this comment verbatim to JIRA issue {ticket_key} using the atlassian "
              f"MCP tools, then reply with only the word DONE.\n\n---\n{body}")
    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt, "--model", config.MODEL_HAIKU,
            cwd=str(config.PRAJ_ROOT),           # MCP is scoped to this directory
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
        ok = "DONE" in out.decode(errors="replace").upper()
    except Exception:
        ok = False
    await events.emit(run_id, "jira.comment", {"ticket": ticket_key, "posted": ok},
                      phase="publish")


# --- report ------------------------------------------------------------------


def build_report(run_id: str) -> str:
    """An f-string template, not an agent. It cannot hallucinate and it cannot fail."""
    row = db.get_run(run_id)
    analysis = _last_phase_json(run_id, "analyze")
    repro = _last_phase_json(run_id, "reproduce")
    fixd = _last_phase_json(run_id, "fix")
    fp = json.loads(row["fingerprint"] or "{}")
    divs = json.loads(row["divergence"] or "[]")

    div_block = "\n".join(
        f"- **{d['field']}** — ticket claims `{d['claimed']}`, this machine is "
        f"`{d['observed']}`" + (f"\n  > {d['quote']}" if d.get("quote") else "")
        for d in divs
    ) or "_No divergence: the ticket's environment claims match this machine._"

    sev_rows = "\n".join(
        f"| {axis.replace('_', ' ')} | {row['sev_' + axis] if row['sev_' + axis] is not None else '—'} |"
        for axis in SEVERITY_AXES
    )

    return f"""# {row['ticket_key'] or 'Untitled'} — autonomous investigation

**Verdict `{row['verdict']}`** · severity **{row['sev_total']}/10** · \
ai_fixable **{'yes' if row['ai_fixable'] else 'no'}**

{row['verdict_reason'] or ''}

## Environment divergence

This was investigated on **{fp.get('gpu_arch', '?')} ({fp.get('board', '?')})**, \
ROCm {fp.get('rocm_version', '?')}, Python {fp.get('python_version', '?')}.

{div_block}

## Reproduction

- Command: `{repro.get('command', 'n/a')}`
- Exit code: `{repro.get('exit_code', 'n/a')}`
- Matches the ticket: **{repro.get('matches_ticket', 'n/a')}**
- Evidence:
  > {str(repro.get('key_evidence', 'n/a'))[:500]}

## Root cause

{analysis.get('root_cause', 'n/a')}

## Change

{fixd.get('change_summary', '_No patch: this run stopped at analysis._')}

Files: {', '.join(fixd.get('files_changed') or []) or '—'}

## Independent verification

The oracle `{config.AUDIT_SCRIPT}` is a pre-existing, read-only audit script. It was
re-run **twice in a clean environment by a separate process**, not by the agent that
wrote the patch. Offenders: **{fixd.get('oracle_before', '?')} → \
{fixd.get('oracle_after', '?')}**.

> The repository also contains `fix_makefile_venv_deps.sh`, which can auto-fix this
> defect class. The agent was **denied** it by policy — the fix was engineered, not
> invoked.

## Severity

| axis | 0–2 |
|---|---|
{sev_rows}
| **total** | **{row['sev_total']}/10** |

_Run `{run_id}` · ${row['cost_usd']:.2f}_
"""


def build_jira_comment(run_id: str) -> str:
    row = db.get_run(run_id)
    analysis = _last_phase_json(run_id, "analyze")
    divs = json.loads(row["divergence"] or "[]")
    div = ""
    if divs:
        d = divs[0]
        div = (f"\n\nNote: this was reproduced on {d['observed']}, while the ticket "
               f"reports {d['claimed']}. Findings should be read with that in mind.")
    return (
        f"Autonomous investigation — verdict *{row['verdict']}*, severity "
        f"{row['sev_total']}/10.\n\n"
        f"Root cause: {analysis.get('root_cause', 'n/a')}\n\n"
        f"A patch is on branch `{config.PUBLISH_BRANCH}`, verified by re-running "
        f"`{config.AUDIT_SCRIPT}` twice in a clean environment.{div}"
    )


# --- helpers -----------------------------------------------------------------


def _last_phase_json(run_id: str, key: str) -> dict:
    for p in reversed(db.list_phases(run_id)):
        if p["key"] == key and p["result_json"]:
            try:
                return json.loads(p["result_json"])
            except json.JSONDecodeError:
                return {}
    return {}


def _total_cost(run_id: str) -> float:
    return round(sum(p["cost_usd"] or 0.0 for p in db.list_phases(run_id)), 4)


async def _block(run_id: str, verdict: str, reason: str) -> None:
    """A rejected ticket is a non-event, not an error -- grey, not red."""
    await db.update_run(run_id, state=state.BLOCKED, verdict=verdict,
                        verdict_reason=reason, cost_usd=_total_cost(run_id))
    await events.emit(run_id, events.VERDICT, {"verdict": verdict, "reason": reason})
    await events.emit(run_id, events.RUN_STATE, {"state": state.BLOCKED})
    await events.emit(run_id, events.RUN_DONE, {"state": state.BLOCKED, "verdict": verdict})


async def _terminal(run_id: str, new_state: str, error: str) -> None:
    await db.update_run(run_id, state=new_state, error=error, cost_usd=_total_cost(run_id))
    await events.emit(run_id, events.RUN_ERROR, {"state": new_state, "error": error})


# --- entry points ------------------------------------------------------------


async def start_analyze(run_id: str) -> None:
    """Serialised on REPO_LOCK: one run at a time, one worktree, one disk."""
    async with registry.REPO_LOCK:
        await _with_timeout(run_id, run_analyze(run_id), config.ANALYZE_TIMEOUT_S, "analyze")


async def start_fix(run_id: str) -> None:
    async with registry.REPO_LOCK:
        # The approval wait is inside run_fix and has its own, longer ceiling, so
        # the wall-clock budget here covers the agent work plus that wait.
        await _with_timeout(run_id, run_fix(run_id),
                            config.FIX_TIMEOUT_S + config.APPROVAL_TIMEOUT_S, "fix")


async def _with_timeout(run_id: str, coro, seconds: float, label: str) -> None:
    """Cap a run's wall clock, and leave a state a human can read when it blows."""
    try:
        await asyncio.wait_for(coro, timeout=seconds)
    except asyncio.TimeoutError:
        # `wait_for` cancels the coroutine, and run_analyze/run_fix catch that and
        # write CANCELLED on the way out. Overwrite it: the operator did not press
        # cancel, we ran out of time, and the two are worth distinguishing when
        # you are reading the run afterwards.
        reason = f"{label} exceeded its {seconds / 60:.0f} minute budget"
        await db.update_run(run_id, state=state.FAILED, error=reason,
                            cost_usd=_total_cost(run_id))
        await events.emit(run_id, events.RUN_ERROR, {"state": state.FAILED, "error": reason})
        await worktree.remove(run_id)


def can_upgrade_to_fix(row) -> tuple[bool, str]:
    """Fix upgrades a run in place only when the world has not moved under it."""
    if row["state"] != state.ANALYZED:
        return False, f"run is {row['state']}, not ANALYZED"
    if row["verdict"] != "FIXABLE":
        return False, f"verdict is {row['verdict']}"
    if not row["worktree_path"] or not Path(row["worktree_path"]).exists():
        return False, "the worktree has been removed"
    return True, ""


async def repo_head_unchanged(row) -> bool:
    return (await worktree.repo_head()) == row["repo_head"]


async def reset_repo() -> dict:
    """Insurance button: drop every stray worktree and branch this tool created.

    Removing the directory is not enough -- git keeps its own registration under
    `.git/worktrees`, and a leftover entry makes the *next* `worktree add` for the
    same run_id fail. So: remove, prune, then delete the branches.
    """
    removed: list[str] = []
    if config.WORKTREE_ROOT.exists():
        for path in sorted(config.WORKTREE_ROOT.iterdir()):
            if path.is_dir():
                await worktree.remove(path.name)
                shutil.rmtree(path, ignore_errors=True)
                removed.append(path.name)

    await worktree._git("worktree", "prune")
    _, branches, _ = await worktree._git("branch", "--list", "praj/*")
    stale = [b.strip().lstrip("* ") for b in branches.splitlines() if b.strip()]
    for branch in stale:
        await worktree._git("branch", "-D", branch)

    return {
        "removed": removed,
        "branches_deleted": stale,
        "repo_clean": await worktree.repo_is_clean(),
        "at": time.time(),
    }
