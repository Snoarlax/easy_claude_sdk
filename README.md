# easy_claude_sdk

Run [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) sessions inside Docker
containers, with sessions stored in Postgres. You give it the database, the image, the prompt,
startup scripts and mounts. The library does the Agent SDK wiring, so each app doesn't have to
repeat it:

- **Postgres session storage:** a Postgres implementation of the SDK's `SessionStore` interface
  (`PostgresSessionStore`). Transcripts, including subagent transcripts, are written while the
  session runs, and resume loads them back from Postgres.
- **Containers:** one container per run, with your mounts, optional host Docker socket, network
  and user. The prompt, credential and database URL go in through a file copied into the
  container, never on a command line or in `docker inspect`.
- **In-container runner:** runs your startup scripts, then `query()` with the store, the
  `session_id` or `resume`, and your system prompt, model, turn limit and tool rules.
- **Tracking:** sessions and runs (status, result, cost, stderr tail, metadata) in Postgres. It
  reattaches to running containers after a restart.
- **Base image:** `easy-claude-base:<version>`, with Python, the Agent SDK (which bundles the
  `claude` binary), this package and the Docker CLI. Your images are built `FROM` it.

## Install

```bash
pip install -e /path/to/easy_claude_sdk            # add ".[test]" for the tests
```

You need a Postgres database and a Docker daemon reachable by the `docker` CLI.

## Usage

```python
import asyncio
from easy_claude_sdk import AgentSpec, EasyClaude, Mount, StartupScript, ensure_image

async def main():
    # Your image: Dockerfile starts with `ARG BASE_IMAGE` / `FROM ${BASE_IMAGE}`
    image = await ensure_image("my-agent", "./agent_image")      # builds the base first

    spec = AgentSpec(
        image=image,
        workdir="/srv/work",                       # Claude's cwd; also the transcript's project key
        mounts=[Mount("/srv/work")],               # host path, same path inside by default
        system_prompt=open("CONTEXT.md").read(),   # appended to the Claude Code preset
        startup_scripts=[StartupScript("pip install -q -r requirements.txt"),
                         StartupScript.from_file("setup.sh")],
        env={"MY_SETTING": "1"},                   # not for secrets: specs are stored
        docker_socket=False,                       # True: the container can use the host's Docker
        max_turns=200,
    )

    async with EasyClaude("postgresql://user:pw@localhost:5432/db",
                          anthropic_api_key="sk-ant-...") as ec:
        s = await ec.start(spec, "Fix the failing tests", metadata={"ticket": "123"})
        s = await ec.wait(s.session_id)
        print(s.status, s.result_text, s.total_cost_usd)

        for m in await ec.messages(s.session_id):  # transcript from the store
            print(m.type, m.message)

        s = await ec.resume(s.session_id, "Now update the changelog")  # same spec, new container
        await ec.wait(s.session_id)

asyncio.run(main())
```

### Client API (`EasyClaude`)

| Method | |
|---|---|
| `setup()` / `close()` (or `async with`) | Connect, create tables, reattach to running sessions |
| `start(spec, prompt, metadata=, session_id=, max_turns=)` | New session in a new container; returns once it's running |
| `resume(session_id, prompt, max_turns=)` | Continue a finished session (`SessionBusy` if it's running) |
| `stop(session_id)` | Stop the container; the session ends as `stopped` |
| `wait(session_id, timeout=)` | Until the current run ends; also works for runs tracked by another process |
| `get`, `list_sessions(status=, metadata=)`, `runs` | Tracking data. The `metadata` filter matches sessions containing those keys |
| `messages(session_id, offset=, limit=)`, `session_info` | Claude transcript and summary, read from the store (live while running) |
| `delete(session_id)` | Remove a finished session and its transcript |
| `on_finish=` (constructor) | Callback (sync or async) with the `Session` after each run |

Session status is `pending`, then `running` (or `stopping`), then `completed`, `failed` or
`stopped`. A run fails if a startup script exits non-zero, Claude returns an error result, or the
container exits without a result. The run's `error` and `stderr_tail` say which.

### Credentials and the database

- **Credential:** pass exactly one of `anthropic_api_key` or `claude_code_oauth_token`. It's
  put in the run's payload file and exposed to Claude only after the startup scripts have run.
  It's never stored in Postgres. Anthropic's Agent SDK docs say to use API keys; claude.ai login
  isn't allowed in products built on the SDK without approval.
- **Database URL:** `database_url` can be a TCP URL or a unix socket
  (`postgresql://user@/db?host=/var/run/postgresql`). Containers connect with
  `container_database_url`, which defaults to the same URL. That works with the default
  `network="host"`. For a socket, also mount its directory.

### Tables

| Table | Contents |
|---|---|
| `claude_session_entries`, `claude_session_summaries` | Agent SDK transcripts (the `SessionStore`) |
| `easy_claude_sessions` | Spec, metadata, status, runs, total cost |
| `easy_claude_runs` | Per run: container, prompt, status, exit code, SDK result, error, stderr tail |

### Images

`build_base_image()` builds `easy-claude-base:<library version>` from the installed package.
Inside, the Agent SDK is pinned to the version installed on the client, so both sides use the
same session format.

`ensure_image(tag, context_dir)` builds the base image, then your image if it's missing, and
passes `BASE_IMAGE` as a build argument. Keep the base image's `ENTRYPOINT`. The library also
sets it explicitly with `--entrypoint`.

## Tests

```bash
pytest                                                   # unit tests; no Postgres or Docker needed
EASY_CLAUDE_TEST_DATABASE_URL=postgresql://.../scratch pytest   # adds store conformance + client lifecycle
```

The database tests empty the store tables, so point them at a scratch database. The client test
uses a fake `docker` CLI, so it doesn't start containers or call Claude.
