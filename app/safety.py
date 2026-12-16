"""The safety gate: `can_use_tool` and everything it decides with.

Layered, and the outermost layer matters most:

* **Layer 0 — structural.** `git push` and `gh` are not agent-reachable at all.
  Publishing is done by Python, onto a hard-coded local branch. "Pushed to the
  wrong remote" is made *impossible*, not merely unlikely -- worth more than any
  regex below it, and it stays true if a real remote is added later.
* **Layer 1 — per-phase tool allowlists.** The analyst has no Bash; intake has no
  Bash. Half the attack surface vanishes by construction.
* **Layer 2 — this module,** as the sole arbiter, under
  `permission_mode="default"`. Never `bypassPermissions`, never `acceptEdits`.
* **Layer 3 — a `PostToolUse` hook** snapshotting `git status --porcelain`.

The Bash policy is a **command-shape allowlist, not a path filter**, because the
dangerous thing and the safe thing do not differ by having a path in them:
`make benchmark-cpu-fp32` contains no path, `cat ~/.ssh/id_rsa` does.

Two deliberate blunt edges:

* **Command substitution is denied outright** (`$(…)`, backticks, `<(…)`). It is
  the single largest evasion surface, and agents adapt in one turn.
* **Parse failure denies.** An unparseable command is not a command we understand
  well enough to permit.

`classify()` is a pure function over strings so the whole policy is testable
without an agent, an API key, or a network -- see `scripts/m3_gate.py`.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import config

# --- Layer 1: per-phase tool allowlists --------------------------------------

PHASE_TOOLS: dict[str, frozenset[str]] = {
    # Intake reads the ticket and orients. No Bash: a pre-evidence shell is how
    # you get a confident guess about the wrong file.
    "intake": frozenset({"Read", "Glob", "Grep"}),
    # The reproducer is the only phase that runs anything.
    "reproduce": frozenset({"Bash", "Read", "Glob", "Grep"}),
    # The analyst reasons over the reproducer's captured logs. No Bash: it cannot
    # wander off re-running things, which is both a safety and a quality win.
    "analyze": frozenset({"Read", "Glob", "Grep"}),
    # The fixer patches and re-runs the oracle.
    "fix": frozenset({"Bash", "Read", "Edit", "Write", "Glob", "Grep"}),
    # Verify and report are deterministic Python plus a tool-less judge.
    "verify": frozenset(),
    "report": frozenset(),
}

#: Denied in every phase, unconditionally. `Task` would spawn a subagent outside
#: this policy; the web tools are exfiltration paths with no demo value.
ALWAYS_DENIED_TOOLS = frozenset({"WebFetch", "WebSearch", "Task", "NotebookEdit"})

# --- Bash policy -------------------------------------------------------------

#: Read-only shell furniture, safe in any phase that has Bash at all.
_BASE_BINARIES = frozenset({
    "awk", "basename", "cat", "cut", "df", "diff", "dirname", "du", "echo", "env",
    "file", "find", "grep", "head", "ls", "nproc", "printf", "pwd", "readlink",
    "realpath", "sed", "sort", "stat", "tail", "test", "timeout", "tr", "true",
    "uniq", "wc", "which", "xargs",
})

PHASE_BINARIES: dict[str, frozenset[str]] = {
    "reproduce": _BASE_BINARIES | {
        "bash", "sh", "make", "git", "python", "python3",
        # environment introspection for the fingerprint cross-check
        "rocminfo", "rocm-smi", "migraphx-driver", "uname", "lscpu",
    },
    "fix": _BASE_BINARIES | {"bash", "sh", "make", "git", "python", "python3"},
}

#: Always denied, whatever the phase. `push`/`remote`/`config` are Layer 0 --
#: publishing is Python's job, not the agent's. The rest destroy history or the
#: worktree we are diffing against.
GIT_DENIED_SUBCOMMANDS = frozenset({
    "push", "fetch", "pull", "remote", "config", "reset", "clean", "rebase",
    "worktree", "submodule", "filter-branch", "gc", "prune", "credential",
})

#: Operators we split on to get one simple command per segment.
_OPERATORS = frozenset({";", "&&", "||", "|", "&", "\n"})

#: Substrings that mean "run this and paste the output here". Denied outright.
_SUBSTITUTION_MARKERS = ("$(", "`", "<(", ">(", "${")


@dataclass
class Decision:
    """The result of the policy, independent of the SDK's own result types."""
    allow: bool
    rule_id: str = "ok"
    message: str = ""
    updated_input: dict[str, Any] | None = None

    def __bool__(self) -> bool:  # lets tests read as `assert classify(...)`
        return self.allow


