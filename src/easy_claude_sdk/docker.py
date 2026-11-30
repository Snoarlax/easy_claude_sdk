"""Thin async wrapper over the docker CLI (works the same on a host or inside a container that
has the host's Docker socket mounted)."""
from __future__ import annotations

import asyncio
import io
import json
import os
import tarfile
from collections import deque
from dataclasses import dataclass

from ._protocol import PAYLOAD_PATH, RESULT_PREFIX
from .spec import AgentSpec

RUNNER_PYTHON = "/opt/easy_claude/bin/python"
STDERR_TAIL_LINES = 200


class DockerError(RuntimeError):
    pass


@dataclass
class ContainerOutcome:
    exit_code: int | None
    result: dict | None  # the runner's EASY_CLAUDE_RESULT payload
    stderr_tail: str


class Docker:
    def __init__(self, docker_bin: str = "docker", socket: str = "/var/run/docker.sock"):
        self.bin = docker_bin
        self.socket = socket

    async def run(self, *args: str, stdin: bytes | None = None, check: bool = False) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            self.bin, *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(stdin)
        rc, out_s, err_s = proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
        if check and rc != 0:
            raise DockerError(f"docker {args[0]} failed ({rc}): {err_s.strip()[-2000:]}")
        return rc, out_s, err_s

    async def image_exists(self, image: str) -> bool:
        return (await self.run("image", "inspect", image))[0] == 0

    async def container_exists(self, name: str) -> bool:
        return (await self.run("container", "inspect", name))[0] == 0

    # --- session containers -----------------------------------------------------------------
    def create_args(self, name: str, spec: AgentSpec, labels: dict[str, str]) -> list[str]:
        user = spec.user or f"{os.getuid()}:{os.getgid()}"
        args = ["create", "--name", name, "--network", spec.network, "-u", user,
                "-w", spec.workdir, "--entrypoint", RUNNER_PYTHON]
        for k, v in labels.items():
            args += ["--label", f"{k}={v}"]
        if spec.docker_socket:
            args += ["-v", f"{self.socket}:{self.socket}", "--group-add", str(os.stat(self.socket).st_gid)]
        for m in spec.mounts:
            args += ["-v", m.docker_arg()]
        args += list(spec.extra_docker_args)
        args += [spec.image, "-m", "easy_claude_sdk.runner"]
        return args

    async def launch(self, name: str, spec: AgentSpec, payload: dict, labels: dict[str, str]) -> None:
        """create -> copy payload in -> start. The payload (prompt, credential, database URL)
        goes in as a file, so no secret is on a command line or in `docker inspect`."""
        await self.run(*self.create_args(name, spec, labels), check=True)
        try:
            await self.run("cp", "-a", "-", f"{name}:{os.path.dirname(PAYLOAD_PATH)}",
                           stdin=_payload_tar(payload, spec.user), check=True)
            await self.run("start", name, check=True)
        except Exception:
            await self.run("rm", "-f", name)
            raise

    async def follow(self, name: str) -> ContainerOutcome:
        """Wait for the container to exit; collect the runner's result line and stderr tail.
        Re-reading logs is idempotent, so this also works when reattaching later."""
        proc = await asyncio.create_subprocess_exec(
            self.bin, "logs", "-f", name,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        result: dict | None = None
        tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)

        async def read_stdout():
            nonlocal result
            async for raw in proc.stdout:
                line = raw.decode(errors="replace")
                if line.startswith(RESULT_PREFIX):
                    try:
                        result = json.loads(line[len(RESULT_PREFIX):])
                    except ValueError:
                        pass
                else:
                    tail.append(line.rstrip("\n"))

        async def read_stderr():
            async for raw in proc.stderr:
                tail.append(raw.decode(errors="replace").rstrip("\n"))

        await asyncio.gather(read_stdout(), read_stderr())
        await proc.wait()
        rc, out, _ = await self.run("wait", name)
        code = out.strip()
        exit_code = int(code) if rc == 0 and code.lstrip("-").isdigit() else None
        return ContainerOutcome(exit_code, result, "\n".join(tail))

    async def stop(self, name: str, timeout: int = 20) -> None:
        await self.run("stop", "-t", str(timeout), name)

    async def remove(self, name: str) -> None:
        await self.run("rm", "-f", name)


def _payload_tar(payload: dict, user: str | None) -> bytes:
    data = json.dumps(payload).encode()
    uid_s, _, gid_s = (user or f"{os.getuid()}:{os.getgid()}").partition(":")
    info = tarfile.TarInfo(os.path.basename(PAYLOAD_PATH))
    info.size = len(data)
    if uid_s.isdigit():  # readable only by the container user
        info.uid, info.gid, info.mode = int(uid_s), int(gid_s) if gid_s.isdigit() else 0, 0o400
    else:                # named user: uid unknown here
        info.mode = 0o444
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()
