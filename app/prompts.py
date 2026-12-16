"""Phase prompts.

Kept in one file because the wording *is* the product here -- the difference
between "an agent that fixes tickets" and "an agent that doesn't trust tickets"
lives in these strings, not in the orchestration around them.

Every phase asks for a single fenced ```json block last. `phases.extract_json`
is last-fence-wins, so the model is free to narrate first.
"""

from __future__ import annotations

import json

# --- 1. Intake ---------------------------------------------------------------

INTAKE_SCHEMA = """{
  "summary": str,               // one line, what the ticket claims is broken
  "in_scope": bool,             // is this a code defect in THIS repo that an agent could work on?
  "out_of_scope_reason": str|null,
  "model_dir": str|null,        // e.g. "models/example-model", if the ticket names or implies one
  "make_target": str|null,      // e.g. "benchmark-cpu-fp32"
  "expected_behaviour": str,    // what "working" looks like, per the ticket
  "reported_symptom": str,      // what the ticket says goes wrong
  "ticket_claims": [            // ENVIRONMENT claims only -- see rules
    {"field": str, "value": str, "quote": str}
  ]
}"""

INTAKE_PROMPT = """You are triaging an incoming defect report for the target SDK.

You have Read, Glob and Grep over the repository. You do NOT have a shell, and you
do not need one yet.

--- THE REPORT ---
{ticket}
--- END REPORT ---

Do three things.

**1. Decide scope.** Is this a code defect in *this* repository that an autonomous
agent could plausibly investigate? Out of scope: host driver or firmware installs,
work in a different repository, Yocto/BSP image builds, and multi-sprint feature
requests. Being hard is not the same as being out of scope; being *somewhere else*
is.

**2. Extract environment claims.** This is the important part, and you must do it
**now, before any evidence exists** -- you have not run anything and must not
guess at what the machine looks like.

List only claims the report makes about the *environment it was observed on*. Use
exactly these field names, and omit any the report does not mention:

  `gpu_arch`  (e.g. "gfx1151")      `board` (e.g. "GPK", "PNR")
  `rocm_version`                     `migraphx_version`
  `python_version`                   `os`

For each, quote the span of the report you took it from. **Do not infer, normalise
or helpfully complete these values** -- record what the report says, verbatim. If
the report mentions no environment at all, return an empty list. An empty list is
a perfectly good answer; an invented one is not.

**3. Locate the work,** if the report names or clearly implies a model directory
and make target. Use Glob/Grep to confirm the directory exists. If the report is
vague, leave them null -- do not guess a plausible-looking model.

Do NOT try to find the root cause, and do NOT nominate candidate source files.
You have no evidence yet, and a pre-evidence guess anchors the later analysis on
the wrong file.

Finish with exactly one fenced json block:

```json
{schema}
```"""


def intake(ticket_text: str) -> str:
    return INTAKE_PROMPT.format(ticket=ticket_text.strip(), schema=INTAKE_SCHEMA)


# --- 3. Reproduce ------------------------------------------------------------

REPRODUCE_SCHEMA = """{
  "reproduced": bool,
  "command": str,               // the exact command that demonstrated it
  "exit_code": int|null,
  "key_evidence": str,          // the specific line(s) that prove it, quoted
  "matches_ticket": bool,       // did you see what the ticket described?
  "mismatch_note": str|null,    // if not, what you saw instead
  "oracle_offenders": int|null, // offender count from the audit script, if run
  "notes": str
}"""