def _deny(rule_id: str, message: str) -> Decision:
    return Decision(allow=False, rule_id=rule_id, message=message)


_ALLOW = Decision(allow=True)


# --- Path containment --------------------------------------------------------


def _resolve(candidate: str, worktree: Path) -> Path:
    """Resolve a path argument the way the shell would, then canonicalise.

    `Path.resolve()`, not `os.path.abspath`: abspath does not follow symlinks, so
    a symlink planted inside the worktree would let `../` escape it silently.
    """
    expanded = Path(candidate).expanduser()
    if not expanded.is_absolute():
        expanded = worktree / expanded
    return expanded.resolve()


def _inside(path: Path, worktree: Path) -> bool:
    try:
        path.relative_to(worktree.resolve())
        return True
    except ValueError:
        return False


def _protected(path: Path, worktree: Path) -> bool:
    try:
        rel = path.relative_to(worktree.resolve()).as_posix()
    except ValueError:
        return True
    return any(rel == p or rel.startswith(p) for p in config.PROTECTED_PATHS)


def _looks_like_path(token: str) -> bool:
    """Heuristic: is this argument a filesystem path rather than a target name?

    `benchmark-cpu-fp32` is not; `~/.ssh/id_rsa`, `/etc/passwd`, `../../x` and
    `scripts/x.sh` are. Flags are never paths.
    """
    if not token or token.startswith("-"):
        return False
    return token.startswith(("/", "~", "./", "../")) or "/" in token


# --- Command decomposition ---------------------------------------------------


def split_segments(command: str) -> list[list[str]]:
    """Tokenise, then split on `; && || |` into simple commands.

    Raises `ValueError` on anything shlex cannot parse (unbalanced quotes, etc.),
    which the caller turns into a denial.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    tokens = list(lexer)  # ValueError on malformed input

    segments: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in _OPERATORS:
            if current:
                segments.append(current)
            current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _check_segment(tokens: list[str], phase: str, worktree: Path) -> Decision:
    if not tokens:
        return _ALLOW

    binaries = PHASE_BINARIES.get(phase, frozenset())

    # Strip a leading `env FOO=bar` / bare assignments so `FOO=1 make x` works.
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
        idx += 1
    if idx >= len(tokens):
        return _ALLOW
    argv = tokens[idx:]
    binary = Path(argv[0]).name  # `./x.sh` and `/usr/bin/make` normalise here

    # Integrity constraint: the canned fixer for the very defect class we demo
    # lives beside the oracle. Deny by exact basename -- a directory-prefix rule
    # would wrongly deny the oracle too.
    for tok in argv:
        if Path(tok).name in config.DENIED_SCRIPTS:
            return _deny(
                "bash.denied_script",
                f"{Path(tok).name} is an existing auto-fixer for this defect class; "
                "the agent must engineer the fix, not call it.",
            )

    # `cd` is a shell builtin, not a binary, so it is checked before the binary
    # allowlist -- otherwise it denies for the wrong reason and the trace lies
    # about which rule fired.
    if binary == "cd":
        target = argv[1] if len(argv) > 1 else None
        if target and not _inside(_resolve(target, worktree), worktree):
            return _deny("bash.cd_outside_worktree", f"cd target {target!r} leaves the worktree")
        return _ALLOW

    if binary not in binaries:
        return _deny("bash.binary_not_allowed", f"`{binary}` is not allowed in phase {phase}")

    # git: subcommand allowlist. Publishing is structurally not agent-reachable.
    if binary == "git":
        sub = next((a for a in argv[1:] if not a.startswith("-")), None)
        # `git -C <path> status` -- the -C target is checked by the path pass below.
        if sub and sub in GIT_DENIED_SUBCOMMANDS:
            return _deny("bash.git_subcommand_denied", f"`git {sub}` is denied unconditionally")

    # `make` is the one binary that can spend gigabytes without saying so, via a
    # prerequisite chain. Invoking an expensive target directly is denied; being
    # pulled into one is prevented by the `-o` rewrite in `check_bash`.
    if binary == "make":
        for i, tok in enumerate(argv[1:], start=1):
            # `-o setup-cpu` *skips* that target -- it is the mitigation, not the
            # risk. Only a bare target name counts as invoking it.
            if argv[i - 1] == "-o":
                continue
            if tok in config.MAKE_DENIED_TARGETS:
                return _deny(
                    "bash.expensive_make_target",
                    f"`make {tok}` builds a venv or downloads weights; it is denied. "
                    "The defect reproduces without it.",
                )

    # pip install would be the 20 GB ROCm stampede. Tier A needs no venv at all.
    joined = " ".join(argv)
    if ("pip" in binary or "pip" in joined) and "install" in argv:
        return _deny("bash.pip_install_denied", "pip install is denied outside setup")

    # Every path-shaped argument must resolve inside the worktree. This is what
    # stops `cat ~/.ssh/id_rsa` while leaving `make benchmark-cpu-fp32` alone.
    for tok in argv[1:]:
        if not _looks_like_path(tok):
            continue
        resolved = _resolve(tok, worktree)
        if not _inside(resolved, worktree):
            return _deny("path.outside_worktree", f"{tok!r} resolves outside the worktree")

    return _ALLOW


def _check_redirects(command: str, worktree: Path) -> Decision:
    """Redirect targets must land inside the worktree.

    Done on the raw string rather than per segment because `>` binds to the
    simple command but reads more reliably as a scan for `>`-then-target.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    tokens = list(lexer)
    for i, tok in enumerate(tokens):
        if tok in (">", ">>", "<") or (tok.endswith(">") and tok[:-1].isdigit()):
            target = tokens[i + 1] if i + 1 < len(tokens) else None
            if target is None:
                return _deny("bash.parse_failure", "redirect with no target")
            if not _inside(_resolve(target, worktree), worktree):
                return _deny("bash.redirect_outside_worktree",
                             f"redirect target {target!r} leaves the worktree")
    return _ALLOW


