"""Run one Cycles coordinator inside Extended, using the existing broker and IDB owner."""
from pathlib import Path
import asyncio
import time
import secrets

from starlette.datastructures import Headers
from starlette.responses import Response

from ida_mcp_extended.journal.requests import JournalError, RequestTrace
from ida_mcp_extended.outcome import Outcome, error, ok
from ida_mcp_extended.tools.catalog import EDITORS, READ_TOOLS, TOOLS
from ida_mcp_extended.tools.contracts.database import batch_steps
from ida_mcp_extended.tools.contracts.forms import form
from ida_mcp_extended.tools.registry import PRIVATE_BATCH, PRIVATE_SNAPSHOT, Tool
from ida_mcp_extended.transport.connection import CommandNotSent, WorkerDisconnected
from ida_mcp_extended.transport.results import PagedResult, ResultRows, decode_page_block, materialize_rows

from . import Pilot, READS
from .comparison import compare, find_new_uses
from .work import Work, required


def _role_read(tool):
    """Reuse the Extended form and rendering. The coordinator supplies the opening."""
    schema = tool.schema
    for case in (schema, *schema.get("oneOf", ())):
        case["properties"].pop("session", None)
        if "session" in case["required"]:
            case["required"].remove("session")
    return Tool(tool.name, tool.description, schema, paged=tool.paged,
                page_text=tool.page_text, page_result=tool.page_result)


_TEXT = {"type": "string", "minLength": 1}
_APPLY = Tool(
    "cycle_apply",
    "Apply ordered steps with one reason for the batch. Use the argument forms in your initial instructions. "
    "Do not include session or reason inside a step. Validation precedes execution. On failure check earlier "
    "changes and the failed step. Consecutive comments on one function use pre-edit line numbers.",
    form(reason=_TEXT, steps=batch_steps(EDITORS)),
    paged=True,
)
_CONTROLS = (
    _APPLY,
    Tool("work_log", "Read previous decisions for this body.", form()),
    Tool("cycle_record", "Record the current analysis and end this turn. Fix invalid arguments before reporting "
         "an obstacle. blocked sends the problem to a lead analyst for review.", form(
        outcome={"enum": ["continue", "request_dependency", "request_lead", "propose_complete", "blocked"]},
        description=_TEXT, optional={"question": _TEXT, "dependency": form(
            rva=_TEXT, site=_TEXT, question=_TEXT, on_return=_TEXT)})),
    Tool("lead_record", "Return the decision to the analyst. Use outcome=blocked only for a confirmed "
         "obstacle. Explain what you checked and what is needed to continue.",
         form(decision=_TEXT, optional={"outcome": {"enum": ["continue", "blocked"], "default": "continue"}})),
    Tool("audit_observation", "Record independent observations before reading the analysis. Continue review now. "
         "Only audit_record ends the turn.",
         form(observation=_TEXT)),
    Tool("audit_record", "Record one verdict for this function and all joint members, if any. "
         "Use needs_work with locations for confirmed gaps. Explain any dismissed checks in your conclusion.", form(
        verdict={"enum": ["ready", "needs_work", "unavailable"]}, conclusion=_TEXT,
        optional={"findings": {"type": "array", "items": form(location=_TEXT, problem=_TEXT)}})),
)
_PHASE_TOOLS = {
    "analyst": (_APPLY.name, "cycle_record", "work_log"),
    "lead": (_APPLY.name, "lead_record", "work_log"),
    "observe": ("audit_observation", "audit_record"),
    "review": ("audit_record", "work_log"),
}


def _full_result(tool, value):
    if not isinstance(value, PagedResult):
        return value
    rows = decode_page_block(value.data)
    return tool.page_result(rows) if tool.page_result else {"rows": rows}


class _SnapshotError(RuntimeError):
    """Keep the saved scope and leave the auditor's turn open."""


