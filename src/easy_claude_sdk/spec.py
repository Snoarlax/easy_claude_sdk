"""What a session runs: the container it runs in, what is mounted, what runs first, and how Claude
is configured. Plain dataclasses, JSON-serialisable, so a spec is stored with its session and a
resume only needs a new prompt."""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class Mount:
    """A bind mount into the session container.

    ``source`` is a path on the Docker *host* (it is handed to the host daemon as is). ``target``
    defaults to the same path, which is what you want when tools inside the container hand
    paths back to the host daemon (Docker-outside-of-Docker).
    """

    source: str
    target: str | None = None
    read_only: bool = False

    def docker_arg(self) -> str:
        arg = f"{self.source}:{self.target or self.source}"
        return arg + ":ro" if self.read_only else arg


@dataclass
class StartupScript:
    """A bash script run inside the container before Claude starts (``bash -euo pipefail``),
    in ``AgentSpec.workdir`` with ``AgentSpec.env``. Scripts run in order on every run
    (start and each resume); a non-zero exit fails the run before Claude starts. Their output
    goes to the run's stderr tail. The Claude credential is not in their environment."""

    content: str
    name: str = "startup"

    @classmethod
    def from_file(cls, path: str | Path) -> "StartupScript":
        p = Path(path)
        return cls(content=p.read_text(), name=p.name)


@dataclass
class AgentSpec:
    image: str
    """Image to run. Must be built FROM the easy_claude base image (see images.py)."""

    workdir: str
    """Claude's working directory inside the container. Also the Claude session store's
    project key, so keep it stable for a given app."""

    system_prompt: str | None = None
    """Extra system prompt. Appended to the Claude Code preset unless system_prompt_mode is
    "replace"."""
    system_prompt_mode: Literal["append", "replace"] = "append"

    mounts: list[Mount] = field(default_factory=list)
    startup_scripts: list[StartupScript] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    """Environment for startup scripts and Claude (not secrets: specs are stored in Postgres)."""

    model: str | None = DEFAULT_MODEL
    max_turns: int | None = None
    permission_mode: str = "bypassPermissions"
    """Unattended runs default to bypassPermissions; the container is the boundary."""
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)

    docker_socket: bool = False
    """Mount the host Docker socket (and add its group) so the container can use Docker."""
    network: str = "host"
    """Docker network. "host" lets the container reach a Postgres on the host's localhost."""
    user: str | None = None
    """``uid:gid`` to run as. Default: the uid:gid of the process using the library."""
    extra_docker_args: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AgentSpec":
        d = dict(d)
        d["mounts"] = [Mount(**m) for m in d.get("mounts", [])]
        d["startup_scripts"] = [StartupScript(**s) for s in d.get("startup_scripts", [])]
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})
