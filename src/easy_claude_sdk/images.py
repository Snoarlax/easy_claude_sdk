"""Building the base image, and images derived from it."""
from __future__ import annotations

import importlib.metadata
import shutil
import tempfile
from pathlib import Path

from ._version import __version__
from .docker import Docker

PACKAGE_DIR = Path(__file__).resolve().parent
BASE_IMAGE = f"easy-claude-base:{__version__}"


def _sdk_version() -> str:
    return importlib.metadata.version("claude-agent-sdk")


async def build_base_image(tag: str = BASE_IMAGE, docker: Docker | None = None, force: bool = False) -> str:
    """Build the base image from the installed package. Skipped if the tag exists (unless force).

    The tag defaults to the library version; the Agent SDK inside is pinned to the version
    installed here.
    """
    docker = docker or Docker()
    if not force and await docker.image_exists(tag):
        return tag
    with tempfile.TemporaryDirectory() as ctx:
        shutil.copy(PACKAGE_DIR / "image" / "Dockerfile", Path(ctx) / "Dockerfile")
        shutil.copytree(PACKAGE_DIR, Path(ctx) / "easy_claude_sdk",
                        ignore=shutil.ignore_patterns("__pycache__", "image"))
        await docker.run("build", "-t", tag, "--build-arg", f"CLAUDE_AGENT_SDK_VERSION={_sdk_version()}",
                         ctx, check=True)
    return tag


async def ensure_image(tag: str, context_dir: str | Path, docker: Docker | None = None,
                       dockerfile: str | Path | None = None, force: bool = False,
                       build_args: dict[str, str] | None = None) -> str:
    """Build an app image (e.g. ``FROM easy-claude-base:<version>``) if it is missing.

    Builds the base image first. ``BASE_IMAGE`` is passed as a build arg, so a Dockerfile can
    use ``ARG BASE_IMAGE`` / ``FROM ${BASE_IMAGE}`` to follow the library version.
    """
    docker = docker or Docker()
    await build_base_image(docker=docker)
    if not force and await docker.image_exists(tag):
        return tag
    args = ["build", "-t", tag, "--build-arg", f"BASE_IMAGE={BASE_IMAGE}"]
    for k, v in (build_args or {}).items():
        args += ["--build-arg", f"{k}={v}"]
    if dockerfile:
        args += ["-f", str(dockerfile)]
    await docker.run(*args, str(context_dir), check=True)
    return tag
