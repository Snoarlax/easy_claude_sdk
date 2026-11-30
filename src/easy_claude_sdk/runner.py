"""In-container entrypoint: ``python -m easy_claude_sdk.runner``.

Reads the run payload the client copied into the container (PAYLOAD_PATH), runs the startup
scripts, then runs the Claude Agent SDK session with the Postgres session store. The transcript
goes to Postgres; stdout carries one ``EASY_CLAUDE_RESULT <json>`` line with the outcome.
Startup script output is sent to stderr so stdout stays machine-readable.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import tempfile

from easy_claude_sdk import _protocol
from easy_claude_sdk._protocol import (
    EXIT_CLAUDE_ERROR, EXIT_OK, EXIT_RUNNER_ERROR, EXIT_STARTUP_FAILED, RESULT_PREFIX,
)

PAYLOAD_PATH = _protocol.PAYLOAD_PATH


def emit(obj: dict) -> None:
    sys.stdout.write(RESULT_PREFIX + json.dumps(obj, default=str) + "\n")
    sys.stdout.flush()


def run_startup_scripts(scripts: list[dict], workdir: str) -> bool:
    for i, script in enumerate(scripts):
        name = script.get("name") or f"startup-{i}"
        print(f"[easy_claude] startup script {i}: {name}", file=sys.stderr, flush=True)
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script["content"], name],
            cwd=workdir, stdout=2,  # fd 2: keep stdout for the result line only
        )
        if proc.returncode != 0:
            emit({"type": "error", "stage": "startup", "script": name,
                  "error": f"startup script {name!r} exited {proc.returncode}"})
            return False
    return True


def build_options(payload: dict, store):
    from claude_agent_sdk import ClaudeAgentOptions

    spec = payload["spec"]
    if spec.get("system_prompt") is None:
        system_prompt = {"type": "preset", "preset": "claude_code"}
    elif spec.get("system_prompt_mode") == "replace":
        system_prompt = spec["system_prompt"]
    else:
        system_prompt = {"type": "preset", "preset": "claude_code", "append": spec["system_prompt"]}

    sid = payload["session_id"]
    return ClaudeAgentOptions(
        cwd=spec["workdir"],
        system_prompt=system_prompt,
        permission_mode=spec.get("permission_mode") or "bypassPermissions",
        model=spec.get("model") or None,
        max_turns=payload.get("max_turns") or spec.get("max_turns") or None,
        allowed_tools=spec.get("allowed_tools") or [],
        disallowed_tools=spec.get("disallowed_tools") or [],
        setting_sources=[],  # ignore settings files in mounted directories
        session_store=store,
        session_store_flush="eager",  # transcript is visible in Postgres while the run is live
        **({"resume": sid} if payload.get("resume") else {"session_id": sid}),
    )


async def run_claude(payload: dict) -> int:
    from claude_agent_sdk import MirrorErrorMessage, ResultMessage, query

    from easy_claude_sdk.store import PostgresSessionStore

    store = PostgresSessionStore(payload["database_url"])
    rc = EXIT_CLAUDE_ERROR
    got_result = False
    try:
        async for message in query(prompt=payload["prompt"], options=build_options(payload, store)):
            if isinstance(message, ResultMessage):
                emit({"type": "result", **dataclasses.asdict(message)})
                got_result = True
                rc = EXIT_CLAUDE_ERROR if message.is_error else EXIT_OK
            elif isinstance(message, MirrorErrorMessage):
                print(f"[easy_claude] session store mirror error: {message}", file=sys.stderr, flush=True)
    except Exception as exc:
        emit({"type": "error", "stage": "claude", "error": f"{type(exc).__name__}: {exc}"})
        rc = EXIT_CLAUDE_ERROR
    finally:
        await store.close()
    if not got_result and rc == EXIT_OK:
        rc = EXIT_CLAUDE_ERROR
    return rc


def main() -> int:
    try:
        with open(PAYLOAD_PATH) as f:
            payload = json.load(f)
        spec = payload["spec"]
        os.environ.update(spec.get("env") or {})
        os.chdir(spec["workdir"])
    except Exception as exc:
        emit({"type": "error", "stage": "payload", "error": f"{type(exc).__name__}: {exc}"})
        return EXIT_RUNNER_ERROR

    if not run_startup_scripts(spec.get("startup_scripts") or [], spec["workdir"]):
        return EXIT_STARTUP_FAILED

    # Claude Code refuses a temp dir it doesn't own; mounts under /tmp make Docker create
    # root-owned parents there. Give it a private one unless the spec chose one.
    if "CLAUDE_CODE_TMPDIR" not in os.environ:
        os.environ["CLAUDE_CODE_TMPDIR"] = tempfile.mkdtemp(prefix="claude-", dir=os.path.expanduser("~"))

    # Only now expose the credential, so startup scripts never see it.
    os.environ.update(payload["credential"])
    return asyncio.run(run_claude(payload))


if __name__ == "__main__":
    sys.exit(main())
