"""One git worktree per run, plus the disk preflight that decides whether we may
create one at all.

Why a worktree rather than working in the checkout:

* **Honest reproduction.** A fresh worktree has no `venv_*` directories, so the
  exit-127 defect we demo reproduces for the real reason, not a staged one.
* **No pollution.** The agent cannot dirty the working copy you are demoing from.
* **Free diff and rollback.** The branch is already isolated; discarding is
  `git worktree remove`.

Measured cost: tracked content is ~1.1 G. `.git` (3.8 G) is *shared*, not copied,
and venvs are gitignored and absent -- so a worktree is ~1.1 G, not 4.9 G.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import config


class PreflightError(RuntimeError):
    """Raised when the box is not in a fit state to start a run."""


@dataclass(frozen=True)
class Worktree:
    run_id: str
    path: Path
    branch: str
    head: str      # commit sha the worktree was cut from


async def _git(*args: str, cwd: Path | None = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd or config.SDK_REPO),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


# --- Preflight ---------------------------------------------------------------


def free_bytes(path: Path | None = None) -> int:
    return shutil.disk_usage(path or config.DATA_DIR).free


async def repo_head() -> str:
    code, out, err = await _git("rev-parse", "HEAD")
    if code != 0:
        raise PreflightError(f"git rev-parse failed: {err.strip()}")
    return out.strip()


async def repo_is_clean() -> bool:
    code, out, _ = await _git("status", "--porcelain")
    return code == 0 and not out.strip()


async def can_push_upstream() -> bool:
    """Does this account actually have write access to the upstream repo?

    Asked of the API rather than assumed, so the readiness panel tells the truth
    on the day. Currently false: `permissions.push` is false for this account and
    `git push --dry-run` returns 403.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "api", f"repos/{config.UPSTREAM_SLUG}", "--jq", ".permissions.push",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        return out.decode().strip().lower() == "true"
    except (asyncio.TimeoutError, OSError, FileNotFoundError):
        return False


async def preflight() -> dict:
    """Collect the readiness facts the UI panel renders as green/red dots.

    Raises `PreflightError` only for the two conditions that make a run
    pointless: not enough disk, or a missing target repo. Everything else is
    reported as a boolean so the operator can decide.
    """
    if not config.SDK_REPO.exists():
        raise PreflightError(f"target repo missing: {config.SDK_REPO}")

    free = free_bytes()
    if free < config.MIN_FREE_BYTES:
        raise PreflightError(
            f"only {free / 1024**3:.1f} GiB free; "
            f"need {config.MIN_FREE_BYTES / 1024**3:.0f} GiB to create a worktree"
        )

    code, remotes, _ = await _git("remote")
    remote_names = remotes.split()

    return {
        "free_gib": round(free / 1024**3, 1),
        "disk_ok": True,
        "repo": str(config.SDK_REPO),
        "repo_clean": await repo_is_clean(),
        "repo_head": await repo_head(),
        "publish_branch": config.PUBLISH_BRANCH,
        "remotes": remote_names,
        "can_push": await can_push_upstream(),
        "audit_script": (config.SDK_REPO / config.AUDIT_SCRIPT).exists(),
    }


# --- Create / remove ---------------------------------------------------------


async def create(run_id: str, base: str = "HEAD") -> Worktree:
    """Cut a fresh worktree + branch for `run_id`.

    Idempotent-ish: if a stale worktree for this run_id exists (previous crash),
    it is removed first rather than failing the run.
    """
    path = config.WORKTREE_ROOT / run_id
    branch = f"praj/{run_id}"
    config.WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)

    if path.exists():
        await remove(run_id)

    head = await repo_head() if base == "HEAD" else base
    code, _, err = await _git("worktree", "add", "-b", branch, str(path), head)
    if code != 0:
        raise PreflightError(f"git worktree add failed: {err.strip()}")

    return Worktree(run_id=run_id, path=path, branch=branch, head=head)


async def remove(run_id: str, delete_branch: bool = True) -> None:
    """Tear a worktree down. Best-effort: called on terminal states and on the
    error path, where raising would mask the original failure."""
    path = config.WORKTREE_ROOT / run_id
    branch = f"praj/{run_id}"

    await _git("worktree", "remove", "--force", str(path))
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    await _git("worktree", "prune")
    if delete_branch:
        await _git("branch", "-D", branch)


async def list_worktrees() -> list[str]:
    _, out, _ = await _git("worktree", "list", "--porcelain")
    return [ln.split(" ", 1)[1] for ln in out.splitlines() if ln.startswith("worktree ")]
