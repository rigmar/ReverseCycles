"""Sequential Reverse Cycles coordinator for one working IDB."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import secrets

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from . import impact
from .turn import net_changes
from .work import Work, actor, required, rva


READS = {"function_read", "location_read", "image_overview", "type_read", "object_search", "references_find"}


class Pilot:
    """The host routes one ticket to one model context. The ticket expires on handoff."""

    def __init__(self, work, client):
        self.work: Work = work
        self.client: ClientSession = client
        self.session = None
        self.close_unconfirmed = False
        self.ticket = None
        self.lock = asyncio.Lock()
        self.incident = work.interrupted()

    async def _rpc(self, name, /, **args):
        reply = await self.client.call_tool(name, args)
        if reply.structuredContent is None:
            raise RuntimeError(f"No Extended receipt for {name}: {reply.content}")
        return reply.structuredContent

    async def shutdown(self):
        try:
            if not self.close_unconfirmed:
                row = self.work.current()
                await self._close(save=row is not None and row["phase"] in ("analyst", "lead"))
        finally:
            self.work.db.close()

    async def _open(self, path):
        if self.session is None:
            reply = await self._rpc("database_open", source="idb", path=path, backend="idalib")
            if reply["status"] != "ok":
                raise RuntimeError(reply["error"])
            self.session = reply["result"]["session"]

    async def _close(self, *, save):
        if self.session is not None:
            changes = "save" if save else "discard"
            self.close_unconfirmed = True
            reply = await self._rpc("database_close", session=self.session, changes=changes)
            if reply["status"] != "ok" or reply["result"].get("close") != "confirmed":
                raise RuntimeError(f"Unconfirmed close: {reply}")
            if save and (reply["result"].get("save") or {}).get("destination") != "working":
                raise RuntimeError(f"Unconfirmed working IDB save: {reply}")
            self.close_unconfirmed = False
            self.session = None
        self.ticket = None

    async def _check_entry(self, target):
        function = {"rva": rva(target)}
        reply = await self._rpc("function_read", function=function, session=self.session, view="chunks")
        if reply["status"] != "ok":
            raise ValueError(reply["error"])
        entry = reply["result"]["rows"][0]["entry"]["rva"]
        if rva(entry) != function["rva"]:
            raise ValueError(f"Use the function entry RVA {entry}")

    async def start(self, *, idb, goal, target=None, plan=None):
        async with self.lock:
            if self.work.job():
                raise ValueError("This work.db already has a goal")
            if (plan is None) == (target is None):
                raise ValueError("Select one entry or a series plan")
            if plan is not None:
                target = plan.candidates[0]
            path = str(Path(idb).resolve(strict=True))
            required(goal, "goal")
            await self._open(path)
            try:
                await self._check_entry(target)
                self.work.start(path, goal, target, plan=plan)
            except Exception:
                await self._close(save=False)
                raise
            return self.status()

    def status(self):
        if self.incident:
            return {"phase": "interrupted", "incident": self.incident, **self.work.series.progress()}
        job = self.work.job()
        if job is None:
            return {"phase": "new"}
        row = self.work.current()
        progress = self.work.series.progress()
        if row is None:
            if progress:
                if progress["ready_bodies"] < progress["requested_bodies"]:
                    return {"phase": "blocked", "obstacle": "No unused candidates remain", **progress}
                return {"phase": "ready", "idb": job["path"], **progress}
            root = self.work.accepted()
            return {"phase": "ready", "idb": job["path"], "rva": root["rva"],
                    "description": root["description"], "audit": self.work.history(root["id"])[-1]}
        result = {"phase": row["phase"], "actor": actor(row), "rva": row["rva"], **progress}
        if row["phase"] in ("blocked", "unavailable"):
            result["obstacle"] = self.work.history(row["id"])[-1]
        return result

    async def resume(self):
        async with self.lock:
            if self.incident:
                return self.status()
            self.work.resume()
            return self.status()

    async def request_lead(self, question, *, target=None):
        """The host can also bring a blocked or already delivered assignment to the lead."""
        async with self.lock:
            if self.incident:
                return self.status()
            row = self.work.current()
            if not row:
                if target is None and self.work.series.quota:
                    raise ValueError("Specify the function RVA to reopen in this series")
                row = self.work.accepted(target)
            elif target is not None and row["rva"] != rva(target):
                raise ValueError("Refer the current assignment first")
            if not row or row["phase"] not in ("ready", "blocked", "unavailable"):
                raise ValueError("Use cycle_record to refer an active investigation to the lead")
            with self.work.db:
                self.work.refer(row, question)
            return self.status()

    async def next_turn(self):
        async with self.lock:
            if self.incident:
                return self.status()
            row = self.work.current()
            if row is None or row["phase"] in ("blocked", "unavailable"):
                return self.status()
            await self._open(self.work.job()["path"])
            info = self.work.context(row)
            if self.client is not None and "recheck" in info:
                sites = {reason.get("site") for check in info["recheck"] for reason in check["reasons"]}
                previous = self.work.previous_calls(row["id"])
                if saved := {site: facts for site, facts in previous.items() if site in sites}:
                    info["previous_calls"] = saved
            info["body"] = await self._turn_body(row, info)
            if row["phase"] in ("observe", "review"):
                peers = self.work.audit_members(row)[1:]
                if peers:
                    info["joint"] = []
                    for peer in peers:
                        task = self.work.context(peer)
                        task["body"] = await self._turn_body(peer, task)
                        info["joint"].append(task)
            self.ticket = secrets.token_hex(16)
            return {"actor": actor(row), "ticket": self.ticket, "task": info}

    async def _turn_body(self, row, info):
        args = {"session": self.session, "function": {"rva": row["rva"]}}
        body = await self._rpc("function_read", **args)
        if body["status"] == "error" and body["error"]["code"] in ("no_decompiler", "decompilation_failed"):
            info["decompilation_error"] = body["error"]
            return await self._rpc("function_read", **args, view="asm")
        return body

    async def _pages(self, name, reply):
        """Machine consumers need all pages of one snapshot, including the last step."""
        continuation = reply.pop("continuation", None)
        if continuation:
            reply.pop("remaining_pages", None)
        while continuation:
            page = await self._rpc(name, continuation=continuation)
            if page["status"] != "ok":
                raise RuntimeError(f"Incomplete {name} receipt: {page}")
            reply["result"]["rows"].extend(page["result"]["rows"])
            continuation = page.get("continuation")

    async def _rows(self, name, /, **args):
        reply = await self._rpc(name, session=self.session, **args)
        if reply["status"] != "ok":
            raise ValueError(reply["error"])
        await self._pages(name, reply)
        return reply["result"]["rows"]

    async def _snapshot(self, row):
        return await impact.snapshot(self._rows, row["rva"], self.work.observed(row["id"]))

    async def _prepare_edit(self, row, arguments, reason, occurrence=None):
        fields, missing = [], []
        if self.client is not None:
            fields, missing = await impact.member_sites(self._rows, arguments["steps"])
        key = self.work.begin_call(row, "edit_batch", arguments, reason, occurrence)
        return key, fields, missing

    def _record_edit(self, prepared, steps, reply):
        key, fields, missing = prepared
        changed, uncertain, unmapped = impact.changes(steps, reply)
        reply["impact"] = {"changes": changed, "unverified_steps": uncertain}
        if fields:
            reply["impact"]["field_sites"] = fields
        if unmapped:
            reply["impact"]["unmapped_steps"] = unmapped
        failure = reply.get("error", {})
        if uncertain or failure.get("code") in ("worker_failed", "worker_disconnected"):
            reply["incident"] = {"code": failure.get("code", "unverified_edit"),
                                 "steps": uncertain, "known_changes": changed}
        if gaps := sorted(set(missing).intersection(c["step"] for c in changed)):
            reply["impact"]["missing_field_references"] = gaps
        self.work.finish_call(key, reply)
        if "incident" in reply:
            self._stop_edit(key, reply["occurrence_id"], reply["incident"])

    async def _finish_turn(self, row):
        calls = list(self.work.turn_edits(row["id"]))
        self.work.replace_pending(calls)
        changes = net_changes(calls)
        if not changes:
            return
        bodies, scopes = self.work.consumers()
        fields = {key: reply["impact"].get("field_sites", []) for key, reply in calls}
        matches = await self._select(changes, bodies, scopes, fields)
        self.work.queue(row, matches)
        # A confirmed set_start changes the address of the same assignment.
        # Match old chunk ownership first, then follow each move in execution order.
        for _, reply in calls:
            for record in reply.get("receipt", ()):
                if record["tool"] == "function_edit" and "body" in record.get("changed", ()):
                    old_entry = impact.point(record.get("before", {}).get("body", {}).get("start"))
                    new_entry = impact.point(record.get("after", {}).get("body", {}).get("start"))
                    if old_entry and new_entry and old_entry != new_entry:
                        self.work.move_entry(old_entry, new_entry)

    async def _select(self, changes, bodies, scopes, fields):
        return impact.match(changes, bodies, scopes, fields)

    def _stop_edit(self, key, occurrence, cause):
        self.ticket = None
        self.incident = {"edit": key, "occurrence_id": occurrence, **cause}

    async def _execute(self, row, name, arguments, reason=None):
        if "session" in arguments:
            raise ValueError("The host selects the opening")
        args = arguments if "continuation" in arguments else {"session": self.session, **arguments}
        if reason:
            prepared = await self._prepare_edit(row, arguments, reason)
            try:
                reply = await self._rpc(name, **args)
                await self._pages(name, reply)
                self._record_edit(prepared, arguments["steps"], reply)
                return reply
            except BaseException:
                self._stop_edit(prepared[0], None, {"code": "missing_receipt"})
                raise
        reply = await self._rpc(name, **args)
        if name == "location_read" and arguments.get("kind") == "call" and reply["status"] == "ok":
            before = self.work.previous_calls(row["id"])
            for site, facts in impact.call_facts(reply["result"].get("rows", [])):
                if site in before and facts != before[site]:
                    reply.setdefault("call_changes", {})[site] = {
                        k: {"before": before[site][k], "now": v} for k, v in facts.items() if v != before[site][k]}
        if reply["status"] == "ok":
            self.work.observe_read(row, name, reply["result"], reply["occurrence_id"])
        return reply

    async def call(self, ticket, tool, arguments):
        async with self.lock:
            if not self.ticket or ticket != self.ticket:
                raise ValueError("Expired turn")
            row = self.work.current()
            phase = row["phase"]
            if tool in READS:
                return await self._execute(row, tool, arguments)
            if tool == "work_log" and phase != "observe":
                result = {"records": self.work.history(row["id"])}
                if phase in ("analyst", "lead"):
                    result["edits"] = self.work.edits(row["id"])
                return result
            if phase in ("analyst", "lead") and tool == "cycle_apply":
                reason = required(arguments.get("reason"), "reason")
                return await self._execute(row, "edit_batch", {"steps": arguments.get("steps")}, reason)
            if phase == "observe" and tool == "audit_observation":
                self.work.observe(row, **arguments)
                current = self.work.current()
                info = self.work.context(current)
                info["next"] = "audit_record"
                peers = self.work.audit_members(current)[1:]
                if peers:
                    info["joint"] = [self.work.context(member) for member in peers]
                return info
            if phase == "lead" and tool == "lead_record":
                with self.work.db:
                    await self._finish_turn(row)
                    self.work.lead_record(row, **arguments)
                    self.work.activate_rechecks()
                    self.work.pause_on_loop()
                    await self._close(save=True)
            elif phase == "analyst" and tool == "cycle_record":
                # Publish the handoff only after the working file is saved.
                with self.work.db:
                    await self._finish_turn(row)
                    self.work.record(row, **arguments)
                    if arguments["outcome"] == "request_dependency":
                        await self._check_entry(arguments["dependency"]["rva"])
                    self.work.activate_rechecks()
                    self.work.pause_on_loop()
                    current = self.work.current()
                    if arguments["outcome"] != "continue" or current["id"] != row["id"] or current["phase"] == "blocked":
                        await self._close(save=True)
            elif tool == "audit_record" and (phase == "review" or (
                    phase == "observe" and arguments.get("verdict") == "unavailable")):
                verdict, conclusion, findings = self.work.check_verdict(**arguments)
                members = self.work.audit_members(row)
                scopes = {}
                if verdict == "ready":
                    for member in members:
                        scopes[member["id"]] = await self._snapshot(member)
                # Decompiling during the audit can add field xrefs. Publish the
                # decision only after IDA has saved the reviewed database.
                await self._close(save=verdict in ("ready", "needs_work"))
                with self.work.db:
                    self.work.record_verdict(members, verdict, conclusion, findings)
                    for member_id, scope in scopes.items():
                        self.work.save_scope(member_id, scope)
                    self.work.pause_on_loop()
            else:
                raise ValueError(f"{tool} is unavailable during {phase}")
            self.ticket = None
            if tool == "cycle_record" and arguments["outcome"] == "blocked":
                return {"recorded": True, "next": "lead"}
            return {"recorded": True}


@asynccontextmanager
async def connect(work_db: Path, port: int = 8765):
    """Use one MCP connection so read continuations stay with the same client."""
    async with httpx.AsyncClient(trust_env=False, timeout=None) as http:
        url = f"http://127.0.0.1:{port}/mcp"
        async with streamable_http_client(url, http_client=http) as (receive, send, _):
            async with ClientSession(receive, send) as client:
                await client.initialize()
                work = Work(work_db)
                pilot = Pilot(work, client)
                try:
                    yield pilot
                finally:
                    await pilot.shutdown()
