# Autonomous Digital Development Engineer — Execution Plan

Hackathon MVP, solo, ~12 focused hours. A portal that takes a broken feature
described only at a high level — what's wrong and what "working" looks like, *not*
the root cause or the fix — and autonomously investigates, patches, and proves it
working end to end from one button.

---

## 0. Thesis and context

**The ticket is a claim, not a spec.** Most "AI fixes your JIRA" demos are
ticket-text-in, patch-out. This one never trusts the ticket: it independently
reproduces, and where its findings contradict the ticket it says so. Two mechanisms
make that visible and are the intellectual core of the product:

- **`ticket_claims`** — extracted at intake, *before any evidence exists*.
- **Environment fingerprint** — deterministic, non-agent, collected every run.

Divergence is then a **computed join** between those two structured lists, not a
model asked to "notice discrepancies." It always renders, costs nothing, and cannot
be hallucinated. This box is **gfx1150 (PNR)**; the reference tickets were filed
against **gfx1151 (GPK)** — so a real, honest divergence appears on screen in every
single run.

### Target

`~/target-sdk` — the target SDK, 48 model dirs, each
with a `Makefile`, `scripts/`, `requirements.txt`. Python 3.12, ROCm 7.2.3,
gfx1150, `migraphx-driver` present.

### Three intake paths

Single JIRA ticket URL · JIRA JQL/filter-board URL · freeform text.

### Two actions

- **Analyze** — reproduce and validate only. No code changes.
- **Fix** — upgrades an existing Analyze in place, then patches, verifies, opens a PR.

### Verdicts

| Verdict | Meaning | Reference |
|---|---|---|
| `FIXABLE` | Reproduced, in scope, attempt it | PROJ-9297, 9312 |
| `INSUFFICIENT_INFO` | Cannot reproduce; ticket lacks detail | 9305 ("build failures are seen" → "Works now") |
| `HUMAN_REQUIRED` | Outside agent capability, with a **specific** reason | 9270 host driver install · 1702 other repo/Yocto · 653 multi-sprint feature |

Those three `HUMAN_REQUIRED` examples fail for three *different* reasons. Showing
that distinction is a core demo beat — the agent knowing what it can't do.

### Severity rubric (0–2 each, total 0–10)

`reproducibility` · `blast_radius` · `test_coverage` · `external_dependency` · `diff_size`
→ `ai_fixable = reproducibility >= 1 AND external_dependency >= 1`

---

## 1. The demo bug set — no seeding required

The SDK ships `.github/scripts/audit_makefile_venv_deps.sh`, a detector for a real
recurring defect: a Makefile target invoking `$(PYTHON_CPU/GPU/NPU)` without the
matching `setup-*` in its prereq chain, which dies at runtime with **exit 127**.
Against `main` today:

```
FAIL  19 offender(s) found                                    (1.2 s wall clock)
  models/example-model/Makefile     'benchmark-cpu-fp32'  uses $(PYTHON_CPU) but no setup-cpu dep
  models/qwen3_omni/Makefile  'check-system'        uses $(PYTHON_GPU) but no setup-gpu dep
  models/segformer/Makefile   'benchmark-cpu-fp16'  uses $(PYTHON_CPU) but no setup-cpu dep
```

**Tier A — primary demo path.** 19 genuine open defects in `main`, same class as
real filed tickets (PROJ-9312; a commit that fixed a make
benchmark target failing with exit 127). Nothing seeded or reverted. Oracle is
~1.2 s, needs no GPU and no venv, and is unambiguous.

```make
benchmark-cpu-fp32: ensure-runs-dir export-cpu          # ← no setup-cpu
	@$(PYTHON_CPU) $(SCRIPTS_DIR)/benchmark.py ...      # ./venv_cpu/bin/python → exit 127

benchmark-gpu-fp32: _gpu-warning ensure-runs-dir export-gpu   # correct sibling
```

The bug is self-limiting: with no venv, the target dies at the first interpreter
invocation in seconds and never reaches an expensive build. **This is why Tier A is
the primary path** — it removes the two largest demo-day risks (pip-install
stampede, disk exhaustion) rather than mitigating them.

> **Integrity constraint.** `fix_makefile_venv_deps.sh` exists and can auto-fix this
> class. The agent is **denied** it — otherwise the demo is an agent calling a fixer,
> not engineering one. The audit script is used *only* as an independent oracle.
> State this out loud on stage; it makes the result stronger.