class Cycles(Pilot):
    """The host starts turns. Only its current ticket can bind an MCP session to a turn."""

    edit = _APPLY
    chat_mode = False

    def __init__(self, broker, work_db: Path):
        super().__init__(Work(work_db), None)
        self.broker = broker
        self.tools = {tool.name: _role_read(tool) for tool in READ_TOOLS}
        self.tools.update((tool.name, tool) for tool in _CONTROLS)

    def available(self):
        return [*sorted(READS), *_PHASE_TOOLS[self.work.current()["phase"]]]

    def wrap(self, endpoint):
        return _TurnEndpoint(endpoint, self)

    async def _rpc(self, name, /, **args):
        """Coordinator-owned reads and lifecycle calls go directly to the same owner queue."""
        if name not in READS and name not in ("database_open", "database_close", PRIVATE_SNAPSHOT):
            raise ValueError("Use the assigned MCP session for edits.")
        tool = TOOLS.get(name)
        journal = self.broker.journal
        key = secrets.token_hex(24)
        if not await journal.run(journal.begin, key, name, None, time.time_ns()):
            raise RuntimeError("Duplicate coordinator request")
        trace = RequestTrace(journal, key)
        try:
            outcome = await self.broker.call(args.pop("session", None), name, args, key, trace=trace,
                                             paged=tool is not None and tool.paged)
        except Exception as exc:
            await trace.finish_broker(error("broker_failed", str(exc)), None)
            raise
        await trace.finish_broker(outcome, "finished")
        if outcome.status == "ok" and tool is not None:
            outcome = ok(_full_result(tool, outcome.result))
        return {"occurrence_id": key, **outcome.wire()}

    async def _read_scope(self, row, *, include_body=False, audit=False):
        target = row["rva"]
        reply = await self._rpc(PRIVATE_SNAPSHOT, session=self.session, function={"rva": target},
                                include_body=include_body, audit=audit)
        if reply["status"] != "ok":
            raise _SnapshotError(f"{target}: {reply['error']['message']} ({reply['occurrence_id']})")
        scope = reply["result"]
        if scope["entry"] != int(target, 16) or not scope["chunks"]:
            raise _SnapshotError(f"Unconfirmed function boundaries at {target}")
        return reply

    async def _snapshot(self, row):
        return (await self._read_scope(row))["result"]

    async def _turn_body(self, row, info):
        previous = self.work.scope(row["id"])
        audit = row["phase"] in ("observe", "review")
        comparable = previous is not None and "entry" in previous
        if row["phase"] == "lead" or not (audit or comparable):
            return await super()._turn_body(row, info)
        try:
            reply = await self._read_scope(row, include_body=True, audit=audit)
        except _SnapshotError as exc:
            # A removed or split entry needs human/model interpretation. Never
            # silently substitute another function or replace its accepted scope.
            info["comparison_error"] = str(exc)
            return {"status": "error", "error": {"code": "snapshot_unavailable", "message": str(exc)}}
        scope = reply["result"]
        reply["result"] = scope.pop("body")
        if audit:
            info["audit_checks"] = scope.pop("audit_checks")
        if comparable and (delta := compare(previous, scope)):
            info["dependency_changes"] = delta
        return reply

    async def _select(self, changes, bodies, scopes, fields):
        matches = await super()._select(changes, bodies, scopes, fields)
        await find_new_uses(changes, bodies, scopes, matches, self._snapshot)
        return matches

    async def _apply(self, args, trace):
        row = self.work.current()
        if row["phase"] not in ("analyst", "lead"):
            raise ValueError("Only the assigned analyst can edit")
        steps = args["steps"]
        arguments = {"steps": steps}
        prepared = await self._prepare_edit(row, arguments, required(args["reason"], "reason"),
                                            trace.occurrence_id)
        try:
            outcome = await self._owner_edit(arguments, prepared, trace)
        except asyncio.CancelledError:
            self._stop_edit(prepared[0], trace.occurrence_id, {"code": "missing_receipt"})
            raise
        except Exception as exc:
            self._stop_edit(prepared[0], trace.occurrence_id, {"code": "missing_receipt"})
            outcome = error("missing_receipt", str(exc) or "No confirmed edit receipt.")
        if self.incident:
            failure = outcome.error or {}
            return error("edit_interrupted",
                         "Cycles stopped. Investigate this edit before continuing. Do not retry it.",
                         incident=self.incident, failure=failure)
        return outcome

    async def _owner_edit(self, arguments, prepared, trace):
        steps = arguments["steps"]
        try:
            outcome = await self.broker.call(self.session, PRIVATE_BATCH, arguments, trace.occurrence_id, trace=trace)
        except CommandNotSent as exc:
            # The worker declined the command before entering the editor.
            outcome = error("command_not_sent", str(exc))
        except WorkerDisconnected as exc:
            # Preserve the transport failure across a restart. No IDB effect is inferred.
            outcome = error("worker_disconnected", str(exc))
        reply = {"occurrence_id": trace.occurrence_id, "status": outcome.status}
        if outcome.status == "ok":
            rows = outcome.result["rows"]
            if len(rows) != len(steps) + 1 or rows[0].get("completed_steps") != len(steps):
                raise RuntimeError("The owner returned an incomplete edit_batch receipt")
            reply["result"] = {"rows": rows}
            receipt = outcome.result.get("receipt")
            count = len(steps)
        else:
            failure = dict(outcome.error)
            receipt = failure.pop("receipt", None)
            reply["error"] = failure
            count = failure.get("details", {}).get("failed_step", -1) + 1
            outcome = Outcome("error", error=failure)
        if count:
            if not receipt or len(receipt) != count or count > len(steps):
                raise RuntimeError("The owner did not account for every attempted step")
            for index, row in enumerate(receipt):
                expected = outcome.status if index == count - 1 else "ok"
                if (row["step"], row["tool"], row["status"]) != (index, steps[index]["tool"], expected):
                    raise RuntimeError("The owner receipt does not match the batch")
            reply["receipt"] = receipt
            if count < len(steps):
                reply["not_started"] = len(steps) - count
        self._record_edit(prepared, steps, reply)
        if outcome.status == "error":
            return outcome
        return materialize_rows(ok(ResultRows(rows)))

    async def next_turn(self):
        result = await super().next_turn()
        if result.get("phase") == "interrupted" and (key := result["incident"]["occurrence_id"]):
            journal = self.broker.journal
            try:
                record = await journal.run(journal.diagnostic, key)
            except JournalError as exc:
                return {**result, "journal_warning": str(exc)}
            if record:
                return {**result, "events": record["events"]}
        return result

    async def call(self, ticket, tool, arguments):
        if tool == self.edit.name or tool in READS:
            raise ValueError("Submit IDB operations through the assigned MCP session.")
        return await super().call(ticket, tool, arguments)

    async def dispatch(self, ticket, tool, args, trace):
        if tool is not self.edit and tool.name not in READS:
            await trace.bind(self.session)
            await trace.stage("running")
            try:
                result = await self.call(ticket, tool.name, args)
            except _SnapshotError as exc:
                return error("snapshot_unavailable", str(exc))
            await trace.stage("finished", warn_only=True)
            return ok(result)

        async with self.lock:
            if not self.ticket or ticket != self.ticket:
                raise ValueError("Expired turn")
            if tool is self.edit:
                return await self._apply(args, trace)
            return await self.broker.call(self.session, tool.name, args, trace.occurrence_id,
                                          trace=trace, paged=tool.paged)


