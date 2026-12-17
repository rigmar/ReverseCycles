"""Questions are the edges. An IDB call or a read never creates a research dependency."""

import json


class Dependencies:
    def __init__(self, db):
        self.db = db
        # The question itself stays in the original decision. IDs survive a moved entry.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dependencies'").fetchone():
            with db:
                db.execute("BEGIN")
                db.execute("""CREATE TABLE dependencies (
                    request INTEGER PRIMARY KEY REFERENCES records,
                    consumer INTEGER NOT NULL REFERENCES bodies,
                    provider INTEGER NOT NULL REFERENCES bodies)""")
                db.execute("CREATE INDEX consumers ON dependencies(provider, consumer)")
                db.execute("CREATE INDEX providers ON dependencies(consumer, provider)")
                db.execute("""INSERT INTO dependencies
                    SELECT r.id,r.body,b.id FROM records r JOIN bodies b ON b.parent=r.body
                    WHERE r.action='request_dependency' AND json_extract(r.content,'$.dependency.rva')=b.rva""")

    def link(self, request, consumer, provider):
        self.db.execute("INSERT INTO dependencies VALUES(?,?,?)", (request, consumer, provider))

    def group(self, body):
        """Mutual reachability, including indirect return paths. UNION stops at visited bodies."""
        return {r[0] for r in self.db.execute("""
            WITH RECURSIVE
            forward(id) AS (SELECT ? UNION SELECT provider FROM dependencies JOIN forward ON consumer=forward.id),
            backward(id) AS (SELECT ? UNION SELECT consumer FROM dependencies JOIN backward ON provider=backward.id)
            SELECT id FROM forward INTERSECT SELECT id FROM backward
        """, (body, body))}

    def choose(self, active):
        """Resolve a dependency before its consumers. Finish all analyses before joint observation."""
        if len(active) == 1:
            return next(iter(active.values()))
        seen = set()
        for key in active:
            if key in seen:
                continue
            group = self.group(key)
            seen.update(group)
            if any(row[0] in active and row[0] not in group for member in group for row in
                   self.db.execute("SELECT provider FROM dependencies WHERE consumer=?", (member,))):
                continue
            members = [r for i, r in active.items() if i in group]
            priority = {"lead": 0, "blocked": 1, "unavailable": 1, "analyst": 2, "observe": 3, "review": 3}
            return min(members, key=lambda r: priority.get(r["phase"], 4))
        raise RuntimeError("No current assignment in a nonempty dependency graph")

    def consumers(self, providers):
        return {row[0] for provider in providers for row in self.db.execute(
            "SELECT consumer FROM dependencies WHERE provider=?", (provider,))} - providers

    def questions(self, provider):
        questions = []
        for row in self.db.execute("""SELECT b.rva, r.content FROM dependencies d
                JOIN bodies b ON b.id=d.consumer JOIN records r ON r.id=d.request
                WHERE d.provider=? ORDER BY d.request""", (provider,)):
            question = json.loads(row["content"])["dependency"]
            question.pop("rva")
            questions.append({"from": row["rva"], **question})
        return questions

    def results(self, row, group):
        """Return answers and the direct ready decisions newer than this consumer's acceptance."""
        answers, notices = [], []
        for child in self.db.execute("""
                SELECT b.id,b.rva,b.description,b.phase,r.content,
                       (SELECT max(id) FROM records WHERE body=b.id AND action='ready') AS decision
                FROM dependencies d JOIN records r ON r.id=d.request JOIN bodies b ON b.id=d.provider
                WHERE d.consumer=? ORDER BY d.request""", (row["id"],)):
            internal = child["id"] in group
            if child["phase"] != "ready" and not internal:
                continue
            q = json.loads(child["content"])["dependency"]
            q.pop("rva")
            answer = {"rva": child["rva"], "question": {"from": row["rva"], **q},
                      "description": child["description"]}
            if internal:
                answer["provisional"] = True
            elif row["last_ready"] and (child["decision"] or 0) > row["last_ready"]:
                notices.append({"via": "answer", "from": child["rva"], "site": q["site"],
                                "ready_record": child["decision"]})
            answers.append(answer)
        return answers, notices