**Tier B — optional second act.** dinov2 / MIGraphX external-weights
(PROJ-9297): real GPU, multi-minute, genuinely subtle. Only this tier needs
pre-warmed venvs, the `make -o` skip rewrite, and the demo-shortcut disclosure.

---

## 2. Architecture

### Pipeline — 5 agent calls, not 7

Seven phases is seven process boundaries but only four genuine agent decisions;
each `query()` costs ~5–15 s of spin-up. Fingerprint, verify-rerun, report, and
publish are **deterministic Python**, which makes them fast, unfailing, and
impossible to hallucinate.

| # | Phase | Kind | Model | Tools | Turns | Effort | Budget |
|---|---|---|---|---|---|---|---|
| 0 | `ticket_fetch` | subprocess `claude -p` | — | — | — | — | 90 s |
| 1 | `intake` | `query()` | `claude-haiku-4-5` | Read, Glob, Grep | 8 | low | $0.10 |
| 2 | `fingerprint` | **pure Python** | — | — | — | — | 3 s |
| 3 | `reproduce` | `query()` | `claude-sonnet-5` | Bash, Read, Glob, Grep | 15 | medium | $0.50 |
| 4 | `analyze` | `query()` | `claude-opus-5` | Read, Glob, Grep (**no Bash**) | 20 | high | $1.50 |
| 5 | `fix` | `query()` | `claude-opus-5` | Bash, Read, Edit, Write, Glob, Grep | 40 | xhigh | $4.00 |
| 6 | `verify` | Python re-run ×2 + 1 tool-less `query()` | `claude-haiku-4-5` | none | 1 | low | $0.05 |
| 7 | `report` | template (+ optional haiku prose) | `claude-haiku-4-5` | none | 1 | low | $0.05 |
| 8 | `publish` | deterministic `git push` + `gh pr create` | — | — | — | — | 60 s |

**Analyze** = 0–4. **Fix** = 5–8, upgrading the same run in place.

Design notes worth not second-guessing:

- **Intake absorbs the scope gate** — it's one boolean field, not a whole session.
  It early-exits out-of-scope issues, preserving the demo beat for free.
- **Intake emits `ticket_claims`** but **not** candidate files — a pre-evidence file
  guess anchors the analyst on the wrong file.
- **The analyst has no Bash.** It reasons over the reproducer's captured logs. Safety
  win and quality win: it can't wander off re-running things.
- **No orchestrator retry loop in Fix.** One `query(max_turns=40)`; the agent's own
  loop already retries. "Attempts" are counted from oracle invocations in the event
  stream — deleting a whole table and a class of state.
- **Verify keeps the claim, cuts the agent.** "Doesn't mark its own homework" is a
  *process* property: a fresh `subprocess` re-run in a clean env, twice, both green,
  plus one tool-less haiku judge over the two log tails. More trustworthy on stage
  than a second LLM, and a 20-minute build.
- Each phase prompts for a fenced ```json block; parse with last-fence-wins, one
  haiku repair call on failure, always store `raw_tail`. A parse error must degrade
  to `INSUFFICIENT_INFO`, never kill an otherwise-good run.
- `setting_sources=["project"]` + `cwd`=worktree loads the SDK's own `CLAUDE.md`, so
  patches follow house comment style for free.

### Isolation — one git worktree per run

Measured: tracked content **1.1 G**, `.git` 3.8 G shared, venvs gitignored and
absent. So a worktree costs ~1.1 G, not 4.9 G.

- **Honest reproduction** — fresh worktree has no `venv_*`, so exit 127 is real.
- **No pollution** — the agent cannot dirty the working copy.
- **Free diff + rollback** — branch already isolated; discard by removing it.

One run at a time (`REPO_LOCK`); worktree removed on terminal state; preflight
refuses to start below 8 GB free.

### State machine

```
QUEUED ─▶ RUNNING ─┬─▶ ANALYZED ──▶ RUNNING (Fix upgrade, same row)
                   ├─▶ AWAITING_APPROVAL ─▶ PUBLISHING ─▶ DONE
                   ├─▶ BLOCKED   (out of scope / not reproduced / human required)
                   └─▶ FAILED    (infra, budget, turns, timeout)