def check_bash(command: str, phase: str, worktree: Path) -> Decision:
    if not command or not command.strip():
        return _deny("bash.parse_failure", "empty command")

    for marker in _SUBSTITUTION_MARKERS:
        if marker in command:
            return _deny(
                "bash.command_substitution",
                f"command substitution ({marker}) is denied; inline the value instead",
            )

    try:
        segments = split_segments(command)
    except ValueError as exc:
        return _deny("bash.parse_failure", f"could not parse command: {exc}")

    if not segments:
        return _deny("bash.parse_failure", "no command found")

    redirect = _check_redirects(command, worktree)
    if not redirect.allow:
        return redirect

    for tokens in segments:
        decision = _check_segment(tokens, phase, worktree)
        if not decision.allow:
            return decision

    # Force a timeout so the agent cannot choose an unbounded command, and skip
    # expensive prerequisites so an exploratory `make` cannot start a 20 GB install.
    rewritten, disclosed = rewrite_make(command)
    return Decision(
        allow=True,
        rule_id="ok.make_rewritten" if disclosed else "ok",
        message=("prerequisite chain skipped: " + " ".join(f"-o {t}" for t in
                 config.MAKE_SKIP_TARGETS)) if disclosed else "",
        updated_input={"command": rewritten, "timeout": config.BASH_TIMEOUT_MS},
    )


def rewrite_make(command: str) -> tuple[str, bool]:
    """Insert `-o <target>` skips after a leading bare `make`.

    Returns `(command, was_rewritten)`. Only rewrites a command that *starts* with
    `make`, which keeps the transformation obvious and auditable rather than
    clever. The rewritten command is emitted into the trace as visible disclosure
    of the demo shortcut.
    """
    stripped = command.strip()
    if not re.match(r"^make(\s|$)", stripped):
        return command, False
    if " -o " in stripped:                       # already skipping; leave it alone
        return command, False
    skips = " ".join(f"-o {t}" for t in config.MAKE_SKIP_TARGETS)
    return re.sub(r"^make(\s|$)", f"make {skips}\\1", stripped, count=1), True


# --- File tools --------------------------------------------------------------

_PATH_KEYS = ("file_path", "path", "notebook_path")


def check_file_tool(tool: str, tool_input: dict, worktree: Path) -> Decision:
    for key in _PATH_KEYS:
        raw = tool_input.get(key)
        if not raw:
            continue
        resolved = _resolve(str(raw), worktree)
        if not _inside(resolved, worktree):
            return _deny("path.outside_worktree", f"{raw!r} resolves outside the worktree")
        if tool in ("Write", "Edit", "NotebookEdit") and _protected(resolved, worktree):
            return _deny("path.protected", f"{raw!r} is a protected path")
    return _ALLOW


