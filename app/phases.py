"""M4 -- the phase runner: one function every agent phase goes through.

`run_phase()` owns message→event mapping, JSON extraction, cost accounting and
the `phases` row, so no individual phase has to get any of that right.

Three decisions here are load-bearing:

* **Tools come from `safety.phase_tool_kwargs()`, never hand-written.** `tools`
  is availability; `allowed_tools` is auto-approve. Passing a phase allowlist as
  `allowed_tools` silently bypasses `can_use_tool` entirely.
* **JSON is parsed last-fence-wins, with one repair call.** Agents narrate, then
  emit; the last fenced block is the answer. `raw_tail` is stored either way, so
  a parse failure is debuggable rather than mysterious.
* **A parse failure degrades, it does not kill the run.** It becomes
  `INSUFFICIENT_INFO`, which is an honest verdict, not a stack trace on stage.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from . import config, db, events, safety

_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)\n?```", re.DOTALL)


@dataclass
class PhaseResult:
    key: str
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    raw_tail: str = ""
    cost_usd: float = 0.0
    num_turns: int = 0
    session_id: str | None = None
    stop_reason: str | None = None
    denials: list[str] = field(default_factory=list)
    tool_uses: list[dict] = field(default_factory=list)

    def oracle_invocations(self) -> int:
        """"Attempts" are counted from oracle calls in the event stream rather than
        tracked in a table -- deleting a whole class of state."""
        return sum(
            1 for t in self.tool_uses
            if t["name"] == "Bash" and config.AUDIT_SCRIPT in str(t["input"].get("command", ""))
        )


def extract_json(text: str) -> dict | None:
    """Last-fence-wins. Falls back to the last bare {...} object in the text."""
    for block in reversed(_FENCE.findall(text or "")):
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    # No fence: try the outermost braces. Cheap, and rescues a well-behaved model
    # that simply forgot the fence.
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


async def repair_json(text: str, schema_hint: str) -> dict | None:
    """One tool-less haiku call to reshape malformed output. Cheap insurance; if it
    also fails we degrade rather than retry forever."""
    prompt = (
        "Below is a model's output that should have contained a single fenced JSON "
        f"object matching:\n{schema_hint}\n\n"
        "Return ONLY a fenced ```json block with the corrected object. Invent nothing; "
        "if a field is genuinely absent use null.\n\n"
        f"--- OUTPUT ---\n{text[-6000:]}"
    )
    opts = ClaudeAgentOptions(model=config.MODEL_HAIKU, tools=[], allowed_tools=[], max_turns=1)
    collected = ""
    try:
        async for msg in query(prompt=prompt, options=opts):
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, TextBlock):
                        collected += b.text
    except Exception:
        return None
    return extract_json(collected)


async def run_phase(
    run_id: str,
    key: str,
    prompt: str,
    *,
    model: str,
    worktree: Path,
    max_turns: int,
    effort: str | None = None,
    max_budget_usd: float | None = None,
    schema_hint: str = "",
    system_prompt: str | None = None,
    stream_deltas: bool = True,
) -> PhaseResult:
    """Run one agent phase end to end, emitting the trace as it goes."""
    phase_id = await db.start_phase(run_id, key, model=model)
    await events.emit(run_id, events.PHASE_START,
                      {"model": model, "max_turns": max_turns, "effort": effort}, phase=key)

    result = PhaseResult(key=key, ok=False)
    counter = safety.DenyCounter()
    collected_text: list[str] = []

    async def on_decision(tool: str, tool_input: dict, decision: safety.Decision) -> None:
        if decision.allow:
            return
        result.denials.append(decision.rule_id)
        await events.emit(run_id, events.TOOL_DENIED, {
            "tool": tool,
            "rule_id": decision.rule_id,
            "message": decision.message,
            "command": str(tool_input.get("command") or tool_input.get("file_path") or "")[:300],
            "blocked_total": len(result.denials),
        }, phase=key)

    async def on_snapshot(changed: list[str]) -> None:
        await events.emit(run_id, "tree.snapshot", {"changed": changed[:40],
                                                    "count": len(changed)}, phase=key)

    opts = ClaudeAgentOptions(
        model=model,
        cwd=str(worktree),
        # `setting_sources=["project"]` loads the SDK's own CLAUDE.md, so patches
        # follow house comment style for free.
        setting_sources=["project"],
        permission_mode="default",
        max_turns=max_turns,
        include_partial_messages=stream_deltas,
        can_use_tool=safety.make_can_use_tool(key, worktree, on_decision, counter),
        hooks=safety.build_hooks(worktree, on_snapshot),
        **safety.phase_tool_kwargs(key),
    )
    if effort:
        opts.effort = effort
    if max_budget_usd:
        opts.max_budget_usd = max_budget_usd
    if system_prompt:
        opts.system_prompt = system_prompt

    try:
        async for msg in query(prompt=prompt, options=opts):
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        collected_text.append(block.text)
                        await events.emit(run_id, events.AGENT_TEXT,
                                          {"text": block.text}, phase=key)
                    elif isinstance(block, ThinkingBlock) and block.thinking.strip():
                        await events.emit(run_id, events.AGENT_THINKING,
                                          {"text": block.thinking[:2000]}, phase=key)
                    elif isinstance(block, ToolUseBlock):
                        result.tool_uses.append({"name": block.name, "input": block.input})
                        await events.emit(run_id, events.TOOL_USE, {
                            "tool": block.name,
                            "input": _clip_input(block.input),
                            "id": block.id,
                        }, phase=key)

            elif isinstance(msg, UserMessage):
                for block in (msg.content if isinstance(msg.content, list) else []):
                    if isinstance(block, ToolResultBlock):
                        text, clipped = events.clip(_as_text(block.content))
                        await events.emit(run_id, events.TOOL_RESULT, {
                            "text": text,
                            "clipped": clipped,
                            "is_error": bool(block.is_error),
                            "id": block.tool_use_id,
                        }, phase=key)

            elif isinstance(msg, StreamEvent):
                # Live typing only. Never persisted: refreshers see finished blocks
                # and the events table stays ~20x smaller.
                delta = _delta_text(msg.event)
                if delta:
                    await events.emit(run_id, events.AGENT_DELTA, {"text": delta},
                                      phase=key, persist=False)

            elif isinstance(msg, ResultMessage):
                result.cost_usd = msg.total_cost_usd or 0.0
                result.num_turns = msg.num_turns or 0
                result.session_id = msg.session_id
                result.stop_reason = msg.stop_reason or msg.subtype
                await events.emit(run_id, events.COST, {
                    "phase": key,
                    "cost_usd": result.cost_usd,
                    "turns": result.num_turns,
                    "duration_ms": msg.duration_ms,
                }, phase=key)

    except Exception as exc:
        # Do NOT discard what the agent already said. Hitting `max_turns` raises,
        # and an agent that emitted its JSON on the second-to-last turn has done
        # the work -- throwing that away turns a good run into INSUFFICIENT_INFO
        # for a purely mechanical reason. Salvage first, then report.
        result.stop_reason = f"error: {type(exc).__name__}"
        result.text = "\n".join(collected_text)
        result.raw_tail = result.text[-4000:]
        result.data = extract_json(result.text) or {}
        result.ok = bool(result.data)
        await db.end_phase(phase_id, "ok" if result.ok else "failed",
                           cost_usd=result.cost_usd,
                           num_turns=result.num_turns, session_id=result.session_id,
                           stop_reason=result.stop_reason,
                           result_json=json.dumps(result.data) if result.data else None,
                           raw_tail=result.raw_tail)
        await events.emit(run_id, events.PHASE_END, {
            "status": "ok" if result.ok else "failed",
            "salvaged": result.ok,
            "error": str(exc)[:300],
            "stop_reason": result.stop_reason,
        }, phase=key)
        return result

    if counter.thrashing:
        result.stop_reason = "policy_thrash"

    result.text = "\n".join(collected_text)
    result.raw_tail = result.text[-4000:]

    parsed = extract_json(result.text)
    if parsed is None and schema_hint:
        parsed = await repair_json(result.text, schema_hint)
        if parsed is not None:
            await events.emit(run_id, "json.repaired", {"phase": key}, phase=key)

    result.data = parsed or {}
    result.ok = parsed is not None

    await db.end_phase(
        phase_id,
        "ok" if result.ok else "failed",
        cost_usd=result.cost_usd,
        num_turns=result.num_turns,
        session_id=result.session_id,
        stop_reason=result.stop_reason,
        result_json=json.dumps(result.data) if result.data else None,
        raw_tail=result.raw_tail,
    )
    await events.emit(run_id, events.PHASE_END, {
        "status": "ok" if result.ok else "failed",
        "cost_usd": result.cost_usd,
        "turns": result.num_turns,
        "stop_reason": result.stop_reason,
        "blocked": len(result.denials),
    }, phase=key)
    return result


# --- helpers -----------------------------------------------------------------


def _as_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content or "")


def _clip_input(tool_input: dict) -> dict:
    out = {}
    for k, v in (tool_input or {}).items():
        s = str(v)
        out[k] = s if len(s) <= 400 else s[:400] + "…"
    return out


def _delta_text(event: Any) -> str:
    """Pull the text out of a raw streaming event, tolerating shape changes."""
    if not isinstance(event, dict):
        return ""
    if event.get("type") == "content_block_delta":
        delta = event.get("delta") or {}
        return delta.get("text") or delta.get("thinking") or ""
    return ""
