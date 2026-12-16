"""SQLite persistence: schema, connection, write lock, and `emit()`.

Two invariants carry most of the weight of this file:

1. **SQLite is the source of truth; the in-memory queue is a nice-to-have.**
   `emit()` persists the row *before* publishing it. A dropped subscriber
   therefore loses nothing -- reconnect replays from the DB. Browser-refresh
   survival is free rather than a feature.

2. **Logs go to disk, never into a blob column.** A benchmark log can be
   megabytes; `artifacts` stores path + size + sha256.

One connection, one asyncio write lock, `--workers 1`. There is no second writer,
so this is not a simplification we will regret.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from typing import Any

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id            TEXT PRIMARY KEY,
    created_at        REAL NOT NULL,
    updated_at        REAL NOT NULL,

    mode              TEXT NOT NULL DEFAULT 'analyze',   -- analyze | fix
    state             TEXT NOT NULL DEFAULT 'QUEUED',

    -- Intake. `intake_kind` is one of jira | jql | text.
    intake_kind       TEXT NOT NULL DEFAULT 'text',
    ticket_key        TEXT,
    ticket_url        TEXT,
    ticket_text       TEXT,
    ticket_claims     TEXT,          -- JSON list, extracted BEFORE any evidence exists

    -- Operator overrides, prefilled and editable so a demo cannot go off-script.
    model_dir         TEXT,
    make_target       TEXT,

    -- Isolation
    repo_head         TEXT,
    branch            TEXT,
    worktree_path     TEXT,
    session_id        TEXT,          -- captured for post-mortem `claude --resume` only

    -- Denormalised verdict + rubric: cheap list queries, no join, no extra tables.
    in_scope          INTEGER,
    verdict           TEXT,          -- FIXABLE | INSUFFICIENT_INFO | HUMAN_REQUIRED
    verdict_reason    TEXT,
    sev_reproducibility     INTEGER,
    sev_blast_radius        INTEGER,
    sev_test_coverage       INTEGER,
    sev_external_dependency INTEGER,
    sev_diff_size           INTEGER,
    sev_total               INTEGER,
    ai_fixable        INTEGER,

    fingerprint       TEXT,          -- JSON, deterministic, non-agent
    divergence        TEXT,          -- JSON list, computed join -- never model-authored

    cost_usd          REAL NOT NULL DEFAULT 0.0,
    pr_url            TEXT,
    error             TEXT
);

CREATE TABLE IF NOT EXISTS phases (
    phase_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    key         TEXT NOT NULL,       -- intake | fingerprint | reproduce | analyze | ...
    status      TEXT NOT NULL,       -- running | ok | failed | skipped
    started_at  REAL NOT NULL,
    ended_at    REAL,
    model       TEXT,
    num_turns   INTEGER,
    cost_usd    REAL NOT NULL DEFAULT 0.0,
    session_id  TEXT,
    stop_reason TEXT,                -- e.g. policy_thrash, max_turns, budget
    result_json TEXT,                -- parsed fenced JSON block
    raw_tail    TEXT                 -- always stored, so a parse failure is debuggable
);
CREATE INDEX IF NOT EXISTS idx_phases_run ON phases(run_id);

-- `seq` is GLOBAL autoincrement, not per-run. That makes Last-Event-ID resume
-- trivially correct: "give me everything after N" is one indexed range scan.
CREATE TABLE IF NOT EXISTS events (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    phase   TEXT,
    type    TEXT NOT NULL,
    ts      REAL NOT NULL,
    data    TEXT NOT NULL            -- JSON object
);
CREATE INDEX IF NOT EXISTS idx_events_run_seq ON events(run_id, seq);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    phase       TEXT,
    kind        TEXT NOT NULL,       -- log | diff | patch | report | fingerprint
    name        TEXT NOT NULL,
    path        TEXT NOT NULL,       -- on disk under data/runs/<run_id>/
    size        INTEGER NOT NULL,
    sha256      TEXT,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);
"""

_conn: sqlite3.Connection | None = None
_write_lock: asyncio.Lock | None = None


def connect() -> sqlite3.Connection:
    """Open (once) and return the process-wide connection."""
    global _conn
    if _conn is not None:
        return _conn

    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA)
    conn.commit()
    _conn = conn
    return conn


def write_lock() -> asyncio.Lock:
    """Lazily created so importing this module does not require a running loop."""
    global _write_lock
    if _write_lock is None:
        _write_lock = asyncio.Lock()
    return _write_lock


def close() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None


# --- Runs --------------------------------------------------------------------


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


