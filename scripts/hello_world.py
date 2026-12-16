#!/usr/bin/env python
"""M0 smoke test: prove the SDK, the CLI, and our model ids all actually work.

Run:  .venv/bin/python scripts/hello_world.py

This exists because a `query()` that fails at 03:00 the night before the demo
should fail *here*, cheaply, with a readable error -- not inside the pipeline.
"""

import sys
from pathlib import Path

import anyio

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config  # noqa: E402
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query


async def main() -> None:
    opts = ClaudeAgentOptions(
        model=config.MODEL_SONNET,
        allowed_tools=[],          # no tools: this is a liveness check, not a task
        max_turns=1,
        system_prompt="Answer in exactly one short sentence.",
    )

    said = False
    async for msg in query(prompt="Say hello and name the model you are.", options=opts):
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock):
                    print(f"  agent: {block.text.strip()}")
                    said = True
        elif isinstance(msg, ResultMessage):
            print(f"  cost:  ${msg.total_cost_usd or 0:.6f}")
            print(f"  turns: {msg.num_turns}")
            print(f"  sid:   {msg.session_id}")

    print("\nOK   hello-world query() returned" if said else "\nFAIL no text returned")
    raise SystemExit(0 if said else 1)


if __name__ == "__main__":
    anyio.run(main)
