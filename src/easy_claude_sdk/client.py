"""EasyClaude: run Claude Agent SDK sessions in Docker containers, with sessions in Postgres.

    async with EasyClaude(database_url, anthropic_api_key=...) as ec:
        s = await ec.start(spec, "do the thing", metadata={"job": "42"})
        s = await ec.wait(s.session_id)
        for m in await ec.messages(s.session_id): ...

Postgres holds both the Claude transcripts (via the SDK SessionStore interface, see store.py)
and the orchestration state (tables easy_claude_sessions / easy_claude_runs).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable

import asyncpg
from claude_agent_sdk import (
    SDKSessionInfo,
    SessionMessage,
    delete_session_via_store,
    get_session_info_from_store,
    get_session_messages_from_store,
)

from .docker import ContainerOutcome, Docker
from ._protocol import EXIT_STARTUP_FAILED
from .spec import AgentSpec
from .store import PostgresSessionStore, asyncpg_dsn, ensure_schema

log = logging.getLogger("easy_claude_sdk")

SCHEMA = """
CREATE TABLE IF NOT EXISTS easy_claude_sessions (
    session_id     UUID PRIMARY KEY,
    spec           JSONB NOT NULL,
    metadata       JSONB NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL,
    runs           INTEGER NOT NULL DEFAULT 0,
    total_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS easy_claude_sessions_status ON easy_claude_sessions (status);
CREATE INDEX IF NOT EXISTS easy_claude_sessions_metadata ON easy_claude_sessions USING gin (metadata);

CREATE TABLE IF NOT EXISTS easy_claude_runs (
    session_id  UUID NOT NULL REFERENCES easy_claude_sessions ON DELETE CASCADE,
    run         INTEGER NOT NULL,
    container   TEXT NOT NULL,
    prompt      TEXT NOT NULL,
    status      TEXT NOT NULL,          -- running | stopping | completed | failed | stopped
    exit_code   INTEGER,
    result      JSONB,                  -- the SDK ResultMessage, or the runner's error record
    error       TEXT,
    stderr_tail TEXT,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    PRIMARY KEY (session_id, run)
);
"""

ACTIVE = ("pending", "running", "stopping")


class EasyClaudeError(Exception):
    pass


class SessionNotFound(EasyClaudeError):
    pass


class SessionBusy(EasyClaudeError):
    pass


@dataclass
class Run:
    session_id: uuid.UUID
    run: int
    container: str
    prompt: str
    status: str
    exit_code: int | None
    result: dict | None
    error: str | None
    stderr_tail: str | None
    started_at: datetime
    finished_at: datetime | None


@dataclass
class Session:
    session_id: uuid.UUID
    status: str  # pending | running | stopping | completed | failed | stopped
    spec: AgentSpec
    metadata: dict[str, Any]
    runs: int
    total_cost_usd: float
    created_at: datetime
    updated_at: datetime
    last_run: Run | None

    @property
    def result_text(self) -> str | None:
        r = self.last_run.result if self.last_run else None
        return r.get("result") if r and r.get("type") == "result" else None

    @property
    def error(self) -> str | None:
        return self.last_run.error if self.last_run else None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


OnFinish = Callable[[Session], Awaitable[None] | None]


class EasyClaude:
    def __init__(
        self,
        database_url: str,
        *,
        anthropic_api_key: str | None = None,
        claude_code_oauth_token: str | None = None,
        container_database_url: str | None = None,
        docker: Docker | None = None,
        on_finish: OnFinish | None = None,
        stop_timeout: int = 20,
    ):
        """
        database_url: Postgres URL used here (plain or ``postgresql+asyncpg://``). A unix socket
            works too, e.g. ``postgresql://user@/db?host=/var/run/postgresql``.
        container_database_url: how session containers reach the same database, if different
            (default: database_url; with network="host" a localhost URL works in both places).
            For a unix socket, also mount its directory via AgentSpec.mounts.
        anthropic_api_key / claude_code_oauth_token: exactly one; handed to each container in
            its payload file, never stored in Postgres.
        on_finish: called (sync or async) with the Session after each run ends.
        """
        if bool(anthropic_api_key) == bool(claude_code_oauth_token):
            raise ValueError("pass exactly one of anthropic_api_key or claude_code_oauth_token")
        self._dsn = asyncpg_dsn(database_url)
        self._container_dsn = asyncpg_dsn(container_database_url or database_url)
        self._credential = (
            {"ANTHROPIC_API_KEY": anthropic_api_key} if anthropic_api_key
            else {"CLAUDE_CODE_OAUTH_TOKEN": claude_code_oauth_token}
        )
        self.docker = docker or Docker()
        self._on_finish = on_finish
        self._stop_timeout = stop_timeout
        self._pool: asyncpg.Pool | None = None
        self.store: PostgresSessionStore | None = None
        self._watchers: dict[uuid.UUID, asyncio.Task] = {}

    # --- lifecycle --------------------------------------------------------------------------
    async def setup(self, reattach: bool = True) -> "EasyClaude":
        """Connect, create tables, and (by default) resume tracking runs left from a previous
        process. Containers keep running when this process exits."""
        self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=10)
        await ensure_schema(self._pool, "easy_claude_schema", SCHEMA)
        self.store = PostgresSessionStore(pool=self._pool)
        await self.store.pool()
        if reattach:
            await self._reattach()
        return self

    async def close(self) -> None:
        for t in self._watchers.values():
            t.cancel()
        self._watchers.clear()
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def __aenter__(self) -> "EasyClaude":
        return await self.setup()

    async def __aexit__(self, *exc) -> None:
        await self.close()

    # --- running ----------------------------------------------------------------------------
    async def start(self, spec: AgentSpec, prompt: str, *, metadata: dict[str, Any] | None = None,
                    session_id: uuid.UUID | None = None, max_turns: int | None = None) -> Session:
        """Start a new session in a new container. Returns once the container is running."""
        sid = session_id or uuid.uuid4()
        await self._pool.execute(
            "INSERT INTO easy_claude_sessions (session_id, spec, metadata, status, runs) "
            "VALUES ($1, $2::jsonb, $3::jsonb, 'pending', 1)",
            sid, json.dumps(spec.to_dict()), json.dumps(metadata or {}),
        )
        await self._launch(sid, 1, spec, prompt, resume=False, max_turns=max_turns)
        return await self.get(sid)

    async def resume(self, session_id: uuid.UUID, prompt: str, *, max_turns: int | None = None) -> Session:
        """Continue a finished session in a new container with the same spec. The SDK loads the
        transcript from Postgres."""
        row = await self._pool.fetchrow(
            "UPDATE easy_claude_sessions SET status='pending', runs=runs+1, updated_at=now() "
            "WHERE session_id=$1 AND status <> ALL($2::text[]) RETURNING runs, spec",
            session_id, list(ACTIVE),
        )
        if row is None:
            s = await self.get(session_id)  # raises SessionNotFound
            raise SessionBusy(f"session {session_id} is {s.status}")
        spec = AgentSpec.from_dict(json.loads(row["spec"]))
        await self._launch(session_id, row["runs"], spec, prompt, resume=True, max_turns=max_turns)
        return await self.get(session_id)

    async def stop(self, session_id: uuid.UUID) -> Session:
        s = await self.get(session_id)
        if s.status not in ("running", "stopping") or s.last_run is None:
            raise SessionBusy(f"session {session_id} is {s.status}")
        await self._pool.execute(
            "UPDATE easy_claude_runs SET status='stopping' WHERE session_id=$1 AND run=$2",
            session_id, s.last_run.run)
        await self._set_session_status(session_id, "stopping")
        await self.docker.stop(s.last_run.container, self._stop_timeout)
        return await self.get(session_id)

    async def wait(self, session_id: uuid.UUID, timeout: float | None = None,
                   poll_interval: float = 2.0) -> Session:
        """Wait until the session's current run has finished."""
        async def _wait():
            while True:
                task = self._watchers.get(session_id)
                if task is not None:
                    await asyncio.shield(task)
                s = await self.get(session_id)
                if s.status not in ACTIVE:
                    return s
                await asyncio.sleep(poll_interval)  # tracked by another process
        return await asyncio.wait_for(_wait(), timeout)

    async def delete(self, session_id: uuid.UUID) -> None:
        """Delete a finished session: its tracking rows and its stored transcript."""
        s = await self.get(session_id)
        if s.status in ACTIVE:
            raise SessionBusy(f"session {session_id} is {s.status}")
        await delete_session_via_store(self.store, str(session_id), directory=s.spec.workdir)
        await self._pool.execute("DELETE FROM easy_claude_sessions WHERE session_id=$1", session_id)

    # --- reading ----------------------------------------------------------------------------
    async def get(self, session_id: uuid.UUID) -> Session:
        row = await self._pool.fetchrow("SELECT * FROM easy_claude_sessions WHERE session_id=$1", session_id)
        if row is None:
            raise SessionNotFound(str(session_id))
        run = await self._pool.fetchrow(
            "SELECT * FROM easy_claude_runs WHERE session_id=$1 ORDER BY run DESC LIMIT 1", session_id)
        return _session(row, run)

    async def list_sessions(self, *, status: str | None = None, metadata: dict[str, Any] | None = None,
                            limit: int = 100, offset: int = 0) -> list[Session]:
        """Newest first. ``metadata`` filters by containment (e.g. {"job": "42"})."""
        rows = await self._pool.fetch(
            """SELECT s.*, to_jsonb(r) AS last_run FROM easy_claude_sessions s
               LEFT JOIN LATERAL (SELECT * FROM easy_claude_runs WHERE session_id = s.session_id
                                  ORDER BY run DESC LIMIT 1) r ON true
               WHERE ($1::text IS NULL OR s.status = $1) AND s.metadata @> $2::jsonb
               ORDER BY s.created_at DESC LIMIT $3 OFFSET $4""",
            status, json.dumps(metadata or {}), limit, offset,
        )
        return [_session(r, json.loads(r["last_run"]) if r["last_run"] else None) for r in rows]

    async def runs(self, session_id: uuid.UUID) -> list[Run]:
        rows = await self._pool.fetch(
            "SELECT * FROM easy_claude_runs WHERE session_id=$1 ORDER BY run", session_id)
        return [_run(r) for r in rows]

    async def messages(self, session_id: uuid.UUID, *, offset: int = 0,
                       limit: int | None = None) -> list[SessionMessage]:
        """The Claude transcript (user/assistant messages), read from the store. Live while the
        session runs."""
        s = await self.get(session_id)
        return await get_session_messages_from_store(
            self.store, str(session_id), directory=s.spec.workdir, limit=limit, offset=offset)

    async def session_info(self, session_id: uuid.UUID) -> SDKSessionInfo | None:
        s = await self.get(session_id)
        return await get_session_info_from_store(self.store, str(session_id), directory=s.spec.workdir)

    # --- internals --------------------------------------------------------------------------
    @staticmethod
    def container_name(session_id: uuid.UUID, run: int) -> str:
        return f"easy-claude-{session_id}-r{run}"

    async def _launch(self, sid: uuid.UUID, run: int, spec: AgentSpec, prompt: str,
                      resume: bool, max_turns: int | None) -> None:
        name = self.container_name(sid, run)
        await self._pool.execute(
            "INSERT INTO easy_claude_runs (session_id, run, container, prompt, status) "
            "VALUES ($1, $2, $3, $4, 'running')", sid, run, name, prompt)
        payload = {
            "session_id": str(sid), "resume": resume, "prompt": prompt, "max_turns": max_turns,
            "spec": spec.to_dict(), "database_url": self._container_dsn,
            "credential": self._credential,
        }
        try:
            await self.docker.launch(name, spec, payload,
                                     labels={"easy_claude.session": str(sid), "easy_claude.run": str(run)})
        except Exception as exc:
            await self._record(sid, run, ContainerOutcome(None, None, ""), launch_error=str(exc))
            raise
        await self._set_session_status(sid, "running")
        self._watch(sid, run, name)

    def _watch(self, sid: uuid.UUID, run: int, name: str) -> None:
        task = asyncio.create_task(self._follow(sid, run, name))
        self._watchers[sid] = task

        def done(t: asyncio.Task):
            if self._watchers.get(sid) is t:
                del self._watchers[sid]
            if not t.cancelled() and t.exception():
                log.error("watcher for %s run %s failed", sid, run, exc_info=t.exception())
        task.add_done_callback(done)

    async def _follow(self, sid: uuid.UUID, run: int, name: str) -> None:
        outcome = await self.docker.follow(name)
        await self._record(sid, run, outcome)
        await self.docker.remove(name)
        if self._on_finish:
            res = self._on_finish(await self.get(sid))
            if asyncio.iscoroutine(res):
                await res

    async def _record(self, sid: uuid.UUID, run: int, outcome: ContainerOutcome,
                      launch_error: str | None = None) -> None:
        result = outcome.result or {}
        is_result = result.get("type") == "result"
        async with self._pool.acquire() as conn, conn.transaction():
            prev = await conn.fetchval(
                "SELECT status FROM easy_claude_runs WHERE session_id=$1 AND run=$2 FOR UPDATE", sid, run)
            if launch_error:
                status, error = "failed", f"launch failed: {launch_error}"
            elif prev == "stopping":
                status, error = "stopped", None
            elif is_result and not result.get("is_error") and outcome.exit_code == 0:
                status, error = "completed", None
            elif is_result:
                status, error = "failed", f"claude result: {result.get('subtype')}"
            elif outcome.exit_code == EXIT_STARTUP_FAILED or result.get("stage") == "startup":
                status, error = "failed", result.get("error") or "startup script failed"
            else:
                status = "failed"
                error = result.get("error") or f"container exited ({outcome.exit_code}) without a result"
            await conn.execute(
                """UPDATE easy_claude_runs SET status=$3, exit_code=$4, result=$5::jsonb, error=$6,
                   stderr_tail=$7, finished_at=now() WHERE session_id=$1 AND run=$2""",
                sid, run, status, outcome.exit_code, json.dumps(result) if result else None,
                error, outcome.stderr_tail or None)
            await conn.execute(
                """UPDATE easy_claude_sessions SET status=$3, updated_at=now(),
                   total_cost_usd = total_cost_usd + $4 WHERE session_id=$1 AND runs=$2""",
                sid, run, status, float(result.get("total_cost_usd") or 0) if is_result else 0.0)

    async def _set_session_status(self, sid: uuid.UUID, status: str) -> None:
        await self._pool.execute(
            "UPDATE easy_claude_sessions SET status=$2, updated_at=now() WHERE session_id=$1", sid, status)

    async def _reattach(self) -> None:
        rows = await self._pool.fetch(
            """SELECT r.session_id, r.run, r.container FROM easy_claude_runs r
               JOIN easy_claude_sessions s ON s.session_id = r.session_id AND s.runs = r.run
               WHERE r.status IN ('running', 'stopping')""")
        for r in rows:
            if r["session_id"] in self._watchers:
                continue
            if await self.docker.container_exists(r["container"]):
                log.info("reattaching to %s", r["container"])
                self._watch(r["session_id"], r["run"], r["container"])
            else:
                await self._record(r["session_id"], r["run"], ContainerOutcome(None, None, ""),
                                   launch_error="container disappeared while untracked")


def _run(r) -> Run:
    r = dict(r)
    if isinstance(r.get("result"), str):
        r["result"] = json.loads(r["result"])
    for k in ("started_at", "finished_at"):
        if isinstance(r.get(k), str):
            r[k] = datetime.fromisoformat(r[k])
    if isinstance(r.get("session_id"), str):
        r["session_id"] = uuid.UUID(r["session_id"])
    return Run(**{f.name: r.get(f.name) for f in dataclasses.fields(Run)})


def _session(row, run) -> Session:
    return Session(
        session_id=row["session_id"], status=row["status"],
        spec=AgentSpec.from_dict(json.loads(row["spec"])), metadata=json.loads(row["metadata"]),
        runs=row["runs"], total_cost_usd=row["total_cost_usd"],
        created_at=row["created_at"], updated_at=row["updated_at"],
        last_run=_run(run) if run else None,
    )
