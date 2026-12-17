"""Count distinct accepted bodies in a preselected worklist on one IDB."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import secrets


@dataclass(frozen=True)
class Plan:
    count: int
    candidates: list[str]
    excluded: list[str]

    @classmethod
    def load(cls, path: Path):
        from .work import rva

        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or set(data) - {"count", "candidates", "excluded"}:
            raise ValueError("Expected count, candidates and optional excluded")
        count = data.get("count")
        candidates = data.get("candidates")
        excluded = data.get("excluded", [])
        if not isinstance(candidates, list) or not isinstance(excluded, list):
            raise ValueError("Candidates and exclusions must be arrays of hexadecimal RVAs")
        targets = list(dict.fromkeys(map(rva, candidates)))
        skip = list(dict.fromkeys(map(rva, excluded)))
        if set(targets).intersection(skip):
            raise ValueError("A candidate is already excluded")
        if type(count) is not int or not 1 <= count <= len(targets):
            raise ValueError("Count must be positive and no greater than the number of distinct candidates")
        return cls(count, targets, skip)


class Series:
    """One compact input list. Remember the original entry only for bodies actually assigned."""

    def __init__(self, db):
        self.db = db
        row = db.execute("SELECT * FROM series").fetchone()
        self.quota = row["quota"] if row else 0
        self.prefix = row["prefix"] if row else ""
        self.excluded = set(json.loads(row["excluded"])) if row else set()
        self.candidates = dict.fromkeys(json.loads(row["candidates"])) if row else {}

    def begin(self, plan):
        self.db.execute("INSERT INTO series VALUES(1,?,?,?,?)", (
            plan.count, "s" + secrets.token_hex(4) + "_", json.dumps(plan.candidates), json.dumps(plan.excluded)))

    def progress(self):
        if not self.quota:
            return {}
        ready = self.db.execute("""SELECT count(*) FROM series_bodies JOIN bodies ON bodies.id=series_bodies.body
                                   WHERE phase='ready'""").fetchone()[0]
        return {"ready_bodies": ready, "requested_bodies": self.quota}

    def assign(self, body, entry):
        if entry in self.candidates:
            self.db.execute("INSERT INTO series_bodies(body,origin) VALUES(?,?)", (body, entry))

    def repeated_route(self, body):
        """Detect three laps back to the same analyst without accepting a new body."""
        if not self.quota:
            return None
        recent = []
        for record in self.db.execute("""SELECT r.id,r.body,r.action,b.rva FROM records r JOIN bodies b ON b.id=r.body
                                       ORDER BY r.id DESC"""):
            if record["action"] in ("blocked", "unavailable"):
                break
            if record["action"] == "ready" and not self.db.execute(
                    "SELECT 1 FROM records WHERE body=? AND action='ready' AND id<? LIMIT 1",
                    (record["body"], record["id"])).fetchone():
                break
            recent.append((record["body"], record["action"], record["rva"]))
            size, remainder = divmod(len(recent), 3)
            if remainder or record["body"] != body:
                continue
            if recent[:size] == recent[size:2 * size] == recent[2 * size:]:
                # Continuing a large function can involve many productive turns.
                if size == 1 and self.db.execute("""SELECT 1 FROM calls WHERE body=? AND after_record>=?
                        AND json_array_length(reply,'$.impact.changes')>0 LIMIT 1""",
                        (body, record["id"])).fetchone():
                    return None
                return [{"rva": ea, "action": action} for _, action, ea in reversed(recent[:size])]
        return None

    def advance(self):
        if not self.quota or self.db.execute("SELECT 1 FROM bodies WHERE phase!='ready' LIMIT 1").fetchone():
            return
        assigned = {r[0] for r in self.db.execute("SELECT origin FROM series_bodies")}
        if len(assigned) >= self.quota:
            return
        # A previous set_start may have moved a known body onto an unused address.
        assigned.update(r[0] for r in self.db.execute("SELECT rva FROM bodies"))
        target = next((ea for ea in self.candidates if ea not in assigned), None)
        if target is not None:
            body = self.db.execute("INSERT INTO bodies(rva) VALUES(?)", (target,)).lastrowid
            self.assign(body, target)
