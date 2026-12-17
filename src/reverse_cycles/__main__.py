"""Launch or continue one Reverse Cycles job on a working IDB."""

import argparse
import asyncio
from contextlib import nullcontext
from pathlib import Path
import socket
import sys

import uvicorn

from ida_mcp_extended.broker.openings import Broker
from ida_mcp_extended.transport.server import single_broker, create_app
from .chat import ChatCycles
from .codex import dispatch
from .embedded import Cycles
from .series import Plan
from .work import encode


async def run(workspace: Path, *, idb=None, rva=None, plan=None, goal=None, turns=None, chat=False, port=None,
              chat_factory=ChatCycles, on_ready=None):
    workspace = workspace.resolve()
    if chat and turns is not None:
        raise ValueError("In chat mode the lead controls the number of turns")
    if port is not None and (not chat or not 1 <= port <= 65535):
        raise ValueError("--port requires --chat and a port in 1..65535")
    if turns is not None and turns < 1:
        raise ValueError("The number of requested turns must be positive")
    if any(v is not None for v in (idb, rva, plan, goal)) and not (idb and goal and bool(rva) != bool(plan)):
        raise ValueError("Supply --idb, --goal and either --rva or --plan when starting a job")
    selection = Plan.load(plan) if plan is not None else None
    if not idb and not (workspace / "work.db").is_file():
        raise ValueError("No work.db to resume. Supply --idb, --goal and either --rva or --plan")

    broker = Broker(workspace)
    coordinator = chat_factory if chat else Cycles
    cycles = coordinator(broker, workspace / "work.db")
    app = create_app(broker, cycles=cycles)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", (port or 8765) if chat else 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", loop="asyncio"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            # A reconnecting chat must not acquire a turn while the host is checking the IDB.
            async with cycles.chat_lock if chat else nullcontext():
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Extended failed to start")
                    await asyncio.sleep(0.025)
                if idb:
                    await cycles.start(idb=idb, target=rva, goal=goal, plan=selection)
                elif not cycles.work.job():
                    raise ValueError("This work.db has no active or completed assignment")
                if on_ready:
                    await on_ready(cycles)
            if chat:
                print(f"Reverse Cycles http://127.0.0.1:{port}/mcp", file=sys.stderr, flush=True)
                await serving
                return None
            return await dispatch(cycles, port, cwd=Path.cwd(), turns=turns)
        finally:
            server.should_exit = True
            await serving


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True, help="Directory for this job and its broker")
    parser.add_argument("--idb", type=Path, help="Working IDB to edit and save")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--rva", help="Hexadecimal RVA of the initial function")
    selection.add_argument("--plan", type=Path, help="JSON file with count, ordered candidates and optional excluded RVAs")
    parser.add_argument("--goal", help="Initial assignment")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--turns", type=int, help="Pause after this many model turns")
    mode.add_argument("--chat", action="store_true", help="Serve the orchestrator chat and its native subagents")
    parser.add_argument("--port", type=int, help="Chat MCP loopback port (default 8765)")
    args = parser.parse_args()
    with single_broker():
        status = asyncio.run(run(**vars(args)))
    if status is None:
        return 0
    sys.stdout.buffer.write((encode(status) + "\n").encode("utf-8"))
    return 1 if status["phase"] in ("interrupted", "blocked", "unavailable") else 0


if __name__ == "__main__":
    raise SystemExit(main())
