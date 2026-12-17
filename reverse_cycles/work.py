"""One named goal, a stack of open questions and the decisions made on each body."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from .dependencies import Dependencies
from .series import Series


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _edit_facts(value):
    """Keep comment operations and locations without duplicating IDB text in work.db."""
    if isinstance(value, list):
        return [_edit_facts(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in ("comment", "append_comment"):
            result[key] = {"has_text": bool(item)}
        elif key != "message":
            result[key] = _edit_facts(item)
    return result


def required(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text")
    return value.strip()


def rva(value):
    number = int(required(value, "RVA"), 16)
    if not 0 <= number < 2**64:
        raise ValueError("Invalid RVA")
    return hex(number)


class Work:
    """The host owns one work.db for one working IDB. Only one turn runs at a time."""

    def __init__(self, path: Path, *, read_only=False):
        self.db = (sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) if read_only
                   else sqlite3.connect(path))
        self.db.row_factory = sqlite3.Row
        if not read_only:
            self._ensure_schema()
        self.dependencies = Dependencies(self.db)
        self.series = Series(self.db)

    def _ensure_schema(self):
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS job (
                id INTEGER PRIMARY KEY CHECK(id=1), path TEXT NOT NULL, goal TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS codex_threads (
                actor TEXT PRIMARY KEY, thread TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bodies (
                id INTEGER PRIMARY KEY, parent INTEGER REFERENCES bodies,
                rva TEXT UNIQUE NOT NULL, question TEXT,
                phase TEXT NOT NULL DEFAULT 'analyst',
                description TEXT, observation TEXT, findings TEXT
            );
            CREATE TABLE IF NOT EXISTS series (
                id INTEGER PRIMARY KEY CHECK(id=1), quota INTEGER NOT NULL, prefix TEXT NOT NULL,
                candidates TEXT NOT NULL, excluded TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS series_bodies (
                body INTEGER PRIMARY KEY REFERENCES bodies, origin TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY, body INTEGER NOT NULL REFERENCES bodies,
                actor TEXT NOT NULL, action TEXT NOT NULL, content TEXT NOT NULL,
                recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS records_by_body ON records(body,action,id);
            CREATE INDEX IF NOT EXISTS active_bodies ON bodies(id) WHERE phase!='ready';
            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY, body INTEGER NOT NULL REFERENCES bodies,
                actor TEXT NOT NULL, tool TEXT NOT NULL, arguments TEXT NOT NULL,
                after_record INTEGER REFERENCES records, reason TEXT, occurrence TEXT, reply TEXT, started_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS calls_by_turn ON calls(body,after_record) WHERE reason IS NOT NULL;
            CREATE TABLE IF NOT EXISTS scopes (
                body INTEGER PRIMARY KEY REFERENCES bodies, evidence TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rechecks (
                body INTEGER NOT NULL REFERENCES bodies, change INTEGER NOT NULL REFERENCES calls,
                route TEXT NOT NULL, reasons TEXT NOT NULL, pending INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(body,change)
            );
        """)

    def start(self, path, goal, target, *, plan=None):
        with self.db:
            self.db.execute("INSERT INTO job VALUES(1,?,?)", (str(path), required(goal, "goal")))
            if plan is not None:
                self.series.begin(plan)
                self.series = Series(self.db)
                self.series.advance()
            else:
                self.db.execute("INSERT INTO bodies(rva) VALUES(?)", (rva(target),))

    def thread(self, key: str) -> str | None:
        row = self.db.execute("SELECT thread FROM codex_threads WHERE actor=?", (key,)).fetchone()
        return row[0] if row else None

    def remember_thread(self, key: str, thread: str):
        try:
            with self.db:
                self.db.execute("INSERT INTO codex_threads VALUES(?, ?)", (key, thread))
        except sqlite3.IntegrityError as exc:
            raise ValueError("This context already belongs to a different assignment.") from exc

    def job(self):
        return self.db.execute("SELECT * FROM job").fetchone()

    def _active(self):
        return {row["id"]: row for row in self.db.execute(
            """SELECT bodies.*,
                 (SELECT max(id) FROM records WHERE body=bodies.id AND action='ready') AS last_ready,
                 (SELECT count(*) FROM records WHERE body=bodies.id AND action='request_lead') AS lead_count
               FROM bodies WHERE phase!='ready' ORDER BY id DESC""")}

    def current(self):
        active = self._active()
        # A confirmed stop must not be hidden by another body reopened by the same edit.
        paused = next((row for row in active.values() if row["phase"] == "blocked"), None)
        if paused is not None:
            return paused
        return self.dependencies.choose(active) if active else None

    def audit_members(self, row):
        group = self.dependencies.group(row["id"])
        if len(group) == 1:
            return [row]
        active = self._active()
        if any(k not in active or active[k]["phase"] != row["phase"] for k in group):
            raise ValueError("Joint audit requires all members at the same audit stage")
        return [row] + [active[k] for k in sorted(group - {row["id"]})]

    def _reopen(self, keys):
        """One reassessment for each body, even if several providers returned it."""
        requested = set(keys)
        selected = set()
        for key in requested:
            if key not in selected:
                selected.update(self.dependencies.group(key))
        # A peer already proposed during this joint review need not start over
        # when only another member was touched. Reopen accepted peers together.
        self.db.executemany("""UPDATE bodies SET phase='analyst', observation=NULL
                              WHERE id=? AND (phase IN ('ready','waiting')
                                OR (? AND phase IN ('observe','review')))""",
                            ((i, i in requested) for i in selected))

    def accepted(self, target=None):
        if target is None:
            return self.db.execute("SELECT * FROM bodies WHERE parent IS NULL").fetchone()
        return self.db.execute("SELECT * FROM bodies WHERE rva=?", (rva(target),)).fetchone()

    def move_entry(self, previous, current):
        if self.accepted(previous) is None:
            return
        if self.accepted(current) is not None:
            raise ValueError(f"Cannot merge two known assignments at {current} automatically")
        self.db.execute("UPDATE bodies SET rva=? WHERE rva=?", (current, previous))

    def history(self, body):
        return [dict(actor=row["actor"], action=row["action"], **json.loads(row["content"]))
                for row in self.db.execute("SELECT * FROM records WHERE body=? ORDER BY id", (body,))]

    def context(self, row):
        info = {"goal": self.job()["goal"], "rva": row["rva"], "phase": row["phase"]}
        questions = self.dependencies.questions(row["id"])
        if questions:
            info["question"] = questions[0]
            if len(questions) > 1:
                info["other_questions"] = questions[1:]
        if row["findings"]:
            info["findings"] = json.loads(row["findings"])
        checks = self.rechecks(row)
        answers, notices = self.dependencies.results(row, self.dependencies.group(row["id"]))
        if notices:
            checks.append({"reasons": notices, "changes": []})
        if checks:
            info["recheck"] = checks
        if row["phase"] == "observe":
            return info
        if row["phase"] == "review":
            info["observation"] = row["observation"]
        if row["phase"] in ("analyst", "lead"):
            pending = self.edits(row["id"], unfinished=True)
            if pending:
                info["edits_since_record"] = pending
        last = self.db.execute("""SELECT action,content FROM records WHERE body=?
                                  AND (action IN ('request_lead','lead_record','ready')
                                       OR (action='blocked' AND json_extract(content,'$.request') IS NOT NULL))
                                  ORDER BY id DESC LIMIT 1""", (row["id"],)).fetchone()
        if last and last["action"] != "ready":
            info["lead"] = json.loads(last["content"])
            if last["action"] == "request_lead":
                info["lead"].pop("description", None)
            else:
                info["lead"]["edits"] = self.edits(row["id"], after=info["lead"].pop("request"))
        if row["description"]:
            info["description"] = row["description"]
        info["answers"] = answers
        return info

    def _record(self, row, action, content, *, author=None):
        return self.db.execute("INSERT INTO records(body,actor,action,content) VALUES(?,?,?,?)",
                               (row["id"], author or actor(row), action, encode(content))).lastrowid

    def refer(self, row, question):
        self._reopen([row["id"]])
        if row["phase"] == "unavailable":
            self.db.executemany("UPDATE bodies SET phase='analyst',observation=NULL WHERE id=?",
                                ((i,) for i in self.dependencies.group(row["id"])))
        self._record(row, "request_lead", {"question": required(question, "question")}, author="orchestrator")
        self.db.execute("UPDATE bodies SET phase='lead',observation=NULL WHERE id=?", (row["id"],))

    def record(self, row, *, outcome, description, dependency=None, question=None):
        description = required(description, "description")
        if outcome not in ("continue", "request_dependency", "request_lead", "propose_complete", "blocked"):
            raise ValueError("Unknown cycle outcome")
        if (outcome == "request_dependency") != (dependency is not None):
            raise ValueError("Provide a dependency only for request_dependency")
        content = {"description": description}
        if outcome == "blocked":
            outcome = "request_lead"
            content["obstacle"] = True
            if question is None:
                question = "Investigate the obstacle in the description and find a way to continue."
        if (outcome == "request_lead") != (question is not None):
            raise ValueError("Provide a question for request_lead or optionally for blocked")
        phase = "observe" if outcome == "propose_complete" else "analyst"
        if outcome == "request_lead":
            content["question"] = required(question, "question")
            phase = "lead"
        if dependency is not None:
            if not isinstance(dependency, dict):
                raise ValueError("Expected a dependency object")
            target = rva(dependency.get("rva"))
            if target in self.series.excluded:
                raise ValueError("This entry was already accepted before the run. Use function_read and continue the current body.")
            question = {"from": row["rva"], "site": rva(dependency.get("site")),
                        "question": required(dependency.get("question"), "question"),
                        "on_return": required(dependency.get("on_return"), "on_return")}
            existing = self.db.execute("SELECT * FROM bodies WHERE rva=?", (target,)).fetchone()
            if existing and existing["id"] == row["id"]:
                raise ValueError("Check self-recursion in the current body")
            provider = existing["id"] if existing else self.db.execute(
                "INSERT INTO bodies(parent,rva,question) VALUES(?,?,?)",
                (row["id"], target, encode(question))).lastrowid
            if not existing:
                self.series.assign(provider, target)
            content["dependency"] = {"rva": target, **question}
            phase = "waiting"
        request = self._record(row, outcome, content)
        if dependency is not None:
            self.dependencies.link(request, row["id"], provider)
            self._reopen([provider])
            if provider in self.dependencies.group(row["id"]):
                phase = "analyst"
        self.db.execute("UPDATE bodies SET description=?,phase=?,observation=NULL WHERE id=?",
                        (description, phase, row["id"]))

    def lead_record(self, row, *, decision, outcome="continue"):
        if outcome not in ("continue", "blocked"):
            raise ValueError("A lead can return work to the analyst or confirm a blocker")
        request = self.db.execute("SELECT max(id) FROM records WHERE body=?", (row["id"],)).fetchone()[0]
        content = {"decision": required(decision, "decision"), "request": request}
        if outcome == "blocked":
            content["blocked"] = True
        self._record(row, "blocked" if outcome == "blocked" else "lead_record", content)
        phase = "blocked" if outcome == "blocked" else "analyst"
        self.db.execute("UPDATE bodies SET phase=? WHERE id=?", (phase, row["id"]))

    def observe(self, row, *, observation):
        observation = required(observation, "observation")
        with self.db:
            for member in self.audit_members(row):
                self._record(member, "observe", {"observation": observation}, author=actor(row))
                self.db.execute("UPDATE bodies SET phase='review',observation=? WHERE id=?",
                                (observation, member["id"]))

    @staticmethod
    def check_verdict(*, verdict, conclusion, findings=None):
        conclusion = required(conclusion, "conclusion")
        if verdict not in ("ready", "needs_work", "unavailable"):
            raise ValueError("Unknown verdict")
        if verdict == "needs_work":
            if not isinstance(findings, list) or not findings:
                raise ValueError("Give at least one finding with location and problem")
            for item in findings:
                if not isinstance(item, dict):
                    raise ValueError("Expected a finding object")
                required(item.get("location"), "location")
                required(item.get("problem"), "problem")
        elif findings is not None:
            raise ValueError("Only needs_work takes findings")
        return verdict, conclusion, findings

    def record_verdict(self, members, verdict, conclusion, findings):
        phase = "analyst" if verdict == "needs_work" else verdict
        content = {"conclusion": conclusion, "findings": findings}
        if len(members) > 1:
            content["group"] = [m["rva"] for m in members]
        for row in members:
            self._record(row, verdict, content, author=actor(members[0]))
            self.db.execute("UPDATE bodies SET phase=?,findings=? WHERE id=?",
                            (phase, encode(findings) if findings else None, row["id"]))
            if verdict == "ready":
                self.db.execute("DELETE FROM rechecks WHERE body=?", (row["id"],))
        if verdict == "ready":
            self._reopen(self.dependencies.consumers({member["id"] for member in members}))
            self.series.advance()

    def pause_on_loop(self):
        if not self.series.quota:
            return
        row = self.current()
        if row is not None and row["phase"] == "analyst":
            route = self.series.repeated_route(row["id"])
            if route:
                self._record(row, "blocked", {"reason": "Repeated route three times without a new acceptance",
                                               "route": route}, author="orchestrator")
                self.db.execute("UPDATE bodies SET phase='blocked' WHERE id=?", (row["id"],))

    def resume(self):
        row = self.current()
        if not row or row["phase"] not in ("blocked", "unavailable"):
            raise ValueError("There is no paused turn")
        phase = "analyst" if row["phase"] == "blocked" else "observe"
        with self.db:
            members = [row] if phase == "analyst" else self.audit_members(row)
            self.db.executemany("UPDATE bodies SET phase=? WHERE id=?", ((phase, m["id"]) for m in members))

    def begin_call(self, row, tool, args, reason, occurrence=None):
        """Commit intent before the owner can receive this edit."""
        with self.db:
            return self.db.execute(
                """INSERT INTO calls(body,actor,tool,arguments,reason,occurrence,after_record)
                   VALUES(?,?,?,?,?,?,(SELECT max(id) FROM records WHERE body=?))""",
                (row["id"], actor(row), tool, encode(_edit_facts(args)), reason, occurrence, row["id"])).lastrowid

    def interrupted(self):
        """A committed intent survives a stop even if no exception handler ran."""
        row = self.db.execute("""
            SELECT id, occurrence, reply FROM calls
            WHERE reason IS NOT NULL AND (reply IS NULL OR json_extract(reply, '$.incident') IS NOT NULL)
            ORDER BY id LIMIT 1
        """).fetchone()
        if row is None:
            return None
        reply = json.loads(row["reply"]) if row["reply"] else {}
        return {"edit": row["id"], "occurrence_id": row["occurrence"],
                **reply.get("incident", {"code": "missing_receipt"})}

    def finish_call(self, key, reply):
        with self.db:
            occurrence = reply["occurrence_id"]
            done = self.db.execute("""UPDATE calls SET occurrence=?,reply=?
                                      WHERE id=? AND (occurrence IS NULL OR occurrence=?) AND reply IS NULL""",
                                   (occurrence, encode(_edit_facts(reply)), key, occurrence))
            if done.rowcount != 1:
                raise ValueError("This receipt does not match an outstanding edit")

    def turn_edits(self, body):
        """Only committed receipts since this body's last decision, including after a restart."""
        for row in self.db.execute("""
                SELECT id,reply FROM calls WHERE body=? AND reason IS NOT NULL AND reply IS NOT NULL
                AND after_record IS (SELECT max(id) FROM records WHERE body=?) ORDER BY id""", (body, body)):
            yield row["id"], json.loads(row["reply"])

    def replace_pending(self, calls):
        # The previous pilot enqueued each batch before cycle_record. Rebuild
        # just the unfinished turn on upgrade, atomically with the decision.
        self.db.executemany("DELETE FROM rechecks WHERE change=? AND pending=1",
                            ((key,) for key, reply in calls if "bodies" in reply["impact"]))

    def queue(self, row, matches):
        for hit in matches:
            if hit["rva"] == row["rva"] and row["phase"] != "lead":
                continue
            grouped: dict[int, dict] = {}
            for reason in hit["reasons"]:
                event = reason["event"]
                group = grouped.setdefault(event["call"], {"reasons": [], "changes": []})
                detail = {k: v for k, v in reason.items() if k != "event"}
                if detail not in group["reasons"]:
                    group["reasons"].append(detail)
                fact = {k: v for k, v in event.items() if k != "call"}
                if fact not in group["changes"]:
                    group["changes"].append(fact)
            for call, group in grouped.items():
                self.db.execute("""INSERT INTO rechecks(body,change,route,reasons)
                                   SELECT id,?,'analyst',? FROM bodies WHERE rva=?""",
                                (call, encode(group), hit["rva"]))

    def rechecks(self, row):
        checks = []
        for item in self.db.execute("""
                SELECT reasons,occurrence,actor,reason,CASE WHEN json_type(reasons)='array' THEN reply END AS reply
                FROM rechecks JOIN calls ON calls.id=rechecks.change
                WHERE rechecks.body=? ORDER BY calls.id""", (row["id"],)):
            reasons = json.loads(item["reasons"])
            if isinstance(reasons, dict):
                changes, reasons = reasons["changes"], reasons["reasons"]
            else:
                # Pending assignments written by the per-batch pilot.
                steps = {reason.get("step") for reason in reasons}
                changes = [c for c in json.loads(item["reply"])["impact"]["changes"] if c["step"] in steps]
            check = {"occurrence_id": item["occurrence"], "reasons": reasons, "changes": changes}
            if row["phase"] != "observe":
                check.update(actor=item["actor"], reason=item["reason"])
            checks.append(check)
        return checks

    def activate_rechecks(self):
        """Do not switch the active body while its author is still executing a turn."""
        self._reopen([r[0] for r in self.db.execute("SELECT DISTINCT body FROM rechecks WHERE pending=1")])
        self.db.execute("UPDATE rechecks SET pending=0 WHERE pending=1")

    def scope(self, body):
        row = self.db.execute("SELECT evidence FROM scopes WHERE body=?", (body,)).fetchone()
        return json.loads(row["evidence"]) if row else None

    def previous_calls(self, body):
        calls = (self.scope(body) or {}).get("calls", {})
        return calls if isinstance(calls, dict) else {}

    def observe_read(self, row, tool, result, occurrence):
        """Only keep the coordinates used by the pilot's existing scope collector."""
        if tool not in ("type_read", "location_read", "function_read"):
            return
        fields = {
            "local_type": ("ordinal", "name"), "function": ("entry",),
            "global_locator": ("address",),
            "call": ("address", "effective_signature", "target_signature", "has_explicit_prototype"),
        }
        facts = {"rows": [{"kind": item["kind"], **{k: item[k] for k in keys if k in item}}
                          for item in result.get("rows", []) if (keys := fields.get(item.get("kind")))]}
        if tool == "location_read" and "address" in result:
            facts["address"] = result["address"]
        if not facts["rows"] and "address" not in facts:
            return
        with self.db:
            self.db.execute("""
                INSERT INTO calls(body,actor,tool,arguments,occurrence,reply,after_record)
                VALUES(?,?,?,'{}',?,?,(SELECT max(id) FROM records WHERE body=?))
            """, (row["id"], actor(row), tool, occurrence, encode({"status": "ok", "result": facts}), row["id"]))

    def observed(self, body):
        for row in self.db.execute("""
                SELECT tool,reply FROM calls WHERE body=? AND tool IN ('type_read','location_read','function_read')
                AND reply IS NOT NULL AND COALESCE(after_record,0)>=COALESCE(
                    (SELECT max(id) FROM records WHERE body=? AND action='ready'),0)
                ORDER BY id""", (body, body)):
            reply = json.loads(row["reply"])
            if reply["status"] == "ok":
                yield row["tool"], reply["result"]

    def save_scope(self, body, scope):
        self.db.execute("""INSERT INTO scopes(body,evidence) VALUES(?,?)
                           ON CONFLICT(body) DO UPDATE SET evidence=excluded.evidence""",
                        (body, encode(scope)))

    def consumers(self):
        bodies = [dict(b) for b in self.db.execute("SELECT id,rva,phase FROM bodies")]
        scopes = {r["body"]: json.loads(r["evidence"]) for r in self.db.execute("SELECT * FROM scopes")}
        return bodies, scopes

    def edits(self, body, *, unfinished=False, after=None):
        condition = ""
        if unfinished:
            condition = "AND after_record IS (SELECT max(id) FROM records WHERE body=:body)"
        elif after is not None:
            condition = "AND after_record=:after"
        edits = []
        for row in self.db.execute(f"SELECT * FROM calls WHERE body=:body AND reason IS NOT NULL {condition} ORDER BY id",
                                   {"body": body, "after": after}):
            reply = json.loads(row["reply"]) if row["reply"] else None
            if reply and "receipt" in reply:
                # The host may show the result to the next role, never the owner's private evidence.
                del reply["receipt"]
                reply.pop("impact", None)
            edits.append(dict(id=row["id"], reason=row["reason"], arguments=json.loads(row["arguments"]), reply=reply))
        return edits


def actor(row):
    if row["phase"] == "lead":
        suffix = f"/{row['lead_count']}" if row["lead_count"] > 1 else ""
        return f"lead_analyst/{row['id']}{suffix}"
    if row["phase"] in ("observe", "review", "unavailable"):
        suffix = f"/after-{row['last_ready']}" if row["last_ready"] else ""
        return f"auditor/{row['id']}{suffix}"
    return f"analyst/{row['id']}"
