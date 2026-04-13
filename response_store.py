# =============================================================================
# response_store.py
# SQLite-backed store for candidate interview transcripts.
# Written by screening_chat_server.py; read by hiring_workflow.py (Agent 4).
# =============================================================================

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional

logger = logging.getLogger("response_store")

DB_PATH = Path(os.getenv("RESPONSE_DB_PATH", "./interview_responses.db"))


# =============================================================================
# DB SETUP
# =============================================================================

def init_db(path: Path = DB_PATH) -> None:
    """Create tables if they don't exist.  Safe to call multiple times."""
    with _connect(path) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS transcripts (
                candidate_id    TEXT PRIMARY KEY,
                role_id         TEXT NOT NULL,
                candidate_name  TEXT,
                status          TEXT NOT NULL DEFAULT 'in_progress',
                transcript_json TEXT NOT NULL DEFAULT '[]',
                summary         TEXT,
                started_at      TEXT,
                completed_at    TEXT
            );
        """)
    logger.info("response_store: DB ready at %s", path)


@contextmanager
def _connect(path: Path = DB_PATH) -> Generator[sqlite3.Connection, None, None]:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# =============================================================================
# WRITE OPERATIONS
# =============================================================================

def upsert_transcript(
    candidate_id:   str,
    role_id:        str,
    candidate_name: str,
    messages:       List[Dict[str, str]],   # [{"role": "agent"|"candidate", "text": str}, ...]
    status:         str = "in_progress",
    summary:        str = "",
    path:           Path = DB_PATH,
) -> None:
    """
    Insert or update the interview transcript for a candidate.
    Call with status='completed' when the interview finishes.
    """
    now = datetime.now(timezone.utc).isoformat()
    transcript_json = json.dumps(messages, ensure_ascii=False)

    with _connect(path) as conn:
        existing = conn.execute(
            "SELECT started_at FROM transcripts WHERE candidate_id = ?",
            (candidate_id,)
        ).fetchone()

        if existing:
            completed_at = now if status == "completed" else None
            conn.execute(
                """
                UPDATE transcripts
                SET role_id=?, candidate_name=?, status=?, transcript_json=?,
                    summary=?, completed_at=COALESCE(?, completed_at)
                WHERE candidate_id=?
                """,
                (role_id, candidate_name, status, transcript_json,
                 summary, completed_at, candidate_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO transcripts
                  (candidate_id, role_id, candidate_name, status,
                   transcript_json, summary, started_at, completed_at)
                VALUES (?,?,?,?,?,?,?,?)
                """,
                (candidate_id, role_id, candidate_name, status,
                 transcript_json, summary, now,
                 now if status == "completed" else None),
            )

    logger.info("response_store: upserted candidate=%s status=%s", candidate_id, status)


# =============================================================================
# READ OPERATIONS
# =============================================================================

def get_transcript(candidate_id: str, path: Path = DB_PATH) -> Optional[Dict[str, Any]]:
    """
    Return full transcript record for a candidate, or None if not found.

    Shape:
      {
        "candidate_id":   str,
        "role_id":        str,
        "candidate_name": str,
        "status":         "in_progress" | "completed",
        "messages":       [{"role": str, "text": str}, ...],
        "full_text":      str,   # all candidate answers concatenated
        "summary":        str,
        "started_at":     str,
        "completed_at":   str | None
      }
    """
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT * FROM transcripts WHERE candidate_id = ?",
            (candidate_id,)
        ).fetchone()

    if row is None:
        return None

    messages: List[Dict[str, str]] = json.loads(row["transcript_json"])
    full_text = "\n\n".join(
        f"[{m['role'].upper()}]: {m['text']}"
        for m in messages
    )
    candidate_answers = "\n\n".join(
        m["text"] for m in messages if m["role"] == "candidate"
    )

    return {
        "candidate_id":   row["candidate_id"],
        "role_id":        row["role_id"],
        "candidate_name": row["candidate_name"],
        "status":         row["status"],
        "messages":       messages,
        "full_text":      full_text,
        "candidate_answers": candidate_answers,
        "summary":        row["summary"] or "",
        "started_at":     row["started_at"],
        "completed_at":   row["completed_at"],
    }


def list_completed(role_id: Optional[str] = None,
                   path: Path = DB_PATH) -> List[Dict[str, Any]]:
    """Return all completed transcripts, optionally filtered by role_id."""
    with _connect(path) as conn:
        if role_id:
            rows = conn.execute(
                "SELECT * FROM transcripts WHERE status='completed' AND role_id=?",
                (role_id,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM transcripts WHERE status='completed'"
            ).fetchall()

    return [
        {
            "candidate_id":   r["candidate_id"],
            "role_id":        r["role_id"],
            "candidate_name": r["candidate_name"],
            "completed_at":   r["completed_at"],
        }
        for r in rows
    ]
