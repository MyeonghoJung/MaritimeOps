"""Conversation metadata. The existing job row is the durable message and result."""

import json
from pathlib import Path
import sqlite3
import uuid
from datetime import datetime, timezone

DEFAULT_PREFS = {
    "theme": "system",
    "text_size": "standard",
    "send_key": "enter",
    "restore_last": True,
    "interval": "자동",
    "auto_refresh": False,
}
OPTIONS = {
    "theme": ("system", "light", "dark", "dim"),
    "text_size": ("standard", "large"),
    "send_key": ("enter", "modified"),
    "interval": ("자동", "5분", "1시간", "1일"),
}
SCOPE_KEYS = ("ship_id", "voyage_id", "start_time", "end_time")


def selection(context):
    return {k: context.get(k) for k in SCOPE_KEYS}


def now():
    return datetime.now(timezone.utc).isoformat()


def title_for(text):
    clean = " ".join((text or "").split())
    return clean[:60] or "새 대화"


def initialize(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS chat_threads (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL,
            scope TEXT NOT NULL, updated TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS chat_owner ON chat_threads(owner,updated DESC);
        CREATE TABLE IF NOT EXISTS chat_turns (
            job_id TEXT PRIMARY KEY REFERENCES ui_jobs(id),
            thread_id TEXT NOT NULL REFERENCES chat_threads(id), token TEXT NOT NULL,
            UNIQUE(thread_id,token));
        CREATE TABLE IF NOT EXISTS chat_prefs (owner TEXT PRIMARY KEY, settings TEXT NOT NULL);
    """)
    # Old jobs did not record conversation membership. Preserve each as an independent entry.
    # Standalone regulation library searches (kind='search') and standalone reports stay outside chat threads.
    old = conn.execute("""SELECT id,owner,kind,created,updated,payload FROM ui_jobs
        WHERE kind NOT IN ('search', 'diagnostic')
          AND CASE WHEN json_valid(payload) THEN COALESCE(json_extract(payload, '$.standalone'), 0) ELSE 0 END = 0
          AND NOT EXISTS (SELECT 1 FROM chat_turns WHERE job_id=ui_jobs.id)
        ORDER BY created""")
    for jid, owner, kind, created, updated, raw in old:
        try:
            p = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            p = {}
        if not isinstance(p, dict):
            p = {}
        thread = "legacy-" + jid
        scope = selection(p.get("context") or {})
        title = title_for(p.get("query") or p.get("report_type") or kind)
        conn.execute(
            "INSERT OR IGNORE INTO chat_threads VALUES(?,?,?,?,?)",
            (thread, owner, title, json.dumps(scope), updated or created),
        )
        conn.execute(
            "INSERT OR IGNORE INTO chat_turns VALUES(?,?,?)", (jid, thread, jid)
        )


def threads(conn, owner, query=""):
    sql = """SELECT c.id,c.title,c.updated FROM chat_threads c WHERE c.owner=?
             AND EXISTS (
                 SELECT 1 FROM chat_turns t JOIN ui_jobs j ON j.id=t.job_id
                 WHERE t.thread_id=c.id
                   AND j.kind != 'search'
                   AND COALESCE(json_extract(j.payload, '$.standalone'), 0) = 0
             )"""
    args = [owner]
    if query.strip():
        sql += """ AND (instr(lower(c.title),lower(?)) > 0 OR EXISTS (
             SELECT 1 FROM chat_turns t JOIN ui_jobs j ON j.id=t.job_id
             WHERE t.thread_id=c.id AND j.owner=c.owner
               AND j.kind != 'search'
               AND COALESCE(json_extract(j.payload, '$.standalone'), 0) = 0 AND
             (instr(lower(json_extract(j.payload,'$.query')),lower(?))>0 OR
              instr(lower(json_extract(j.result,'$.answer')),lower(?))>0)))"""
        args += [query.strip()] * 3
    return [
        dict(id=r[0], title=r[1], updated=r[2])
        for r in conn.execute(sql + " ORDER BY c.updated DESC,c.id", args)
    ]


def get_thread(conn, owner, thread):
    row = conn.execute(
        "SELECT id,title,scope,updated FROM chat_threads WHERE owner=? AND id=?",
        (owner, thread),
    ).fetchone()
    if not row:
        raise KeyError("이 대화를 찾을 수 없습니다.")
    return dict(id=row[0], title=row[1], scope=json.loads(row[2]), updated=row[3])


def create(conn, owner, scope, thread=None):
    thread = thread or uuid.uuid4().hex
    conn.execute(
        "INSERT INTO chat_threads VALUES(?,?,?,?,?)",
        (thread, owner, "새 대화", json.dumps(selection(scope)), now()),
    )
    return get_thread(conn, owner, thread)


def turn_rows(conn, owner, thread):
    get_thread(conn, owner, thread)
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """SELECT j.* FROM chat_turns t JOIN ui_jobs j ON j.id=t.job_id
        WHERE t.thread_id=? AND j.owner=?
          AND j.kind != 'search'
          AND COALESCE(json_extract(j.payload, '$.standalone'), 0) = 0
        ORDER BY j.created,j.rowid""",
        (thread, owner),
    ).fetchall()


class ActiveConversation(Exception):
    pass


def delete_threads(conn, owner, ids):
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise ValueError("삭제할 대화를 선택해 주세요.")
    selection = json.dumps(ids)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    count = conn.execute("""SELECT count(*) FROM chat_threads
        WHERE owner=? AND id IN (SELECT value FROM json_each(?))""", (owner, selection)).fetchone()[0]
    if count != len(ids):
        raise KeyError("대화")
    jobs = conn.execute("""SELECT j.id,j.state FROM chat_turns t JOIN ui_jobs j ON j.id=t.job_id
        WHERE j.owner=? AND t.thread_id IN (SELECT value FROM json_each(?))""", (owner, selection)).fetchall()
    if any(state in {"running", "queued"} for _, state in jobs):
        raise ActiveConversation("실행 중인 대화가 포함되어 있습니다. 작업이 끝난 뒤 삭제하거나 그 대화의 선택을 해제해 주세요.")
    # Remove the underlying job as well: initialize() imports unlinked jobs at startup.
    job_ids = json.dumps([jid for jid, _ in jobs])
    conn.execute("DELETE FROM ui_audit WHERE job_id IN (SELECT value FROM json_each(?))", (job_ids,))
    conn.execute("DELETE FROM chat_turns WHERE thread_id IN (SELECT value FROM json_each(?))", (selection,))
    conn.execute("DELETE FROM ui_jobs WHERE owner=? AND id IN (SELECT value FROM json_each(?))", (owner, job_ids))
    conn.execute("DELETE FROM chat_threads WHERE owner=? AND id IN (SELECT value FROM json_each(?))", (owner, selection))
    return ids


def delete_reports(conn, owner, ids, output_dir=None):
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise ValueError("삭제할 보고서 기록을 선택해 주세요.")
    selection = json.dumps(ids)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    rows = conn.execute(
        """SELECT id, state, result FROM ui_jobs
        WHERE owner=? AND kind='report' AND id IN (SELECT value FROM json_each(?))""",
        (owner, selection),
    ).fetchall()
    if len(rows) != len(ids):
        raise KeyError("보고서 기록")
    if any(state in {"running", "queued"} for _, state, _ in rows):
        raise ActiveConversation(
            "생성 중인 보고서가 포함되어 있습니다. 작업이 끝난 뒤 삭제하거나 선택을 해제해 주세요."
        )
    linked_threads = [
        r[0]
        for r in conn.execute(
            """SELECT DISTINCT thread_id FROM chat_turns
            WHERE job_id IN (SELECT value FROM json_each(?))""",
            (selection,),
        ).fetchall()
    ]
    paths = []
    for _, _, raw_result in rows:
        if not raw_result:
            continue
        try:
            p = json.loads(raw_result).get("path")
            if p:
                paths.append(p)
        except (TypeError, ValueError):
            pass
    conn.execute(
        "DELETE FROM ui_audit WHERE job_id IN (SELECT value FROM json_each(?))",
        (selection,),
    )
    conn.execute(
        "DELETE FROM chat_turns WHERE job_id IN (SELECT value FROM json_each(?))",
        (selection,),
    )
    conn.execute(
        "DELETE FROM ui_jobs WHERE owner=? AND kind='report' AND id IN (SELECT value FROM json_each(?))",
        (owner, selection),
    )
    for tid in linked_threads:
        remaining = conn.execute(
            "SELECT count(*) FROM chat_turns WHERE thread_id=?", (tid,)
        ).fetchone()[0]
        if remaining == 0:
            conn.execute(
                "DELETE FROM chat_threads WHERE owner=? AND id=?", (owner, tid)
            )
    if output_dir is not None:
        root = Path(output_dir).resolve()
        for raw_path in paths:
            try:
                target = Path(raw_path).resolve()
                if (
                    target.is_relative_to(root)
                    and target.suffix.lower() == ".docx"
                    and target.is_file()
                ):
                    target.unlink()
            except OSError:
                pass
    return ids


def get_prefs(conn, owner):
    row = conn.execute(
        "SELECT settings FROM chat_prefs WHERE owner=?", (owner,)
    ).fetchone()
    return {**DEFAULT_PREFS, **(json.loads(row[0]) if row else {})}


def update_prefs(conn, owner, changes):
    if set(changes) - DEFAULT_PREFS.keys():
        raise ValueError("지원하지 않는 설정입니다.")
    for key, value in changes.items():
        if (key in OPTIONS and value not in OPTIONS[key]) or (
            key not in OPTIONS and type(value) is not bool
        ):
            raise ValueError("설정값을 확인해 주세요.")
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    prefs = {**get_prefs(conn, owner), **changes}
    conn.execute(
        "INSERT OR REPLACE INTO chat_prefs VALUES(?,?)", (owner, json.dumps(prefs))
    )
    return prefs
