"""easy_claude_sdk: run Claude Agent SDK sessions in Docker containers, stored in Postgres.

You provide the database, the image, the prompt, startup scripts and mounts; the library does
the Agent SDK wiring (Postgres SessionStore, in-container runner, resume, tracking).
"""
from ._version import __version__
from .client import EasyClaude, EasyClaudeError, Run, Session, SessionBusy, SessionNotFound
from .docker import Docker, DockerError
from .images import BASE_IMAGE, build_base_image, ensure_image
from .spec import DEFAULT_MODEL, AgentSpec, Mount, StartupScript
from .store import PostgresSessionStore

__all__ = [
    "__version__", "EasyClaude", "EasyClaudeError", "Session", "Run", "SessionBusy", "SessionNotFound",
    "AgentSpec", "Mount", "StartupScript", "DEFAULT_MODEL", "PostgresSessionStore",
    "Docker", "DockerError", "BASE_IMAGE", "build_base_image", "ensure_image",
]
