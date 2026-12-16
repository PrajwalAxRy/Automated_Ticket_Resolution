"""Deterministic environment fingerprint, and the divergence join.

This module contains **no agent calls**. That is the entire point.

Divergence is a *computed join* between two structured lists -- `ticket_claims`,
extracted at intake before any evidence exists, and the fingerprint, collected by
running real binaries. It is not a model asked to "notice discrepancies". So it
always renders, costs nothing, and cannot be hallucinated.

This box is **gfx1150 (PNR)**; the reference tickets were filed against **gfx1151
(GPK)**. A real, honest divergence therefore appears on screen in every run.
"""

from __future__ import annotations

import asyncio
import platform
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from . import config


async def _run(*cmd: str, timeout: float = 10.0) -> str:
    """Best-effort capture. A missing tool is a `None` field, never an exception --
    the fingerprint must render even on a box with no GPU."""
    if shutil.which(cmd[0]) is None:
        return ""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return out.decode(errors="replace")
    except (asyncio.TimeoutError, OSError):
        return ""


#: gfx target -> the board name people actually say out loud in tickets.
GFX_BOARDS = {
    "gfx1150": "PNR",       # Phoenix-next / Strix, this box
    "gfx1151": "GPK",       # Strix Halo, what the reference tickets were filed on
    "gfx1100": "Navi31",
    "gfx1101": "Navi32",
    "gfx1102": "Navi33",
    "gfx942": "MI300X",
    "gfx90a": "MI250X",
}


async def collect(worktree: Path | None = None) -> dict[str, Any]:
    """Collect the fingerprint. Pure observation, ~1-3 s, no agent."""
    arch_out = await _run("rocm_agent_enumerator")
    arches = [a for a in (arch_out or "").split() if a.startswith("gfx")]
    gpu_arch = next((a for a in arches if a != "gfx000"), None)

    rocm_version = None
    version_file = Path("/opt/rocm/.info/version")
    if version_file.exists():
        rocm_version = version_file.read_text().strip()

    marketing = None
    rocminfo_out = await _run("rocminfo")
    if rocminfo_out:
        for line in rocminfo_out.splitlines():
            if "Marketing Name" in line and "Eng Sample" not in line:
                marketing = line.split(":", 1)[1].strip() or None
                break

    migraphx = await _run("migraphx-driver", "--version")
    mg_version = None
    if migraphx:
        match = re.search(r"(\d+\.\d+\.\d+)", migraphx)
        mg_version = match.group(1) if match else migraphx.strip().splitlines()[0][:60]

    fp: dict[str, Any] = {
        "gpu_arch": gpu_arch,
        "gpu_arches_all": arches,
        "board": GFX_BOARDS.get(gpu_arch or "", None),
        "gpu_marketing_name": marketing,
        "rocm_version": rocm_version,
        "migraphx_version": mg_version,
        "python_version": platform.python_version(),
        "python_exe": sys.executable,
        "os": f"{platform.system()} {platform.release()}",
        "hostname": platform.node(),
        "has_migraphx_driver": shutil.which("migraphx-driver") is not None,
        "free_gib": round(shutil.disk_usage(config.DATA_DIR).free / 1024**3, 1),
    }

    if worktree is not None:
        # Venvs are gitignored and absent in a fresh worktree. Recording that is
        # what makes the exit-127 reproduction honest rather than staged.
        fp["venvs_present"] = sorted(p.name for p in worktree.glob("venv_*"))
        fp["worktree"] = str(worktree)

    return fp


# --- The computed join -------------------------------------------------------

#: ticket_claims field -> fingerprint field. Intake is instructed to use these
#: exact names, which is what makes the join a lookup rather than a judgement.
CLAIM_TO_FIELD = {
    "gpu_arch": "gpu_arch",
    "board": "board",
    "rocm_version": "rocm_version",
    "migraphx_version": "migraphx_version",
    "python_version": "python_version",
    "os": "os",
}


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _compatible(claimed: str, observed: str) -> bool:
    """Loose match: a ticket saying "ROCm 7.2" against an observed "7.2.3" is not a
    divergence, it is a less precise way of saying the same thing."""
    c, o = _norm(claimed), _norm(observed)
    if not c or not o:
        return False
    return c == o or o.startswith(c) or c.startswith(o)


def diverge(ticket_claims: list[dict], fp: dict) -> list[dict]:
    """Join claims against observations. Returns one row per contradiction.

    Each claim is `{"field": ..., "value": ..., "quote": ...}` where `quote` is the
    ticket text it came from -- so the UI can show *why* we believe the ticket
    said it, not just that it did.
    """
    findings: list[dict] = []
    for claim in ticket_claims or []:
        if not isinstance(claim, dict):
            continue
        field = str(claim.get("field") or "").strip()
        claimed = claim.get("value")
        key = CLAIM_TO_FIELD.get(field)
        if key is None or claimed in (None, ""):
            continue
        observed = fp.get(key)
        if observed in (None, ""):
            continue
        if not _compatible(claimed, observed):
            findings.append({
                "field": field,
                "claimed": claimed,
                "observed": observed,
                "quote": claim.get("quote"),
                "source": "ticket",
                "impact": _impact(field),
            })
    return findings


def _impact(field: str) -> str:
    if field in ("gpu_arch", "board"):
        return ("The ticket was filed against different silicon. Anything "
                "architecture-specific in it may not apply here.")
    if field in ("rocm_version", "migraphx_version"):
        return "Toolchain version differs; behaviour may legitimately differ too."
    return "Environment differs from what the ticket assumes."