```

`ANALYZED → RUNNING` **upgrades one run row in place** — `mode` flips
`analyze`→`fix`, phases 5–8 append with the same `run_id`, the SSE stream never
breaks, the UI card just grows. Far less code than parent/child runs and it demos
better as one continuous trace. Guard: only if `repo_head` unchanged, tree clean,
state `ANALYZED`, verdict `FIXABLE` — else start a fresh run and say so in the UI.

`AWAITING_APPROVAL` gates **both** the PR push and the JIRA comment. One button, two
publish actions; skippable if the demo runs long.

### Data model (SQLite, WAL, `--workers 1`)

Four tables: `runs`, `phases`, `events`, `artifacts`.

- `events.seq` is a **global** autoincrement → `Last-Event-ID` resume is trivially
  correct.
- **Logs go to disk** (`data/runs/<run_id>/*.log`), never blobs in SQLite; store
  path + size + sha. A benchmark log can be megabytes.
- Verdicts and the severity rubric are **denormalized columns** on `runs` for cheap
  list queries. No `attempts` table, no `verdicts` table.
- `session_id` captured but unused for resume — 5 minutes of work, makes
  `claude --resume <sid>` post-mortem possible when a demo goes sideways.
- One connection, one `asyncio` write lock, `busy_timeout=5000`,
  `synchronous=NORMAL`, `foreign_keys=ON`.

### Process model

> One uvicorn process, `--workers 1`, pipeline as `asyncio.create_task`.
> No threads, no Celery, no Redis, no Postgres.

`query()` is already an async generator over a subprocess; everything else (`git`,
`gh`, `rocminfo`, `claude -p`) goes through `asyncio.create_subprocess_exec`.
Nothing blocks the loop. Multiple workers would split the in-memory bus and silently
drop half the events — write `--workers 1` in the README.

Do **not** use `BackgroundTasks` (no handle ⇒ no cancel). Module-level registry with
`RunHandle{task, subscribers, approval}` plus a global `REPO_LOCK`.

### Trace + SSE

**SQLite is the source of truth; the queue is a nice-to-have.** Persist each event
*before* publishing; a dropped subscriber loses nothing because reconnect replays
from the DB. That single invariant makes browser-refresh survival free.

`GET /api/runs/{id}/events` — subscribe → replay from DB → dedupe overlap → live.
That ordering has no race. Plus `Last-Event-ID`, 15 s keepalive comments, and
`X-Accel-Buffering: no`.

**Call FastAPI directly from the browser with CORS — do not proxy SSE through
Next.js**, which will buffer it. Verify in a real browser, not curl.

`include_partial_messages=True` for live typing, but **never persist deltas**
(`persist=False`) — live viewers see typing, refreshers see finished blocks, and the
events table stays ~20× smaller. Always clip tool results to ~2 KB in the event and
write the full output to an artifact.

Event taxonomy: `run.*`, `phase.*`, `agent.text|thinking|delta`, `tool.use|result|denied`,
`proc.line`, `fingerprint`, **`divergence`** (emit each individually — it's the money
shot), `verdict`, `artifact`, `cost`.

### Safety — layered, outermost matters most

**Layer 0 — structural.** `git push` and `gh pr create` are **not agent-reachable**;
`gh` and `git push` are denied unconditionally. Python does them with a hard-coded
`fork` remote, asserted before use. "Pushed to the wrong remote" becomes
*impossible*, not merely unlikely. Worth more than any regex.

**Layer 1 — per-phase tool allowlists.** The analyst has no Bash; intake has no Bash.
Half the attack surface vanishes by construction.

**Layer 2 — `permission_mode="default"` + `can_use_tool` as sole arbiter.** Never
`bypassPermissions`, never `acceptEdits`.

**Layer 3 — `PostToolUse` hook** snapshots `git status --porcelain` after every
Edit/Write, so the trace shows exactly when the tree diverged.

`can_use_tool` specifics:

- File tools: `Path.resolve()` (not `abspath` — defeats symlinks and `../`), deny
  outside the worktree; protect `.git/config`, `.git/hooks/`, `.github/workflows/`,
  `install.sh`, `path.sh`.
- `WebFetch`/`WebSearch`/`Task`: denied.
- **Bash: deny by default via command-shape allowlist**, not a path filter — `make
  benchmark-cpu-fp32` contains no path while `cat ~/.ssh/id_rsa` does. Decompose on
  `; && || |`; **deny command substitution outright** (`$(`, backticks, `<(`) —
  agents adapt in one turn and it collapses a huge evasion surface. Parse failure ⇒
  deny.
- Per-phase binary allowlist; git subcommand allowlist (`push fetch pull remote
  config reset --hard clean rebase worktree` always denied); redirect targets and
  `cd` must stay inside the worktree; `pip install` blocked outside setup.
- **Force a timeout** on every Bash call via `updated_input` so the agent cannot
  choose an unbounded command.
- **Deny thrash counter** — abort the phase at 8 denies with
  `stop_reason="policy_thrash"` rather than burn 4 minutes of stage time.
- Every denial emits `tool.denied` with a `rule_id`; a live "blocked N unsafe
  commands" counter is a genuinely good demo beat.

Tier B only: rewrite `make` → `make -o setup-cpu -o setup-gpu -o download-model ...`
so a prereq chain can't trigger a 20 GB ROCm install, and emit the rewritten command
in the trace as visible disclosure of the demo shortcut.

---

## 3. UI (obsidian-design)

The system's "one accent, three jobs" maps unusually cleanly here — blue is only
ever **action** (the Fix button), **verification** (oracle passed / verified chip),
or **live** (streaming pulse dot).

1. **Intake** — display headline; one composer taking a JIRA URL, a JQL URL, or
   freeform text. Operator override fields (`model_dir`, `make_target`), prefilled
   and editable, so a demo can't go off-script.
2. **Queue** — filter-board results as hairline-separated rows: key, summary,
   severity numeral, verdict chip, Analyze / Fix.
3. **Run** — sticky-left phase rail; scrolling-right live trace, then verdict card,
   divergence list, diff, before/after logs, PR link, token/time/cost.
4. **Report** — severity breakdown, environment badge, and the draft JIRA comment in
   an editable composer with Approve-and-post.

Two system rules that matter here: failure is **grey, not red** (`--ob-discard`) — a
rejected ticket is a non-event, not an error; and the demo-shortcut disclosure is a
hairline + dim-mono chip, **never blue**, since it is neither action nor verification.

---

## 4. Milestones

Each milestone has an acceptance gate. Do not start the next until the gate passes.

### M0 — Preflight (tonight, before the clock starts) · ~1 h

- Install `claude-agent-sdk` (0.2.148), pin it and `claude` CLI 2.1.251 in
  `requirements.txt`. Run one hello-world `query()`.
- **Repoint the Atlassian MCP off the retired SSE transport** —
  `https://mcp.atlassian.com/v1/sse` was retired after 2026-06-30; it still answers
  but the whole JIRA ingest path hangs off it. Move to `.../v1/mcp`.
- Note: the Atlassian MCP is scoped to `~/ticket-agent` — the
  `claude -p` subprocess **must** run with `cwd=praj` or it gets zero tools.
- `gh repo fork example-org/target-sdk`; add remote `fork`; verify `gh auth status`.
- Pick 3 demo issues (1 Tier A fixable, 1 human-required, 1 insufficient-info),
  fetch and cache their text to JSON.

**Gate:** hello-world `query()` returns; `audit_makefile_venv_deps.sh` runs in ~1 s;
`fork` remote resolves to your own GitHub account.

### M1 — Foundation · ~1 h
Schema DDL, `emit()`, write lock, `RunHandle` registry, `transition()` with illegal
transitions raising, worktree create/remove, disk preflight.
**Gate:** `sqlite3 data.db .tables` shows four tables; a worktree creates and removes cleanly.

### M2 — Trace spine · ~1 h
SSE endpoint with DB replay + `Last-Event-ID` + keepalive; a fake 20-event pipeline
that sleeps.
**Gate:** **refresh the browser mid-stream** — full history replays and streaming
continues. This is the load-bearing hour; do not skip the refresh test.

### M3 — Safety gate · ~1 h
`can_use_tool`, command decomposition, per-phase allowlists, forced timeouts, deny
counter.
**Gate:** ~15 hand-written command strings classify correctly, including `make x`,
`rm -rf /`, `cat ~/.ssh/id_rsa`, `git push`, `python $(evil)`, `cd /tmp`,
`fix_makefile_venv_deps.sh`.

### M4 — Phase runner · ~1 h
`run_phase(key, prompt, opts) -> dict`: message→event mapping, JSON extraction with
one repair, cost accounting, phase rows.
**Gate:** one real phase streams end to end with cost recorded.

### M5 — Analyze path complete · ~2 h
Intake (+ `ticket_claims`), deterministic fingerprint, divergence set-diff,
reproducer, analyst with rubric and verdict.
**Gate:** a real Tier A run reaches `REPRODUCED` with exit 127 captured, produces a
severity score, and shows the **gfx1150 vs gfx1151 divergence** in the trace. Run it
twice cleanly. **Ship-order rule: if everything after this slips, you still have a
product.** Fix is the encore, not the act.

### M6 — UI · ~4 h
Four screens, readiness preflight panel (venvs/disk/gh/fork/repo-clean as green-red
dots), trace viewer, verdict + divergence panels, Reset-repo button.
**Gate:** an Analyze run is fully legible to someone who has never seen the project.

### M7 — Fix path · ~2 h
Fixer, branch + commit, `ANALYZED→RUNNING` upgrade, deterministic verify ×2 + haiku
judge, report template, `git push` + `gh pr create`, `AWAITING_APPROVAL`.
**Gate:** a real PR URL on the fork, from a real patch, with the audit oracle green.

### M8 — Hardening + insurance · ~1.5 h
Worktree reset pre/post, cancel, timeout enforcement, JIRA write-back with human
approval, token/time/cost readout.

Then **`POST /api/runs/{id}/replay`** — because `events` is a complete ordered log,
replay a stored run at up to 3× with original inter-event deltas, labelled `REPLAY`
in the UI. The safety net is *the same code path as the live product*: if the box is
wedged at showtime, last night's real run is visually indistinguishable and honestly
labelled.

**Gate:** three back-to-back runs leave the tree clean; full dress rehearsal of all
three demo issues, twice.

### Buffer · ~1.5 h
There is always something.

---

## 5. Cut list

Build none of these:

| Cut | Instead |
|---|---|
| Scope gate as its own phase | field in intake JSON |
| Reporter as an agent | f-string template |
| Verifier as an agent | deterministic re-run ×2 + tool-less judge |
| Orchestrator retry loop | one `query(max_turns=40)` |
| `attempts` table | count oracle `tool.use` events |
| Session resume | capture `session_id` for post-mortem only |
| Auto-posting to JIRA | render a draft, human approves |
| Auth, users, multi-repo, multi-tenancy | hard-code one repo, no login |
| Celery / Redis / Postgres / SQLAlchemy | asyncio task + stdlib `sqlite3` |
| Concurrent runs | `REPO_LOCK`, show "queued behind run X" |
| Artifact blobs in DB | files on disk + path row |
| ANSI/log parsing | `<pre>` clipped to last 200 lines |

**Cut under time pressure, in this order:** JQL board view · Tier B entirely · JIRA
write-back (draft only) · attempt history · replay endpoint.

**Irreducible demo:** ticket in → fingerprint with a visible divergence → live trace
→ repro verdict → severity + triage → patch → independent verification → PR link.
Plus one deliberately-`BLOCKED` run proving the agent contradicts the ticket rather
than hallucinating agreement.

---

## 6. Ranked risks

| # | Risk | Mitigation |
|---|---|---|
| 1 | Agent burns turns / loops | per-phase `max_turns` + `max_budget_usd`; render exhaustion as an honest verdict, not a stack trace |
| 2 | JSON parse failure | fenced block + last-fence-wins + one repair call; degrade to `INSUFFICIENT_INFO` |
| 3 | JIRA fetch slow/flaky | pre-cache demo tickets; **paste-text is the primary path**, JIRA is garnish; 90 s timeout |
| 4 | Long bash hangs | forced timeout via `updated_input`; heartbeat `proc.line` every 5 s so slow ≠ frozen |
| 5 | Worktree/disk pressure at 92% used | one run at a time, remove on terminal state, refuse below 8 GB |
| 6 | SSE buffering via Next proxy | direct CORS call, `X-Accel-Buffering: no`, verify in browser |
| 7 | Multiple uvicorn workers split the bus | `--workers 1`, `--reload` **off** during the demo (it kills in-flight runs on save) |
| 8 | Agent picks a different model dir than rehearsed | operator override fields; intake told to confirm-or-object |
| 9 | Tier B GPU flakiness (`std::bad_alloc`, NPU ctx) | classify known signatures as `BLOCKED/infra`, not `FAILED/fix`; Tier B optional |
| 10 | `gh`/fork missing at showtime | readiness panel catches it before you're on stage |

Two risks that a pure-Tier-B plan would rank #1 and #2 — a `make` prereq chain
triggering a 20 GB ROCm pip install, and disk exhaustion — are **designed out** by
Tier A rather than mitigated: no venv is needed, and the bug itself fails in seconds.
