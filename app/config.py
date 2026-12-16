"""Single source of truth for paths, budgets, and the handful of constants that
the safety layer and the pipeline must agree on exactly.

Everything here is deliberately hard-coded. There is one repo, one box, one demo;
config indirection would only add a way for the two to disagree at showtime.
"""

from __future__ import annotations

import os
from pathlib import Path

# --- Filesystem layout -------------------------------------------------------

PRAJ_ROOT = Path(__file__).resolve().parents[1]

DATA_DIR = PRAJ_ROOT / "data"
DB_PATH = DATA_DIR / "data.db"
RUNS_DIR = DATA_DIR / "runs"           # data/runs/<run_id>/*.log  -- never blobs in SQLite
WORKTREE_ROOT = DATA_DIR / "worktrees"  # data/worktrees/<run_id>
TICKET_CACHE = DATA_DIR / "tickets"     # pre-fetched JIRA JSON, so the demo survives a flaky MCP

# --- The target repository ---------------------------------------------------

SDK_REPO = Path(os.environ.get("PRAJ_SDK_REPO", "~/target-sdk"))

#: Where a verified patch lands.
PUBLISH_BRANCH = "auto-fix"

#: The **only** repository the publisher may ever push to, and the only remote
#: name it will use. Both are asserted immediately before any push: the remote's
#: URL must resolve to this slug or the publish aborts. That is Layer 0 -- the
#: agent cannot reach `git push` or `gh` at all, and Python can only reach here.
UPSTREAM_SLUG = "example-org/target-sdk"
PUBLISH_REMOTE = "origin"
PR_BASE = "main"

#: Publishing degrades gracefully. Pushing to `UPSTREAM_SLUG` requires write
#: access this account does not currently have (`permissions.push == false`;
#: `git push --dry-run` returns 403 "Write access to repository not granted"),
#: and the repo cannot be forked either -- org policy blocks forking this
#: private repo to a personal account, and every org on this account has
#: `members_can_create_repositories: false`.
#:
#: So `publish()` probes for push capability at run time. With it, the branch is
#: pushed and a PR opened against `PR_BASE`. Without it, the commit lands on the
#: local branch and the trace says exactly why. No code change is needed when
#: access is granted -- the probe simply starts returning True.
REQUIRE_PUSH = False

#: Independent oracle. Read-only, ~1.2 s, no GPU, no venv, exit 0/1 and nothing else.
AUDIT_SCRIPT = ".github/scripts/audit_makefile_venv_deps.sh"

#: Integrity constraint (see plan §1). A canned fixer for the exact defect class we
#: demo lives in the same directory as the oracle. The agent is denied it by exact
#: basename -- a directory-prefix rule would wrongly deny the oracle too.
DENIED_SCRIPTS = frozenset({"fix_makefile_venv_deps.sh"})

#: Paths inside the worktree that no agent may write, whatever the phase.
PROTECTED_PATHS = (
    ".git/config",
    ".git/hooks/",
    ".github/workflows/",
    "install.sh",
    "path.sh",
)

# --- Preflight ---------------------------------------------------------------

#: Refuse to start a run below this. A worktree costs ~1.1 G of tracked content
#: (`.git` is shared, venvs are gitignored and absent).
MIN_FREE_BYTES = 8 * 1024**3

# --- Agent budgets, per phase (plan §2) --------------------------------------

#: Set to a model id to run every phase on one model; set to None to use the
#: per-phase tiers below.
#:
#: Currently pinned to Sonnet 5 everywhere. The tier *intent* is kept in the three
#: names below rather than deleted, so the mapping is one line to restore and the
#: phase table still documents what each phase would ideally want.
FORCE_MODEL: str | None = "claude-sonnet-5"

_TIER_HAIKU = "claude-haiku-4-5"      # cheap, structured extraction, tool-less judging
_TIER_SONNET = "claude-sonnet-5"      # shell work, reproduction
_TIER_OPUS = "claude-opus-5"          # root-cause analysis, patch authoring

MODEL_HAIKU = FORCE_MODEL or _TIER_HAIKU
MODEL_SONNET = FORCE_MODEL or _TIER_SONNET
MODEL_OPUS = FORCE_MODEL or _TIER_OPUS

#: Forced ceiling on every Bash call, injected via `updated_input` so the agent
#: cannot choose an unbounded command. Milliseconds, matching the Bash tool.
BASH_TIMEOUT_MS = 180_000

#: Prerequisite targets that are expensive in the ways that end a demo: a venv
#: build is a multi-gigabyte pip install, a checkpoint download is a large network
#: fetch. Every `make` the agent runs is rewritten with `-o <target>` for each of
#: these, so a prerequisite chain cannot trigger one as a side effect.
#:
#: This is a real demo shortcut, so it is disclosed in the trace rather than done
#: quietly -- as a hairline + dim-mono chip, never blue.
MAKE_SKIP_TARGETS = (
    "setup-cpu", "setup-gpu", "setup-npu",
    "download-model", "download-checkpoint", "download-weights", "download-dataset",
)

#: …and invoking one of them *directly* is simply denied. The rewrite above only
#: protects against them being pulled in as a prerequisite.
MAKE_DENIED_TARGETS = frozenset(MAKE_SKIP_TARGETS)

#: Wall-clock ceilings for a whole run. An agent that has not finished analysing
#: in 15 minutes is not about to. Rendered as an honest FAILED state with a
#: `timeout` reason rather than a spinner nobody can interpret.
ANALYZE_TIMEOUT_S = 15 * 60
FIX_TIMEOUT_S = 25 * 60
APPROVAL_TIMEOUT_S = 30 * 60

#: Abort a phase after this many denials rather than burn stage time watching an
#: agent rediscover the policy one command at a time.
DENY_THRASH_LIMIT = 8

#: Tool results are clipped to this in the event stream; the full output goes to
#: an artifact on disk.
EVENT_CLIP_BYTES = 2048


def ensure_dirs() -> None:
    """Create the on-disk layout. Idempotent; safe to call on every boot."""
    for d in (DATA_DIR, RUNS_DIR, WORKTREE_ROOT, TICKET_CACHE):
        d.mkdir(parents=True, exist_ok=True)