class _TurnEndpoint:
    """Bind on MCP initialization. Dropping the credential must not change the catalog."""

    no_stream = Response(status_code=405, headers={"Allow": "POST, DELETE"})

    def __init__(self, endpoint, cycles):
        self.endpoint = endpoint
        self.cycles = cycles
        self.sessions = {}

    async def __call__(self, scope, receive, send):
        if self.cycles.chat_mode:
            if scope["method"] == "GET":
                return await self.no_stream(scope, receive, send)
            return await self.endpoint(scope, receive, send)
        headers = Headers(scope=scope)
        client = headers.get("mcp-session-id")
        auth = headers.get("authorization")
        if client not in self.sessions and auth is None:
            return await self.endpoint(scope, receive, send)
        ticket = self.cycles.ticket
        bound = self.sessions.get(client)
        if scope["method"] == "DELETE" and bound and auth == "Bearer " + bound:
            self.sessions.pop(client)
            return await self.endpoint(scope, receive, send)
        if not ticket or auth != "Bearer " + ticket or (client and bound != ticket):
            return await Response(status_code=403)(scope, receive, send)
        # Turn tools reply to POSTs. There are no independent server events to stream.
        if scope["method"] == "GET":
            return await self.no_stream(scope, receive, send)
        scope["cycle_ticket"] = ticket

        async def bind(message):
            if message["type"] == "http.response.start" and message["status"] == 200:
                if not client:
                    session = Headers(raw=message["headers"]).get("mcp-session-id")
                    if session:
                        self.sessions[session] = ticket
            await send(message)

        await self.endpoint(scope, receive, bind)
