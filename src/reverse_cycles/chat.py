"""The foreground chat dispatches every role, including the lead analyst, to a native subagent."""

import asyncio

from ida_mcp_extended.tools.contracts.forms import form
from ida_mcp_extended.tools.registry import Tool

from .codex import EFFORT, MODEL, instructions
from .embedded import Cycles


_ROOT = "chat/root"
_CHILD_PROMPT = ("Call reverse_cycles.work_context() and complete one turn of the assigned task. "
                 "Return only the handoff status or the obstacle. Do not start other agents.")


class ChatCycles(Cycles):
    """Use the same queue, role tools and turn tickets as the standalone host."""

    chat_mode = True
    context_tool = Tool(
        "work_context",
        "Start here. The main chat creates or resumes the indicated child, waits, then calls again. "
        "The lead analyst is also a child. Only children fetch tasks and record decisions. "
        "Only the main chat may resume paused work or raise a lead question on a paused or ready function.",
        form(optional={"resume": {"const": True}, "question": {"type": "string", "minLength": 1},
                       "target": {"type": "string", "description": "Function RVA for a lead question."}}),
    )

    def __init__(self, broker, work_db):
        super().__init__(broker, work_db)
        self.tools[self.context_tool.name] = self.context_tool
        self.chat_lock = asyncio.Lock()
        self.participant = None

    @staticmethod
    def caller(meta):
        # Codex sends these on tools/call, including when a native child resumes.
        return getattr(meta, "sessionId", None), getattr(meta, "threadId", None)

    def check_turn(self, caller, ticket, name):
        if not ticket or ticket != self.ticket:
            raise ValueError("Fetch the current assignment with work_context first.")
        if caller != self.participant:
            raise ValueError("The active turn belongs to a different participant.")
        if name not in self.available():
            raise ValueError(f"{name} is unavailable during this phase.")

    async def context(self, caller, *, resume=False, question=None, target=None):
        root, thread = caller
        if not all(isinstance(value, str) and value for value in caller):
            raise ValueError("Open work_context from a Codex chat with sessionId and threadId.")
        main = root == thread
        if (resume and question is not None) or (target is not None and question is None):
            raise ValueError("Use resume alone, or question with an optional target.")
        if not self.work.job():
            raise ValueError("The Cycles job has not started yet.")
        owner = self.work.thread(_ROOT)
        if owner is None and main:
            self.work.remember_thread(_ROOT, root)
        elif owner != root:
            raise ValueError("Open the assignment in its original orchestrator chat.")

        if self.incident:
            if not main:
                return {"phase": "interrupted"}
            return await self.next_turn()
        if resume or question is not None:
            if not main:
                raise ValueError("Only the orchestrator can resume or reopen work.")
            if resume:
                await self.resume()
            else:
                await self.request_lead(question, target=target)

        status = self.status()
        phase = status["phase"]
        if phase in ("ready", "blocked", "unavailable"):
            if not main:
                raise ValueError("Return control to the orchestrator.")
            return status

        actor = status["actor"]
        key = "chat/" + actor
        previous = self.work.thread(key)
        if main:
            name = self.work.series.prefix + actor.replace("/", "_").replace("-", "_")
            return {**status, "action": "continue" if previous else "spawn",
                    "agent": "/root/" + name if previous else name,
                    **({"model": MODEL} if MODEL else {}), "effort": EFFORT,
                    "fork_turns": "none", "message": _CHILD_PROMPT}
        if previous is not None and previous != thread:
            raise ValueError("Resume the original participant for this assignment.")

        initial = {"instructions": instructions(phase)} if previous is None else {}
        self.participant = None
        turn = await self.next_turn()
        if previous is None:
            self.work.remember_thread(key, thread)
        self.participant = caller
        return {"action": "work", **initial, "task": turn["task"]}
