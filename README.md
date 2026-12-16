# Autonomous Digital Development Engineer

Takes a broken feature described only at a high level — what's wrong and what
"working" looks like, *not* the root cause or the fix — and autonomously
investigates, patches, and proves it working end to end from one button.

The ticket is treated as a **claim, not a spec**: the system independently
reproduces, and where its findings contradict the ticket it says so.

Target repo: `~/target-sdk` (the target SDK).

## Run it

```bash
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8848 --workers 1
```

Then open <http://127.0.0.1:8848>.

## Credentials

This runs on the Claude Agent SDK, which shells out to the Claude Code CLI —
it is Claude-only, there is no OpenAI equivalent to switch to. The SDK reads
plain `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` / `ANTHROPIC_CUSTOM_HEADERS`
from the environment; nothing in this repo hardcodes a gateway. To use a
normal Claude key, set `ANTHROPIC_API_KEY` and leave `ANTHROPIC_BASE_URL` /
`ANTHROPIC_CUSTOM_HEADERS` unset (falls back to `api.anthropic.com`).

**`--workers 1` is not optional.** The run registry and the SSE subscriber set
live in process memory. A second worker gets its own copy, so half the browser
connections would attach to a process that is not running the run and would see
DB replay only, never live events.

**Turn `--reload` off for the demo.** Saving a file kills in-flight runs.

The browser calls this app **directly over CORS**. Do not proxy SSE through a
dev server — it buffers, and the stream looks frozen.

## The two mechanisms that carry the thesis

**`ticket_claims`** are extracted at intake, *before any evidence exists*.
**The environment fingerprint** is collected by running real binaries, with no
agent involved. Divergence is then a **computed join** between those two
structured lists (`app/fingerprint.py:diverge`) — not a model asked to "notice
discrepancies". It always renders, costs nothing, and cannot be hallucinated.

This box is **gfx1150 (PNR)**; the reference tickets were filed against
**gfx1151 (GPK)**, so a real divergence appears in every run. Verified: a ticket
claiming `gfx1151` / `GPK` / `ROCm 7.2` yields exactly two contradictions — the
arch and the board — while `7.2` against an observed `7.2.3` correctly does
*not* fire, because it is a less precise way of saying the same thing.

## Pipeline

Five agent calls, not seven. Fingerprint, verify, report and publish are
deterministic Python — fast, unfailing, impossible to hallucinate.

Every phase runs on **Sonnet 5**, pinned by `config.FORCE_MODEL`. The per-phase
tier each step would otherwise want is kept in the "ideal tier" column and in
`config._TIER_*`, so restoring the mixed-model mapping is one line (`FORCE_MODEL
= None`).

| # | Phase | Kind | Ideal tier | Tools |
|---|---|---|---|---|
| 0 | `ticket_fetch` | subprocess `claude -p` + Atlassian MCP | haiku | — |
| 1 | `intake` | `query()` | haiku | Read, Glob, Grep |
| 2 | `fingerprint` | **pure Python** | — | — |
| 3 | `reproduce` | `query()` | sonnet | Bash, Read, Glob, Grep |
| 4 | `analyze` | `query()` | opus | Read, Glob, Grep (**no Bash**) |
| 5 | `fix` | `query()` | opus | Bash, Read, Edit, Write, Glob, Grep |
| 6 | `verify` | Python re-run ×2 + tool-less judge | haiku | none |
| 7 | `report` | f-string template | — | — |
| 8 | `publish` | deterministic git | — | — |

Budgets are sized for whichever model `FORCE_MODEL` names. On Sonnet 5 a single
tool-less call measures ~$0.05, so the haiku-sized ceilings were raised (intake
0.10 → 0.50, judge 0.05 → 0.30) — otherwise those phases truncate on their first
turn and degrade to `INSUFFICIENT_INFO` for a purely budgetary reason.

Analyze = 0–4. Fix = 5–8, **upgrading the same run row in place** — `mode` flips,
phases append under the same `run_id`, the SSE stream never breaks.

## Publishing: PR against upstream, degrading to a local branch

The publisher targets `example-org/target-sdk` directly — push the
`auto-fix` branch, then `gh pr create --base main`. Before pushing anything it
asserts **both** that the remote resolves to `UPSTREAM_SLUG` (a remote *named*
`origin` proves nothing) and that the account genuinely has write access, asked
of the API rather than assumed.

**That check currently fails, so no PR can be opened yet:**

| Probe | Result |
|---|---|
| `repos/example-org/target-sdk` → `permissions.push` | `false` |
| `git push --dry-run origin` | `403 — Write access to repository not granted` |
| `gh repo fork` → personal | `403 — policy` |
| `members_can_create_repositories`, all 14 orgs | `false` |

