from claude_agent_sdk.testing.session_store_conformance import run_session_store_conformance

from conftest import DB_URL, needs_db
from easy_claude_sdk import PostgresSessionStore


@needs_db
async def test_conformance():
    stores = []

    async def fresh():
        s = PostgresSessionStore(DB_URL)
        stores.append(s)
        pool = await s.pool()
        await pool.execute("TRUNCATE claude_session_entries, claude_session_summaries")
        return s

    try:
        await run_session_store_conformance(fresh)
    finally:
        for s in stores:
            await s.close()


@needs_db
async def test_nul_and_unicode_roundtrip():
    """Tool output from binaries can contain NULs; they must survive a round trip."""
    s = PostgresSessionStore(DB_URL)
    try:
        key = {"project_key": "nul-test", "session_id": "0b6c1d1e-2f3a-4b5c-8d9e-0f1a2b3c4d5e"}
        await s.delete(key)
        entry = {"type": "user", "uuid": "u1", "message": {"content": "ELF\x00\x01\x02 \u2603 \U0001F600\x00end"}}
        await s.append(key, [entry])
        await s.append(key, [entry])  # retried batch: deduplicated by uuid
        assert await s.load(key) == [entry]
        await s.delete(key)
    finally:
        await s.close()
