#!/usr/bin/env python3
"""SQLite 持久化层：消息去重、多轮会话上下文、消息 ID 映射与前置备注。"""

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class BotStorage:
    def __init__(self, db_path: Path, max_history_turns: int = 12):
        self.db_path = db_path
        self.max_history_turns = max_history_turns
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS processed_messages (
                    message_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    record_id TEXT DEFAULT '',
                    company TEXT DEFAULT '',
                    role TEXT DEFAULT '',
                    last_greeting TEXT DEFAULT '',
                    jd_summary TEXT DEFAULT '',
                    history_json TEXT DEFAULT '[]',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS msg_session_map (
                    message_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_latest (
                    chat_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_notes (
                    chat_id TEXT PRIMARY KEY,
                    note TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    def seen_message(self, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return row is not None

    def mark_message(self, message_id: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO processed_messages (message_id, created_at) VALUES (?, ?)",
                (message_id, now),
            )
            self._conn.execute(
                """
                DELETE FROM processed_messages
                WHERE message_id NOT IN (
                    SELECT message_id FROM processed_messages ORDER BY created_at DESC LIMIT 2000
                )
                """
            )
            self._conn.commit()

    def _row_to_session(self, row: sqlite3.Row) -> Dict[str, Any]:
        try:
            history = json.loads(row["history_json"] or "[]")
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
        return {
            "session_id": row["session_id"],
            "chat_id": row["chat_id"],
            "record_id": row["record_id"] or "",
            "company": row["company"] or "",
            "role": row["role"] or "",
            "last_greeting": row["last_greeting"] or "",
            "jd_summary": row["jd_summary"] or "",
            "history": history,
            "updated_at": row["updated_at"],
        }

    def resolve_session(
        self,
        chat_id: str,
        reply_to: str = "",
        root_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            for ref in (reply_to, root_id):
                if not ref:
                    continue
                m = self._conn.execute(
                    "SELECT session_id FROM msg_session_map WHERE message_id = ?",
                    (ref,),
                ).fetchone()
                if m:
                    row = self._conn.execute(
                        "SELECT * FROM sessions WHERE session_id = ?",
                        (m["session_id"],),
                    ).fetchone()
                    if row:
                        return self._row_to_session(row)

            latest = self._conn.execute(
                "SELECT session_id FROM chat_latest WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            if latest:
                row = self._conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?",
                    (latest["session_id"],),
                ).fetchone()
                if row:
                    return self._row_to_session(row)
            return None

    def upsert_session(
        self,
        session_id: str,
        chat_id: str,
        msg_ids: List[str],
        record_id: Optional[str] = None,
        company: Optional[str] = None,
        role: Optional[str] = None,
        last_greeting: Optional[str] = None,
        jd_summary: Optional[str] = None,
        append_turns: Optional[List[Dict[str, str]]] = None,
    ) -> None:
        if not session_id:
            return
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()

            if row:
                cur_record_id = row["record_id"] if record_id is None else record_id
                cur_company = row["company"] if company is None else company
                cur_role = row["role"] if role is None else role
                cur_greeting = row["last_greeting"] if last_greeting is None else last_greeting
                cur_jd = row["jd_summary"] if jd_summary is None else jd_summary
                try:
                    history = json.loads(row["history_json"] or "[]")
                    if not isinstance(history, list):
                        history = []
                except Exception:
                    history = []
            else:
                cur_record_id = record_id or ""
                cur_company = company or ""
                cur_role = role or ""
                cur_greeting = last_greeting or ""
                cur_jd = jd_summary or ""
                history = []

            if append_turns:
                history.extend(append_turns)
                max_items = self.max_history_turns * 2
                if len(history) > max_items:
                    history = history[-max_items:]

            self._conn.execute(
                """
                INSERT INTO sessions (
                    session_id, chat_id, record_id, company, role,
                    last_greeting, jd_summary, history_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    record_id=excluded.record_id,
                    company=excluded.company,
                    role=excluded.role,
                    last_greeting=excluded.last_greeting,
                    jd_summary=excluded.jd_summary,
                    history_json=excluded.history_json,
                    updated_at=excluded.updated_at
                """,
                (
                    session_id,
                    chat_id,
                    cur_record_id,
                    cur_company,
                    cur_role,
                    cur_greeting,
                    cur_jd,
                    json.dumps(history, ensure_ascii=False),
                    now,
                ),
            )

            if chat_id:
                self._conn.execute(
                    """
                    INSERT INTO chat_latest (chat_id, session_id, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        session_id=excluded.session_id,
                        updated_at=excluded.updated_at
                    """,
                    (chat_id, session_id, now),
                )

            for mid in msg_ids:
                if mid:
                    self._conn.execute(
                        """
                        INSERT INTO msg_session_map (message_id, session_id, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(message_id) DO UPDATE SET
                            session_id=excluded.session_id,
                            created_at=excluded.created_at
                        """,
                        (mid, session_id, now),
                    )
            self._conn.commit()

    def bind_messages(self, session_id: str, msg_ids: List[str]) -> None:
        if not session_id:
            return
        now = time.time()
        with self._lock:
            for mid in msg_ids:
                if mid:
                    self._conn.execute(
                        """
                        INSERT INTO msg_session_map (message_id, session_id, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(message_id) DO UPDATE SET
                            session_id=excluded.session_id,
                            created_at=excluded.created_at
                        """,
                        (mid, session_id, now),
                    )
            self._conn.commit()

    def set_pending_note(self, chat_id: str, note: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_notes (chat_id, note, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    note=excluded.note,
                    created_at=excluded.created_at
                """,
                (chat_id, note, time.time()),
            )
            self._conn.commit()

    def pop_pending_note(self, chat_id: str, ttl_seconds: int = 600) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT note, created_at FROM pending_notes WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            self._conn.execute("DELETE FROM pending_notes WHERE chat_id = ?", (chat_id,))
            self._conn.commit()
            if not row:
                return ""
            if time.time() - float(row["created_at"]) <= ttl_seconds:
                return str(row["note"] or "")
            return ""

    def clear_pending_note(self, chat_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM pending_notes WHERE chat_id = ?", (chat_id,))
            self._conn.commit()

    def get_any_chat_id(self) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_id FROM chat_latest ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            return str(row["chat_id"]) if row else ""
