"""Client lifecycle against a real Postgres and a fake docker CLI (no containers, no Claude)."""
import json
import os
import stat
import textwrap
import uuid

import pytest

from conftest import DB_URL, needs_db
from easy_claude_sdk import AgentSpec, Docker, EasyClaude, Mount, SessionBusy, StartupScript

FAKE_DOCKER = textwrap.dedent("""\
    #!/bin/bash
    log="$FAKE_DOCKER_DIR/calls.log"; echo "$*" >> "$log"
    case "$1" in
      create) exit 0;;
      cp) cat > "$FAKE_DOCKER_DIR/payload.tar";;
      start) exit 0;;
      logs) echo "startup noise" >&2
            echo 'EASY_CLAUDE_RESULT {"type":"result","subtype":"success","is_error":false,"result":"ok","num_turns":3,"total_cost_usd":0.25}';;
      wait) echo 0;;
      *) exit 0;;
    esac
""")


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    path = tmp_path / "docker"
    path.write_text(FAKE_DOCKER)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(tmp_path))
    return Docker(docker_bin=str(path))


@needs_db
async def test_lifecycle(tmp_path, fake_docker):
    finished = []
    spec = AgentSpec(image="img", workdir=str(tmp_path), mounts=[Mount(str(tmp_path))],
                     startup_scripts=[StartupScript("echo setup")])
    async with EasyClaude(DB_URL, anthropic_api_key="sk-secret", docker=fake_docker,
                          on_finish=finished.append) as ec:
        tag = uuid.uuid4().hex
        s = await ec.start(spec, "hello", metadata={"test": tag})
        s = await ec.wait(s.session_id, timeout=10)
        assert s.status == "completed" and s.result_text == "ok" and s.total_cost_usd == 0.25
        assert "startup noise" in s.last_run.stderr_tail
        assert finished and finished[0].session_id == s.session_id

        s = await ec.resume(s.session_id, "again")
        s = await ec.wait(s.session_id, timeout=10)
        assert s.runs == 2 and s.total_cost_usd == 0.5
        assert [r.prompt for r in await ec.runs(s.session_id)] == ["hello", "again"]
        assert [x.session_id for x in await ec.list_sessions(metadata={"test": tag})] == [s.session_id]

        calls = (tmp_path / "calls.log").read_text()
        assert "sk-secret" not in calls  # credential only travels in the payload file
        await ec.delete(s.session_id)
        assert await ec.list_sessions(metadata={"test": tag}) == []

