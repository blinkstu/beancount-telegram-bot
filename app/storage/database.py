from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from pathlib import Path

import aiosqlite


class Database:
    def __init__(self, path: Path):
        self._path = path
        self._connection: aiosqlite.Connection | None = None

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("Database connection is not initialized.")
        return self._connection

    async def initialize(self) -> None:
        self._connection = await aiosqlite.connect(self._path)
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                username TEXT,
                chat_id TEXT NOT NULL,
                text TEXT NOT NULL,
                response TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS instructions (
                user_id TEXT PRIMARY KEY,
                instruction TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_row_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                entries TEXT NOT NULL,
                summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                telegram_message_id INTEGER,
                ledger_path TEXT,
                original_text TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                processed_at TIMESTAMP,
                prompt_message_id INTEGER,
                error_context TEXT,
                FOREIGN KEY(message_row_id) REFERENCES messages(id)
            )
            """
        )

        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS login_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                used_at TIMESTAMP
            )
            """
        )

        # Add missing columns to existing pending_entries table if they don't exist
        await self._add_column_if_not_exists("pending_entries", "prompt_message_id", "INTEGER")
        await self._add_column_if_not_exists("pending_entries", "error_context", "TEXT")
        
        await self.connection.commit()

    async def close(self) -> None:
        if self._connection:
            await self._connection.close()
            self._connection = None

    async def _add_column_if_not_exists(self, table: str, column: str, column_type: str) -> None:
        """Add a column to a table if it doesn't already exist."""
        cursor = await self.connection.execute(f"PRAGMA table_info({table})")
        columns = await cursor.fetchall()
        await cursor.close()
        
        existing_columns = {row[1] for row in columns}  # row[1] is the column name
        if column not in existing_columns:
            await self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")
            logger.info("Added column %s to table %s", column, table)

    async def create_login_token(self, user_id: str, *, ttl_seconds: int = 600) -> str:
        for _ in range(3):
            raw_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            expires_at = int(time.time()) + ttl_seconds
            try:
                await self.connection.execute(
                    """
                    INSERT INTO login_tokens (token_hash, user_id, expires_at)
                    VALUES (?, ?, ?)
                    """,
                    (token_hash, user_id, expires_at),
                )
                await self.connection.commit()
                return raw_token
            except aiosqlite.IntegrityError:
                continue
        raise RuntimeError("Failed to generate a unique login token.")

    async def consume_login_token(self, token: str) -> str | None:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        cursor = await self.connection.execute(
            """
            SELECT user_id, expires_at, used_at
            FROM login_tokens
            WHERE token_hash = ?
            """,
            (token_hash,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None

        user_id, expires_at, used_at = row
        if used_at is not None:
            return None
        if int(expires_at) < int(time.time()):
            return None

        await self.connection.execute(
            "UPDATE login_tokens SET used_at = CURRENT_TIMESTAMP WHERE token_hash = ?",
            (token_hash,),
        )
        await self.connection.commit()
        return str(user_id)

    async def log_message(
        self,
        user_id: str,
        chat_id: str,
        text: str,
        username: str | None = None,
        response: str | None = None,
    ) -> int:
        cursor = await self.connection.execute(
            """
            INSERT INTO messages (user_id, username, chat_id, text, response)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, username, chat_id, text, response),
        )
        await self.connection.commit()
        return int(cursor.lastrowid)

    async def update_message_response(self, message_id: int, response: str) -> None:
        await self.connection.execute(
            "UPDATE messages SET response = ? WHERE id = ?",
            (response, message_id),
        )
        await self.connection.commit()

    async def get_instruction(self, user_id: str) -> str | None:
        cursor = await self.connection.execute(
            "SELECT instruction FROM instructions WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row:
            return row[0]
        return None

    async def set_instruction(self, user_id: str, instruction: str) -> None:
        await self.connection.execute(
            """
            INSERT INTO instructions (user_id, instruction, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                instruction = excluded.instruction,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, instruction),
        )
        await self.connection.commit()

    async def clear_instruction(self, user_id: str) -> None:
        await self.connection.execute(
            "DELETE FROM instructions WHERE user_id = ?",
            (user_id,),
        )
        await self.connection.commit()

    async def create_pending_entry(
        self,
        *,
        message_row_id: int,
        user_id: str,
        chat_id: str,
        entries: list[str],
        summary: str | None,
        original_text: str,
        prompt_message_id: int | None = None,
        error_context: str | None = None,
    ) -> int:
        cursor = await self.connection.execute(
            """
            INSERT INTO pending_entries (
                message_row_id,
                user_id,
                chat_id,
                entries,
                summary,
                original_text,
                prompt_message_id,
                error_context
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_row_id,
                user_id,
                chat_id,
                json.dumps(entries, ensure_ascii=False),
                summary,
                original_text,
                prompt_message_id,
                error_context,
            ),
        )
        await self.connection.commit()
        return int(cursor.lastrowid)

    async def set_pending_message_id(self, pending_id: int, telegram_message_id: int) -> None:
        await self.connection.execute(
            """
            UPDATE pending_entries
            SET telegram_message_id = ?
            WHERE id = ?
            """,
            (telegram_message_id, pending_id),
        )
        await self.connection.commit()

    async def get_pending_entry(self, pending_id: int) -> dict[str, object] | None:
        cursor = await self.connection.execute(
            """
            SELECT
                id,
                message_row_id,
                user_id,
                chat_id,
                entries,
                summary,
                status,
                telegram_message_id,
                ledger_path,
                original_text,
                prompt_message_id,
                error_context
            FROM pending_entries
            WHERE id = ?
            """,
            (pending_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None

        (
            record_id,
            message_row_id,
            user_id,
            chat_id,
            entries_json,
            summary,
            status,
            telegram_message_id,
            ledger_path,
            original_text,
            prompt_message_id,
            error_context,
        ) = row

        try:
            entries = json.loads(entries_json)
        except json.JSONDecodeError:
            entries = []

        return {
            "id": int(record_id),
            "message_row_id": int(message_row_id),
            "user_id": str(user_id),
            "chat_id": str(chat_id),
            "entries": entries if isinstance(entries, list) else [],
            "summary": summary,
            "status": status,
            "telegram_message_id": telegram_message_id,
            "ledger_path": ledger_path,
            "original_text": original_text,
            "prompt_message_id": prompt_message_id,
            "error_context": error_context,
        }

    async def update_pending_entry_status(
        self,
        pending_id: int,
        status: str,
        ledger_path: str | None = None,
        error_context: str | None = None,
    ) -> None:
        await self.connection.execute(
            """
            UPDATE pending_entries
            SET status = ?,
                ledger_path = COALESCE(?, ledger_path),
                error_context = COALESCE(?, error_context),
                processed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status, ledger_path, error_context, pending_id),
        )
        await self.connection.commit()

    async def set_prompt_message_id(self, pending_id: int, prompt_message_id: int) -> None:
        await self.connection.execute(
            """
            UPDATE pending_entries
            SET prompt_message_id = ?
            WHERE id = ?
            """,
            (prompt_message_id, pending_id),
        )
        await self.connection.commit()
logger = logging.getLogger(__name__)