The token carries the `repo` scope, so this is a repository ACL, not a token
problem. Until someone grants write on that repo, a run commits to the local
`auto-fix` branch and the trace states the reason verbatim rather than
implying a PR exists.

**Nothing needs changing when access lands.** `assert_push_target()` starts
returning True and the same code path pushes and opens the PR. The readiness
panel shows this as a red `no upstream write access` dot today.

Layer 0 is unaffected either way: `git push` and `gh` are denied to every agent
phase, and Python can only reach the one asserted target.

## Safety

Layered, outermost first:

- **Layer 0 — structural.** `git push` and `gh` are not agent-reachable at all.
- **Layer 1 — per-phase tool allowlists.** The analyst has no Bash; intake has
  no Bash. Half the attack surface vanishes by construction.
- **Layer 2 — `can_use_tool`** as sole arbiter under `permission_mode="default"`.
- **Layer 3 — a `PostToolUse` hook** snapshotting `git status --porcelain`, so
  the trace shows exactly which call first dirtied the tree.

Bash is a **command-shape allowlist, not a path filter**: `make
benchmark-cpu-fp32` contains no path while `cat ~/.ssh/id_rsa` does. Command
substitution (`$(`, backticks, `<(`, `${`) is denied outright, and parse failure
denies. Every denial emits `tool.denied` with a `rule_id`.

### Two things to know before touching the safety layer

**`tools` vs `allowed_tools`.** `tools` is *availability*; `allowed_tools` is
*auto-approved without asking*. Putting the phase allowlist in `allowed_tools` —
the natural-looking mistake — pre-approves every call before `can_use_tool` is
consulted, silently bypassing the entire policy. It let a real `git push`
execute during development. Always go through `safety.phase_tool_kwargs(phase)`.

**Every `make` is rewritten with `-o` skips.** A prerequisite chain can pull in
`setup-cpu` or `download-checkpoint` and spend gigabytes without saying so — this
happened in testing. `safety.rewrite_make()` inserts `-o <target>` for each
expensive prerequisite and the rewritten command is emitted into the trace as
visible disclosure of the demo shortcut. Invoking one directly is denied.

## Integrity constraint

`fix_makefile_venv_deps.sh` exists in the target repo and can auto-fix the exact
defect class we demo. **The agent is denied it by exact basename** — a
directory-prefix rule would wrongly deny the sibling oracle too. Otherwise the
demo is an agent calling a fixer, not engineering one. The oracle
`audit_makefile_venv_deps.sh` is used *only* as independent verification (~1.2 s,
no GPU, no venv, 19 genuine open defects on `main` today). Say this out loud on
stage; it makes the result stronger.

## Layout

| Path | What |
|---|---|
| `app/config.py` | every path, budget and constant, hard-coded on purpose |
| `app/db.py` | schema, connection, write lock. Persist **then** publish |
| `app/state.py` | run state machine; illegal transitions raise |
| `app/events.py` | `emit()` and the closed event taxonomy |
| `app/registry.py` | `RunHandle` registry + the global `REPO_LOCK` |
| `app/worktree.py` | one git worktree per run, plus disk preflight |
| `app/sse.py` | subscribe → replay → dedupe → stream |
| `app/safety.py` | `can_use_tool`, command decomposition, allowlists |
| `app/phases.py` | the phase runner: events, JSON extraction, cost |
| `app/fingerprint.py` | deterministic environment + the divergence join |
| `app/prompts.py` | phase prompts — the wording *is* the product |
| `app/pipeline.py` | Analyze (0–4) and Fix (5–8) |
| `app/static/` | the four screens, Obsidian design system |

## Gates

```bash
.venv/bin/python scripts/hello_world.py   # M0  SDK + CLI liveness
.venv/bin/python scripts/m1_gate.py       # M1  schema, state machine, worktree
.venv/bin/python scripts/m2_gate.py       # M2  SSE replay + resume  (server up)
.venv/bin/python scripts/m3_gate.py       # M3  48 policy classifications
.venv/bin/python scripts/m3_live.py       # M3  policy wired into the SDK (~$0.03)
.venv/bin/python scripts/e2e.py [--fix]   # real run against the SDK (~$2–6)
```

M2 has a **manual half**: open <http://127.0.0.1:8848/dev>, start a run, and hit
reload while it is streaming. Full history must replay and streaming continue.
curl will not catch browser-side buffering.

## Insurance

`POST /api/runs/{id}/replay?speed=3` replays a stored run through **the same code
path as the live product**, since `events` is a complete ordered log. It is
labelled `REPLAY` in the UI, in grey — a recording is neither an action nor a
verification, so it never borrows the accent. If the box is wedged at showtime,
last night's real run is visually indistinguishable and honestly labelled.

`POST /api/reset-repo` removes stray worktrees, prunes git's own registrations
(removing the directory alone is not enough) and deletes leftover `praj/*`
branches.
