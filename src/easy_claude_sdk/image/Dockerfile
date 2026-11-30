# easy_claude base image. Session images are built FROM this and add their own tools.
# Built by easy_claude_sdk.images.build_base_image(), which supplies the build context
# (this file + the easy_claude_sdk package) and the SDK version used on the client side.
FROM ubuntu:24.04

ARG CLAUDE_AGENT_SDK_VERSION
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash ca-certificates curl git gnupg python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Docker CLI, used when AgentSpec.docker_socket=True (the daemon is the host's).
RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" \
        > /etc/apt/sources.list.d/docker.list \
    && apt-get update && apt-get install -y --no-install-recommends docker-ce-cli \
    && rm -rf /var/lib/apt/lists/*

# Runner environment. The Agent SDK wheel bundles the claude binary. Pinned to the client's SDK
# version so the session store format matches on both sides.
RUN python3 -m venv /opt/easy_claude \
    && /opt/easy_claude/bin/pip install --no-cache-dir \
        "claude-agent-sdk==${CLAUDE_AGENT_SDK_VERSION}" asyncpg
COPY easy_claude_sdk /opt/easy_claude/src/easy_claude_sdk
ENV PYTHONPATH=/opt/easy_claude/src

# Payload drop point (written with `docker cp`), and a HOME any uid can use.
RUN mkdir -p /easy_claude /home/claude && chmod 0755 /easy_claude && chmod 1777 /home/claude
ENV HOME=/home/claude

ENTRYPOINT ["/opt/easy_claude/bin/python", "-m", "easy_claude_sdk.runner"]