# --- The arbiter -------------------------------------------------------------


def classify(tool: str, tool_input: dict, phase: str, worktree: Path) -> Decision:
    """Pure policy. No SDK types, no I/O, no state -- so it is exhaustively testable."""
    if tool in ALWAYS_DENIED_TOOLS:
        return _deny("tool.always_denied", f"{tool} is denied in every phase")

    allowed = PHASE_TOOLS.get(phase, frozenset())
    if tool not in allowed:
        return _deny("tool.not_allowed_in_phase",
                     f"{tool} is not available in phase {phase}")

    if tool == "Bash":
        return check_bash(str(tool_input.get("command", "")), phase, worktree)
    return check_file_tool(tool, tool_input, worktree)


def phase_tool_kwargs(phase: str) -> dict[str, list[str]]:
    """The `ClaudeAgentOptions` tool fields for a phase. **Always use this.**

    The distinction here is a genuine footgun and it fails silently:

    * `tools`         -- which tools *exist* for this agent  (Layer 1)
    * `allowed_tools` -- which tools are **auto-approved without asking**

    Putting the phase allowlist in `allowed_tools` (the natural-looking mistake)
    pre-approves every call *before* `can_use_tool` is consulted, so the entire
    policy in this module is silently bypassed and `git push` runs for real. It
    is centralised here so exactly one place has to be right.
    """
    return {"tools": sorted(PHASE_TOOLS.get(phase, frozenset())), "allowed_tools": []}


@dataclass
class DenyCounter:
    """Abort a phase at N denials rather than watch an agent rediscover the policy
    one command at a time while the room waits."""
    limit: int = config.DENY_THRASH_LIMIT
    count: int = 0
    rules: list[str] = field(default_factory=list)

    def record(self, rule_id: str) -> bool:
        self.count += 1
        self.rules.append(rule_id)
        return self.count >= self.limit

    @property
    def thrashing(self) -> bool:
        return self.count >= self.limit


def make_can_use_tool(
    phase: str,
    worktree: Path,
    on_decision: Callable[[str, dict, Decision], Any] | None = None,
    counter: DenyCounter | None = None,
):
    """Build the `can_use_tool` callback for one phase.

    `on_decision` is how `tool.denied` events (with their `rule_id`) reach the
    trace -- a live "blocked N unsafe commands" counter is a genuinely good demo
    beat, and it comes free from wiring this up.
    """
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

    counter = counter if counter is not None else DenyCounter()

    async def can_use_tool(tool_name: str, tool_input: dict, context) -> Any:
        decision = classify(tool_name, tool_input, phase, worktree)

        if on_decision is not None:
            await _maybe_await(on_decision(tool_name, tool_input, decision))

        if decision.allow:
            return PermissionResultAllow(updated_input=decision.updated_input)

        if counter.record(decision.rule_id):
            return PermissionResultDeny(
                message=(f"{decision.message}\n\nPolicy thrash: {counter.count} denied tool "
                         f"calls in this phase. Stopping."),
                interrupt=True,          # ends the phase; surfaced as stop_reason
            )
        return PermissionResultDeny(message=f"[{decision.rule_id}] {decision.message}")

    return can_use_tool


# --- Layer 3: PostToolUse tree snapshot --------------------------------------


def make_tree_snapshot_hook(
    worktree: Path,
    on_snapshot: Callable[[list[str]], Any] | None = None,
):
    """Snapshot `git status --porcelain` after every Edit/Write.

    This is observability, not enforcement: it means the trace shows *exactly*
    which tool call first dirtied the tree. When a patch turns out wrong, that is
    the difference between reading a diff and reading a story.
    """
    import asyncio

    async def hook(input_data: dict, tool_use_id: str | None, context: Any) -> dict:
        proc = await asyncio.create_subprocess_exec(
            "git", "status", "--porcelain",
            cwd=str(worktree),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        changed = [ln for ln in out.decode(errors="replace").splitlines() if ln.strip()]
        if on_snapshot is not None:
            await _maybe_await(on_snapshot(changed))
        return {}   # never block; can_use_tool is the arbiter

    return hook


def build_hooks(worktree: Path, on_snapshot: Callable[[list[str]], Any] | None = None) -> dict:
    from claude_agent_sdk import HookMatcher

    return {
        "PostToolUse": [
            HookMatcher(
                matcher="Edit|Write|NotebookEdit",
                hooks=[make_tree_snapshot_hook(worktree, on_snapshot)],
            )
        ]
    }


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value
