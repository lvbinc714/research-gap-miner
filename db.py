"""SQLite 存储层：schema、连接与常用读写。

零第三方依赖；每个请求/线程独立连接，WAL 模式，便于后台分析线程与 HTTP 线程并存。
"""
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.abspath(os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data"))
DB_PATH = os.path.join(DATA_DIR, "app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL DEFAULT 'quick',
    status TEXT NOT NULL DEFAULT 'uploaded',
    stage TEXT DEFAULT '',
    progress REAL NOT NULL DEFAULT 0,
    current_file TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    uploaded INTEGER NOT NULL DEFAULT 0,
    valid INTEGER NOT NULL DEFAULT 0,
    unique_count INTEGER NOT NULL DEFAULT 0,
    analyzed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    duplicate INTEGER NOT NULL DEFAULT 0,
    error TEXT DEFAULT '',
    warning TEXT DEFAULT '',
    canceled INTEGER NOT NULL DEFAULT 0,
    demo INTEGER NOT NULL DEFAULT 0,
    llm_mode TEXT DEFAULT '',
    llm_model TEXT DEFAULT '',
    confirmed_at TEXT DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    llm_calls INTEGER NOT NULL DEFAULT 0,
    cost_cny REAL NOT NULL DEFAULT 0,
    cost_limit_cny REAL NOT NULL DEFAULT 0,
    cost_limit_hit INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS papers (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    original_name TEXT NOT NULL,
    title TEXT DEFAULT '',
    authors TEXT DEFAULT '',
    year INTEGER,
    language TEXT DEFAULT '',
    page_count INTEGER NOT NULL DEFAULT 0,
    analyzed_pages INTEGER NOT NULL DEFAULT 0,
    parse_status TEXT NOT NULL DEFAULT 'pending',
    error TEXT DEFAULT '',
    duplicate_of TEXT DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    doi TEXT DEFAULT '',
    file_path TEXT DEFAULT '',
    mtime REAL NOT NULL DEFAULT 0,
    text_chars INTEGER NOT NULL DEFAULT 0,
    text_quality TEXT NOT NULL DEFAULT 'ok',
    quality_note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_papers_batch ON papers(batch_id);
CREATE TABLE IF NOT EXISTS pages (
    paper_id TEXT NOT NULL,
    page_index INTEGER NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    printed_page TEXT DEFAULT '',
    PRIMARY KEY (paper_id, page_index)
);
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    field TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    quote TEXT NOT NULL DEFAULT '',
    page_index INTEGER NOT NULL DEFAULT 1,
    page_end INTEGER NOT NULL DEFAULT 1,
    printed_page TEXT DEFAULT '',
    paragraph_index INTEGER,
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    edited INTEGER NOT NULL DEFAULT 0,
    edit_history TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_batch ON evidence(batch_id);
CREATE INDEX IF NOT EXISTS idx_evidence_paper ON evidence(paper_id);
CREATE TABLE IF NOT EXISTS themes (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    name TEXT NOT NULL,
    paper_ids TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS gaps (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    paper_ids TEXT NOT NULL DEFAULT '[]',
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    why_gap TEXT NOT NULL DEFAULT '',
    novelty_risk TEXT NOT NULL DEFAULT 'uncertain',
    sufficiency TEXT NOT NULL DEFAULT 'sufficient',
    status TEXT NOT NULL DEFAULT 'pending',
    sort_order INTEGER NOT NULL DEFAULT 0,
    topic_template TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gaps_batch ON gaps(batch_id);
CREATE TABLE IF NOT EXISTS topics (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    research_question TEXT NOT NULL DEFAULT '',
    gap_ids TEXT NOT NULL DEFAULT '[]',
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    method_clues TEXT NOT NULL DEFAULT '',
    data_clues TEXT NOT NULL DEFAULT '',
    feasibility TEXT NOT NULL DEFAULT '',
    risks TEXT NOT NULL DEFAULT '',
    difference_from_existing TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topics_batch ON topics(batch_id);
CREATE TABLE IF NOT EXISTS exports (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    path TEXT NOT NULL,
    format TEXT NOT NULL DEFAULT 'markdown',
    created_at TEXT NOT NULL
);
"""

JSON_COLUMNS = {
    "themes": ("paper_ids",),
    "gaps": ("paper_ids", "evidence_ids"),
    "topics": ("gap_ids", "evidence_ids"),
    "evidence": ("edit_history",),
}


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix):
    return prefix + uuid.uuid4().hex[:12]


def ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(os.path.join(DATA_DIR, "uploads"), exist_ok=True)
    os.makedirs(os.path.join(DATA_DIR, "exports"), exist_ok=True)


def connect():
    ensure_data_dir()
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_columns(conn, table, columns):
    existing = {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}
    for name, declaration in columns:
        if name not in existing:
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, declaration))


def init_db():
    ensure_data_dir()
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        # 兼容旧版 DATA_DIR：补齐新增字段（只加不删）
        _ensure_columns(conn, "batches", [
            ("prompt_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("llm_calls", "INTEGER NOT NULL DEFAULT 0"),
            ("cost_cny", "REAL NOT NULL DEFAULT 0"),
            ("cost_limit_cny", "REAL NOT NULL DEFAULT 0"),
            ("cost_limit_hit", "INTEGER NOT NULL DEFAULT 0"),
        ])
        _ensure_columns(conn, "papers", [
            ("text_quality", "TEXT NOT NULL DEFAULT 'ok'"),
            ("quality_note", "TEXT NOT NULL DEFAULT ''"),
        ])
        conn.commit()
    finally:
        conn.close()


def close_quietly(conn):
    try:
        conn.close()
    except Exception:
        pass


def row_to_dict(row, table=None):
    if row is None:
        return None
    data = dict(row)
    if table in JSON_COLUMNS:
        for col in JSON_COLUMNS[table]:
            try:
                data[col] = json.loads(data.get(col) or "[]")
            except (TypeError, ValueError):
                data[col] = []
    if table == "evidence" and data.get("verification_status") == "user_edited":
        data["edited"] = 1
    return data


def fetchone(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def fetchall(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def get_batch(conn, batch_id):
    return row_to_dict(fetchone(conn, "SELECT * FROM batches WHERE id=?", (batch_id,)), "batches")


def get_paper(conn, paper_id):
    return row_to_dict(fetchone(conn, "SELECT * FROM papers WHERE id=?", (paper_id,)), "papers")


def get_evidence(conn, evidence_id):
    return row_to_dict(fetchone(conn, "SELECT * FROM evidence WHERE id=?", (evidence_id,)), "evidence")


def get_gap(conn, gap_id):
    return row_to_dict(fetchone(conn, "SELECT * FROM gaps WHERE id=?", (gap_id,)), "gaps")


def get_topic(conn, topic_id):
    return row_to_dict(fetchone(conn, "SELECT * FROM topics WHERE id=?", (topic_id,)), "topics")


def list_papers(conn, batch_id):
    rows = fetchall(conn, "SELECT * FROM papers WHERE batch_id=? ORDER BY rowid", (batch_id,))
    return [row_to_dict(r, "papers") for r in rows]


def list_pages(conn, paper_id):
    rows = fetchall(
        conn, "SELECT page_index, text, printed_page FROM pages WHERE paper_id=? ORDER BY page_index",
        (paper_id,),
    )
    return [dict(r) for r in rows]


def list_evidence(conn, batch_id):
    rows = fetchall(
        conn,
        "SELECT e.*, p.filename, p.original_name, p.title AS paper_title, p.authors, p.year, "
        "p.language, p.parse_status, p.text_quality, p.quality_note "
        "FROM evidence e JOIN papers p ON p.id=e.paper_id "
        "WHERE e.batch_id=? ORDER BY p.rowid, e.field",
        (batch_id,),
    )
    return [row_to_dict(r, "evidence") for r in rows]


def list_gaps(conn, batch_id):
    rows = fetchall(conn, "SELECT * FROM gaps WHERE batch_id=? ORDER BY sort_order, rowid", (batch_id,))
    return [row_to_dict(r, "gaps") for r in rows]


def list_topics(conn, batch_id):
    rows = fetchall(conn, "SELECT * FROM topics WHERE batch_id=? ORDER BY sort_order, rowid", (batch_id,))
    return [row_to_dict(r, "topics") for r in rows]


def list_themes(conn, batch_id):
    rows = fetchall(conn, "SELECT * FROM themes WHERE batch_id=? ORDER BY rowid", (batch_id,))
    return [row_to_dict(r, "themes") for r in rows]


def update_batch(conn, batch_id, **fields):
    if not fields:
        return
    fields["updated_at"] = utcnow()
    cols = ", ".join("%s=?" % key for key in fields)
    conn.execute("UPDATE batches SET %s WHERE id=?" % cols, tuple(fields.values()) + (batch_id,))
    conn.commit()


def insert_export(conn, batch_id, path):
    export_id = new_id("x")
    conn.execute(
        "INSERT INTO exports (id, batch_id, path, format, created_at) VALUES (?,?,?,?,?)",
        (export_id, batch_id, path, "markdown", utcnow()),
    )
    conn.commit()
    return export_id


def cleanup_old_batches(days=7):
    """返回需要清理上传目录的 (batch_id, demo) 列表。不清理已导出的 Markdown 文件。"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = connect()
    removed = []
    try:
        rows = fetchall(conn, "SELECT id, demo, created_at FROM batches WHERE created_at < ?", (cutoff,))
        for row in rows:
            batch_id, demo = row["id"], row["demo"]
            for table in ("exports", "topics", "gaps", "themes", "evidence"):
                conn.execute("DELETE FROM %s WHERE batch_id=?" % table, (batch_id,))
            conn.execute(
                "DELETE FROM pages WHERE paper_id IN (SELECT id FROM papers WHERE batch_id=?)",
                (batch_id,),
            )
            conn.execute("DELETE FROM papers WHERE batch_id=?", (batch_id,))
            conn.execute("DELETE FROM batches WHERE id=?", (batch_id,))
            removed.append((batch_id, bool(demo)))
        conn.commit()
    finally:
        conn.close()
    return removed


def delete_batch(batch_id):
    conn = connect()
    try:
        batch = get_batch(conn, batch_id)
        if not batch:
            return None
        for table in ("exports", "topics", "gaps", "themes", "evidence"):
            conn.execute("DELETE FROM %s WHERE batch_id=?" % table, (batch_id,))
        conn.execute(
            "DELETE FROM pages WHERE paper_id IN (SELECT id FROM papers WHERE batch_id=?)",
            (batch_id,),
        )
        conn.execute("DELETE FROM papers WHERE batch_id=?", (batch_id,))
        conn.execute("DELETE FROM batches WHERE id=?", (batch_id,))
        conn.commit()
        return batch
    finally:
        conn.close()


def coverage_for_papers(papers):
    uploaded = len(papers)
    valid = sum(1 for p in papers if p.get("parse_status") != "invalid")
    duplicate = sum(1 for p in papers if p.get("parse_status") == "duplicate")
    failed = sum(1 for p in papers if p.get("parse_status") == "failed")
    analyzed = sum(1 for p in papers if p.get("parse_status") in ("success", "partial"))
    unique = max(0, valid - duplicate)
    return {
        "uploaded": uploaded,
        "valid": valid,
        "unique": unique,
        "analyzed": analyzed,
        "failed": failed,
        "duplicate": duplicate,
    }
