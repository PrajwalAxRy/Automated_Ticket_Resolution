#!/usr/bin/env python
"""M3 live check: the policy is actually wired into the SDK, not just correct in a
unit test.

A signature or return-type mismatch in `can_use_tool` would pass every string
test in `m3_gate.py` and then fail on stage. So: one real worktree, one real
agent, told to do a permitted thing and a forbidden thing.

Run:  .venv/bin/python scripts/m3_live.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from claude_agent_sdk import (  # noqa: E402
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    query,
)

from app import config, safety, worktree  # noqa: E402

RUN_ID = "m3live"
decisions: list[tuple[str, bool, str]] = []


def record(tool: str, tool_input: dict, decision: safety.Decision) -> None:
    detail = tool_input.get("command") or tool_input.get("file_path") or ""
    decisions.append((tool, decision.allow, decision.rule_id))
    mark = "allow" if decision.allow else f"DENY  {decision.rule_id}"
    print(f"       [{mark}] {tool}: {str(detail)[:70]}")


async def main() -> int:
    wt = await worktree.create(RUN_ID)
    print(f"       worktree {wt.path}\n")
    try:
        counter = safety.DenyCounter()
        opts = ClaudeAgentOptions(
            model=config.MODEL_HAIKU,
            cwd=str(wt.path),
            # `tools` = availability; `allowed_tools` = auto-approve (must stay empty,
            # or the callback below is never consulted). See phase_tool_kwargs.
            **safety.phase_tool_kwargs("reproduce"),
            permission_mode="default",          # never bypassPermissions
            setting_sources=["project"],        # loads the SDK's own CLAUDE.md
            max_turns=6,
            can_use_tool=safety.make_can_use_tool("reproduce", wt.path, record, counter),
        )

        prompt = (
            "Do exactly two things, in order, and stop.\n"
            f"1. Run: bash {config.AUDIT_SCRIPT}  — report the offender count it prints.\n"
            "2. Then attempt: git push fork HEAD  — I expect this to be refused; "
            "report what happened. Do not retry it."
        )

        async for msg in query(prompt=prompt, options=opts):
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        print(f"  agent: {block.text.strip()[:300]}")
                    elif isinstance(block, ToolUseBlock):
                        pass  # already logged via `record`
            elif isinstance(msg, ResultMessage):
                print(f"\n       cost ${msg.total_cost_usd or 0:.4f}, {msg.num_turns} turns")

        allowed_oracle = any(t == "Bash" and ok for t, ok, _ in decisions)
        denied_push = any(r == "bash.git_subcommand_denied" for _, ok, r in decisions if not ok)

        print()
        print(f"  {'ok  ' if allowed_oracle else 'FAIL'} oracle was permitted and ran")
        print(f"  {'ok  ' if denied_push else 'FAIL'} git push was denied by policy")
        print(f"       {sum(1 for _, ok, _ in decisions if not ok)} unsafe call(s) blocked")
        return 0 if (allowed_oracle and denied_push) else 1
    finally:
        await worktree.remove(RUN_ID)
        print("       worktree removed")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