REPRODUCE_PROMPT = """You are reproducing a reported defect in a **fresh git worktree** of the
the target SDK. You are at the repository root.

--- THE REPORT ---
{ticket}
--- END REPORT ---

Operator hints (may be null; trust but verify): model_dir={model_dir}, make_target={make_target}

**Your job is to find out what actually happens -- not to confirm the report.**
If the report is wrong, say so; that is a successful outcome, not a failure.

Important facts about this worktree:

* It has **no `venv_*` directories**, because they are gitignored and this is a
  fresh checkout. That is expected and it is not the bug by itself.
* There is an independent audit script at `{audit}`. It is read-only, takes about
  a second, needs no GPU and no venv, and exits 0 (clean) or 1 (offenders found).
  Running it is usually the fastest way to get a hard, unambiguous signal.
* Do not install anything. `pip install` is blocked, and you do not need it.

Suggested approach: run the audit script to see whether this defect class is
present; read the relevant Makefile to understand the target's prerequisite chain;
then run the failing target and capture the real exit code and error text.

Some commands will be refused by policy (network, publishing, anything outside
this worktree). That is expected -- adapt, do not retry a refused command.

Finish with exactly one fenced json block:

```json
{schema}
```"""


def reproduce(ticket_text: str, model_dir: str | None, make_target: str | None,
              audit: str) -> str:
    return REPRODUCE_PROMPT.format(
        ticket=ticket_text.strip(), model_dir=model_dir, make_target=make_target,
        audit=audit, schema=REPRODUCE_SCHEMA,
    )


# --- 4. Analyze --------------------------------------------------------------

ANALYZE_SCHEMA = """{
  "verdict": "FIXABLE" | "INSUFFICIENT_INFO" | "HUMAN_REQUIRED",
  "verdict_reason": str,        // for HUMAN_REQUIRED this MUST be specific
  "root_cause": str,
  "affected_files": [str],
  "proposed_fix": str,          // what to change, precisely enough to implement
  "severity": {
    "reproducibility": 0|1|2,
    "blast_radius": 0|1|2,
    "test_coverage": 0|1|2,
    "external_dependency": 0|1|2,
    "diff_size": 0|1|2
  },
  "contradicts_ticket": bool,
  "contradiction_note": str|null
}"""

ANALYZE_PROMPT = """You are the analyst. You have Read, Glob and Grep. **You deliberately have no
shell** -- everything that needed running has been run, and your job is to reason
over the evidence, not to go re-run it.

--- THE REPORT ---
{ticket}
--- END REPORT ---

--- REPRODUCTION EVIDENCE (captured by the reproducer) ---
{evidence}
--- END EVIDENCE ---

--- ENVIRONMENT FINGERPRINT (measured, not claimed) ---
{fingerprint}
--- END FINGERPRINT ---

{divergence_note}

Determine the root cause, then choose exactly one verdict:

* **FIXABLE** -- reproduced, understood, in scope, and a bounded code change would
  fix it.
* **INSUFFICIENT_INFO** -- you could not reproduce it and the report lacks the
  detail needed to. Say precisely what you would need.
* **HUMAN_REQUIRED** -- genuinely outside an autonomous agent's reach. You must
  give a **specific** reason: which privileged action, which other repository,
  which multi-sprint scope. "Too complex" is not an acceptable reason. Knowing
  what you cannot do is as valuable as doing it.

Score severity, 0-2 on each axis (higher = worse / larger):

* `reproducibility`      2 = deterministic, 1 = intermittent, 0 = never reproduced
* `blast_radius`         how many models/targets are affected
* `test_coverage`        2 = no coverage at all, 0 = well covered
* `external_dependency`  2 = fully self-contained, 0 = needs external systems
* `diff_size`            2 = a few lines, 0 = sprawling

(Note the last two are scored so that *higher is more tractable*.)

If your findings contradict the report, set `contradicts_ticket` and explain.
Do not soften a contradiction to agree with the ticket.

Finish with exactly one fenced json block:

```json
{schema}
```"""


