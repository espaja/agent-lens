"""Private practice records. They are never reviewed traces or source material for a handoff."""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from ..schema import scrub_sensitive_text
from .store import LedgerError, MatterNotFoundError, SqliteLedgerStore, _local_day_ymd


def enroll(con, matter_id, now):
    # Optional tables in the same ledger. Reading an older ledger never migrates it.
    con.execute("""CREATE TABLE IF NOT EXISTS learning_items (
        matter_id TEXT PRIMARY KEY REFERENCES matters(id) ON DELETE CASCADE,
        added_at INTEGER NOT NULL
    ) STRICT""")
    con.execute("""CREATE TABLE IF NOT EXISTS learning_attempts (
        id TEXT PRIMARY KEY,
        matter_id TEXT NOT NULL REFERENCES learning_items(matter_id) ON DELETE CASCADE,
        question TEXT NOT NULL, answer TEXT NOT NULL, reflection TEXT NOT NULL,
        method TEXT NOT NULL, result TEXT NOT NULL CHECK(result IN ('independent','hint','solution','stuck')),
        scheduled INTEGER NOT NULL CHECK(scheduled IN (0,1)),
        created_at INTEGER NOT NULL, local_day TEXT NOT NULL
    ) STRICT""")
    con.execute("CREATE INDEX IF NOT EXISTS learning_by_matter ON learning_attempts(matter_id,created_at)")
    con.execute("INSERT OR IGNORE INTO learning_items VALUES(?,?)", (matter_id, now))


def _text(payload, key, length, *, optional=False):
    value = payload.get(key, "")
    if not isinstance(value, str) or len(value) > length or (not optional and not value.strip()):
        raise LedgerError("ERR_INVALID_FIELD", f"Invalid practice field: {key}")
    return scrub_sensitive_text(value.strip())


def record_practice(db_path, code, payload, *, now=None):
    request_id = _text(payload, "attemptId", 64)
    method = _text(payload, "playbookId", 140)
    result = _text(payload, "result", 20)
    schedule = payload.get("scheduleReview", True)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{12,64}", request_id):
        raise LedgerError("ERR_INVALID_FIELD", "Invalid attempt identifier")
    if not re.fullmatch(r"(?:builtin|custom|skill):[a-zA-Z0-9_-]+", method):
        raise LedgerError("ERR_INVALID_FIELD", "Invalid playbook identifier")
    if result not in ("independent", "hint", "solution", "stuck") or type(schedule) is not bool:
        raise LedgerError("ERR_INVALID_FIELD", "Invalid practice result or review option")
    question = _text(payload, "question", 500)
    answer = _text(payload, "answer", 4000)
    reflection = _text(payload, "reflection", 1800, optional=True)
    ts = int(time.time()) if now is None else int(now)
    day = _local_day_ymd(ts)
    if not Path(db_path).is_file():
        raise MatterNotFoundError(code)
    with closing(SqliteLedgerStore(db_path, keep_open=True)) as store, store.transaction() as con:
        matter = store.get_matter(code)
        if not matter or matter.code != code:
            raise MatterNotFoundError(code)
        enroll(con, matter.id, ts)
        data = (matter.id, question, answer, reflection, method, result, int(schedule))
        prior = con.execute(
            "SELECT matter_id,question,answer,reflection,method,result,scheduled FROM learning_attempts WHERE id=?",
            (request_id,),
        ).fetchone()
        if prior:
            if prior != data:
                raise LedgerError("ERR_PRACTICE_CONFLICT", "This submission already has a different record")
            return False
        last = con.execute(
            "SELECT question,local_day FROM learning_attempts WHERE matter_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (matter.id,),
        ).fetchone()
        con.execute("INSERT INTO learning_attempts VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (request_id, *data, ts, day))
        if matter.status_gate == "proposed":
            store.update_gate(code, status_gate="active")
        if schedule:
            if not matter.review_due_date or not last or last[0] != question:
                store.update_review(code, action="schedule", next_days=1, now_ts=ts)
            elif result != "independent":
                store.update_review(code, action="miss", now_ts=ts)
            elif last[1] < day:
                store.update_review(code, action="pass", now_ts=ts)
        return True


def learning_snapshot(db_path, code=""):
    """Read only. The list never includes previous answers. Reveal one matter on request."""
    empty = {"ok": True, "history": []} if code else {"ok": True, "items": {}, "methods": []}
    path = Path(db_path)
    if not path.is_file():
        return empty
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_items'").fetchone():
            return empty
        if code:
            cursor = con.execute(
                """SELECT a.id,a.created_at AS createdAt,a.method AS playbookId,a.question,a.answer,a.reflection,a.result
                   FROM learning_attempts a JOIN matters m ON m.id=a.matter_id
                   WHERE m.code=? ORDER BY a.created_at DESC,a.rowid DESC LIMIT 50""", (code,))
            return {"ok": True, "history": [dict(r) for r in cursor]}

        items = {}
        methods = {}
        rows = con.execute(
            """SELECT m.code,a.method,a.question,a.result,a.created_at,a.local_day
               FROM learning_items l JOIN matters m ON m.id=l.matter_id
               LEFT JOIN learning_attempts a ON a.matter_id=l.matter_id
               ORDER BY l.matter_id,a.created_at,a.rowid""")
        for row in rows:
            item = items.setdefault(row["code"], {"count": 0})
            if not row["method"]:
                continue
            # Attribute the next independent attempt to the PREVIOUS method.
            # No cross-topic, same-day or rewritten-question comparisons.
            if (item["count"] and item["day"] < row["local_day"] and item["question"] == row["question"]):
                previous = item["playbookId"]
                method = methods.setdefault(previous, {"playbookId": previous, "retests": 0, "independent": 0})
                method["retests"] += 1
                method["independent"] += int(row["result"] == "independent")
            item.update(count=item["count"]+1, day=row["local_day"], lastAt=row["created_at"],
                        playbookId=row["method"], question=row["question"], result=row["result"])
        return {"ok": True, "items": items, "methods": list(methods.values())}