async def create_run(**fields: Any) -> str:
    """Insert a QUEUED run and return its id."""
    run_id = fields.pop("run_id", None) or new_run_id()
    now = time.time()
    cols = {"run_id": run_id, "created_at": now, "updated_at": now, **fields}
    placeholders = ", ".join("?" * len(cols))
    sql = f"INSERT INTO runs ({', '.join(cols)}) VALUES ({placeholders})"
    conn = connect()
    async with write_lock():
        conn.execute(sql, list(cols.values()))
        conn.commit()
    return run_id


async def update_run(run_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = time.time()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn = connect()
    async with write_lock():
        conn.execute(f"UPDATE runs SET {sets} WHERE run_id = ?", [*fields.values(), run_id])
        conn.commit()


def get_run(run_id: str) -> sqlite3.Row | None:
    return connect().execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()


async def reconcile_orphans() -> list[str]:
    """Fail any run left mid-flight by a previous process.

    The run registry is in memory, so a restart loses every task handle while the
    DB still says RUNNING. Without this, a killed process leaves rows that spin
    forever in the UI and hold a verdict nobody will ever write. Called once at
    startup, before anything can subscribe.
    """
    conn = connect()
    rows = conn.execute(
        "SELECT run_id FROM runs WHERE state IN ('QUEUED','RUNNING','PUBLISHING',"
        "'AWAITING_APPROVAL')"
    ).fetchall()
    orphans = [r["run_id"] for r in rows]
    if orphans:
        async with write_lock():
            conn.executemany(
                "UPDATE runs SET state='FAILED', error=?, updated_at=? WHERE run_id=?",
                [("interrupted: the server restarted while this run was in flight",
                  time.time(), rid) for rid in orphans],
            )
            conn.commit()
    return orphans


def list_runs(limit: int = 50) -> list[sqlite3.Row]:
    return connect().execute(
        "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()


# --- Phases ------------------------------------------------------------------


async def start_phase(run_id: str, key: str, model: str | None = None) -> int:
    conn = connect()
    async with write_lock():
        cur = conn.execute(
            "INSERT INTO phases (run_id, key, status, started_at, model) VALUES (?,?,?,?,?)",
            (run_id, key, "running", time.time(), model),
        )
        conn.commit()
        return int(cur.lastrowid)


async def end_phase(phase_id: int, status: str, **fields: Any) -> None:
    fields["status"] = status
    fields["ended_at"] = time.time()
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn = connect()
    async with write_lock():
        conn.execute(f"UPDATE phases SET {sets} WHERE phase_id = ?", [*fields.values(), phase_id])
        conn.commit()


def list_phases(run_id: str) -> list[sqlite3.Row]:
    return connect().execute(
        "SELECT * FROM phases WHERE run_id = ? ORDER BY phase_id", (run_id,)
    ).fetchall()


# --- Events ------------------------------------------------------------------


async def insert_event(run_id: str, type_: str, data: dict, phase: str | None = None) -> dict:
    """Persist one event and return it with its global `seq` filled in."""
    ts = time.time()
    payload = json.dumps(data, default=str)
    conn = connect()
    async with write_lock():
        cur = conn.execute(
            "INSERT INTO events (run_id, phase, type, ts, data) VALUES (?,?,?,?,?)",
            (run_id, phase, type_, ts, payload),
        )
        conn.commit()
        seq = int(cur.lastrowid)
    return {"seq": seq, "run_id": run_id, "phase": phase, "type": type_, "ts": ts, "data": data}


def events_since(run_id: str, after_seq: int = 0) -> list[dict]:
    rows = connect().execute(
        "SELECT * FROM events WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, after_seq)
    ).fetchall()
    return [
        {
            "seq": r["seq"],
            "run_id": r["run_id"],
            "phase": r["phase"],
            "type": r["type"],
            "ts": r["ts"],
            "data": json.loads(r["data"]),
        }
        for r in rows
    ]


# --- Artifacts ---------------------------------------------------------------


async def add_artifact(
    run_id: str,
    kind: str,
    name: str,
    path: str,
    size: int,
    sha256: str | None = None,
    phase: str | None = None,
) -> int:
    conn = connect()
    async with write_lock():
        cur = conn.execute(
            "INSERT INTO artifacts (run_id, phase, kind, name, path, size, sha256, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (run_id, phase, kind, name, path, size, sha256, time.time()),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_artifacts(run_id: str) -> list[sqlite3.Row]:
    return connect().execute(
        "SELECT * FROM artifacts WHERE run_id = ? ORDER BY artifact_id", (run_id,)
    ).fetchall()
