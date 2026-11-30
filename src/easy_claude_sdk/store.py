"""Postgres implementation of the Claude Agent SDK ``SessionStore`` interface.

Passed to ``ClaudeAgentOptions(session_store=...)`` by the in-container runner, so every session
transcript (including subagent transcripts) is mirrored into Postgres and resumes load from
Postgres. The host-side client uses the same class with the SDK's ``*_from_store`` helpers.

Implements every protocol method (append, load, list_sessions, list_session_summaries, delete,
list_subkeys); check it with ``claude_agent_sdk.testing.run_session_store_conformance``
(tests/test_store_conformance.py).

Tables (created on first use):
  claude_session_entries   one row per transcript line, in append order
  claude_session_summaries one SDK-maintained summary per main transcript
"""
from __future__ import annotations

import asyncio
import json

import asyncpg
from claude_agent_sdk import fold_session_summary

SCHEMA = """
CREATE TABLE IF NOT EXISTS claude_session_entries (
    id          BIGSERIAL PRIMARY KEY,
    project_key TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    subpath     TEXT NOT NULL DEFAULT '',          -- '' = main transcript
    uuid        TEXT,
    entry       JSON NOT NULL,                     -- JSON, not JSONB: JSONB rejects NUL characters,
                                                   -- which tool output (binaries) can contain
    stored_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS claude_session_entries_key
    ON claude_session_entries (project_key, session_id, subpath, id);
-- entries with a uuid are idempotent (the SDK retries failed batches)
CREATE UNIQUE INDEX IF NOT EXISTS claude_session_entries_uuid
    ON claude_session_entries (project_key, session_id, subpath, uuid) WHERE uuid IS NOT NULL;

CREATE TABLE IF NOT EXISTS claude_session_summaries (
    project_key TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    summary     JSON NOT NULL,                     -- SessionSummaryEntry, stored verbatim
    PRIMARY KEY (project_key, session_id)
);
"""

_EPOCH_MS = "(extract(epoch from {col}) * 1000)::bigint"


async def ensure_schema(pool: asyncpg.Pool, lock_name: str, ddl: str) -> None:
    """Run idempotent DDL under an advisory lock (several processes may start at once)."""
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock(hashtext($1))", lock_name)
        try:
            await conn.execute(ddl)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(hashtext($1))", lock_name)


def asyncpg_dsn(url: str) -> str:
    """Accept SQLAlchemy-style URLs (postgresql+asyncpg://) as well as plain ones."""
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


class PostgresSessionStore:
    def __init__(self, dsn: str | None = None, pool: asyncpg.Pool | None = None):
        """Give a DSN (the store owns its pool) or an existing pool (the caller owns it)."""
        if dsn is None and pool is None:
            raise ValueError("PostgresSessionStore needs a dsn or a pool")
        self._dsn = asyncpg_dsn(dsn) if dsn else None
        self._pool = pool
        self._owns_pool = pool is None
        self._schema_ready = False
        self._lock = asyncio.Lock()

    async def pool(self) -> asyncpg.Pool:
        async with self._lock:
            if self._pool is None:
                self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
            if not self._schema_ready:
                await ensure_schema(self._pool, "claude_session_store_schema", SCHEMA)
                self._schema_ready = True
            return self._pool

    async def close(self) -> None:
        if self._pool is not None and self._owns_pool:
            await self._pool.close()
        self._pool = None if self._owns_pool else self._pool

    # --- required ----------------------------------------------------------------------------
    async def append(self, key, entries) -> None:
        if not entries:
            return
        pk, sid, sub = key["project_key"], key["session_id"], key.get("subpath") or ""
        pool = await self.pool()
        async with pool.acquire() as conn, conn.transaction():
            if not sub:
                # serialise read-fold-write of the summary for this session
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))", pk, sid)
            await conn.executemany(
                """INSERT INTO claude_session_entries (project_key, session_id, subpath, uuid, entry)
                   VALUES ($1, $2, $3, $4, $5::json) ON CONFLICT DO NOTHING""",
                [(pk, sid, sub, e.get("uuid"), json.dumps(e)) for e in entries],
            )
            if not sub:
                prev = await conn.fetchval(
                    "SELECT summary FROM claude_session_summaries WHERE project_key=$1 AND session_id=$2",
                    pk, sid,
                )
                folded = fold_session_summary(json.loads(prev) if prev else None, key, entries)
                # stamp with the same clock list_sessions() reports (entries' stored_at)
                folded["mtime"] = await conn.fetchval(
                    f"SELECT {_EPOCH_MS.format(col='max(stored_at)')} FROM claude_session_entries "
                    "WHERE project_key=$1 AND session_id=$2 AND subpath=''", pk, sid,
                )
                await conn.execute(
                    """INSERT INTO claude_session_summaries (project_key, session_id, summary)
                       VALUES ($1, $2, $3::json)
                       ON CONFLICT (project_key, session_id) DO UPDATE SET summary = EXCLUDED.summary""",
                    pk, sid, json.dumps(folded),
                )

    async def load(self, key):
        pool = await self.pool()
        rows = await pool.fetch(
            """SELECT entry FROM claude_session_entries
               WHERE project_key=$1 AND session_id=$2 AND subpath=$3 ORDER BY id""",
            key["project_key"], key["session_id"], key.get("subpath") or "",
        )
        return [json.loads(r["entry"]) for r in rows] if rows else None

    # --- optional ----------------------------------------------------------------------------
    async def list_sessions(self, project_key: str):
        pool = await self.pool()
        rows = await pool.fetch(
            f"""SELECT session_id, {_EPOCH_MS.format(col='max(stored_at)')} AS mtime
                FROM claude_session_entries WHERE project_key=$1 AND subpath=''
                GROUP BY session_id""",
            project_key,
        )
        return [{"session_id": r["session_id"], "mtime": r["mtime"]} for r in rows]

    async def list_session_summaries(self, project_key: str):
        pool = await self.pool()
        rows = await pool.fetch(
            "SELECT summary FROM claude_session_summaries WHERE project_key=$1", project_key
        )
        return [json.loads(r["summary"]) for r in rows]

    async def delete(self, key) -> None:
        pk, sid, sub = key["project_key"], key["session_id"], key.get("subpath")
        pool = await self.pool()
        async with pool.acquire() as conn, conn.transaction():
            if sub:  # one subagent transcript only
                await conn.execute(
                    "DELETE FROM claude_session_entries WHERE project_key=$1 AND session_id=$2 AND subpath=$3",
                    pk, sid, sub,
                )
            else:  # main transcript cascades to subkeys and summary
                await conn.execute(
                    "DELETE FROM claude_session_entries WHERE project_key=$1 AND session_id=$2", pk, sid
                )
                await conn.execute(
                    "DELETE FROM claude_session_summaries WHERE project_key=$1 AND session_id=$2", pk, sid
                )

    async def list_subkeys(self, key) -> list[str]:
        pool = await self.pool()
        rows = await pool.fetch(
            """SELECT DISTINCT subpath FROM claude_session_entries
               WHERE project_key=$1 AND session_id=$2 AND subpath <> ''""",
            key["project_key"], key["session_id"],
        )
        return [r["subpath"] for r in rows]