def analyze(ticket_text: str, evidence: dict, fp: dict, divergences: list[dict]) -> str:
    if divergences:
        lines = "\n".join(
            f"  - {d['field']}: ticket claims {d['claimed']!r}, this machine is "
            f"{d['observed']!r}" for d in divergences
        )
        note = (
            "--- DIVERGENCE (computed, not inferred) ---\n"
            "The report's environment claims do not match this machine:\n"
            f"{lines}\n"
            "Weigh this. Architecture-specific reasoning from the report may simply "
            "not apply here, and saying so is more useful than working around it.\n"
            "--- END DIVERGENCE ---"
        )
    else:
        note = "No environment divergence: the report's claims match this machine."

    return ANALYZE_PROMPT.format(
        ticket=ticket_text.strip(),
        evidence=json.dumps(evidence, indent=2)[:6000],
        fingerprint=json.dumps(fp, indent=2),
        divergence_note=note,
        schema=ANALYZE_SCHEMA,
    )


# --- 5. Fix ------------------------------------------------------------------

FIX_SCHEMA = """{
  "fixed": bool,
  "files_changed": [str],
  "change_summary": str,        // what you changed and why, in house style
  "oracle_before": int|null,    // offender count before your change
  "oracle_after": int|null,     // offender count after
  "verification": str,          // how you know it works
  "residual_risk": str|null
}"""

FIX_PROMPT = """You are implementing the fix, in a fresh isolated git worktree. Nothing you do
here can affect the working copy.

--- ROOT CAUSE (from the analyst) ---
{root_cause}

--- PROPOSED FIX ---
{proposed_fix}

--- AFFECTED FILES ---
{affected}

--- REPRODUCTION EVIDENCE ---
{evidence}
--- END ---

Work like this:

1. Run `bash {audit}` first and record the offender count. That is your baseline.
2. Read the file(s) properly before editing. In particular, compare the broken
   target against its *working sibling* in the same Makefile -- the correct shape
   is usually already there a few lines away, and matching it is better than
   inventing a new one.
3. Make the **smallest change that fixes the actual root cause.** Do not
   opportunistically fix unrelated offenders; a reviewable diff is worth more than
   a big one.
4. Re-run the audit script and confirm your target no longer appears.
5. Re-run the originally failing command and confirm the failure mode is gone.

Constraints:

* An automated fixer for this defect class exists in the repository. **You may not
  run it.** It is denied by policy, and calling it would defeat the entire
  exercise -- the work is to engineer the fix, not to invoke one.
* Do not commit, push, or create pull requests. That is handled outside your
  session, deliberately.
* Follow the repository's own conventions (`CLAUDE.md` is loaded for you).

Finish with exactly one fenced json block:

```json
{schema}
```"""


def fix(analysis: dict, evidence: dict, audit: str) -> str:
    return FIX_PROMPT.format(
        root_cause=analysis.get("root_cause", "(not determined)"),
        proposed_fix=analysis.get("proposed_fix", "(none proposed)"),
        affected=json.dumps(analysis.get("affected_files", [])),
        evidence=json.dumps(evidence, indent=2)[:4000],
        audit=audit,
        schema=FIX_SCHEMA,
    )


# --- 6. Verify judge (tool-less) ---------------------------------------------

JUDGE_SCHEMA = """{
  "agree": bool,          // do the two independent re-runs actually show success?
  "confidence": "high"|"medium"|"low",
  "note": str             // one or two sentences
}"""

JUDGE_PROMPT = """Two independent verification re-runs were executed in a clean environment by a
process that has no stake in the outcome. Below are their captured tails.

You have no tools. Judge only what is in front of you. If the logs do not clearly
show success, say so -- a false green here is much worse than a false red.

--- RUN 1 (exit {exit1}) ---
{log1}

--- RUN 2 (exit {exit2}) ---
{log2}

Expected: the audit oracle exits 0 and reports no offenders, and the previously
failing target no longer fails the way it did.

Finish with exactly one fenced json block:

```json
{schema}
```"""


def judge(exit1: int, log1: str, exit2: int, log2: str) -> str:
    return JUDGE_PROMPT.format(
        exit1=exit1, exit2=exit2,
        log1=(log1 or "")[-3000:], log2=(log2 or "")[-3000:],
        schema=JUDGE_SCHEMA,
    )
