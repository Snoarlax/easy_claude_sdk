import io
import json
import os
import tarfile

from easy_claude_sdk import AgentSpec, Docker, Mount
from easy_claude_sdk.docker import RUNNER_PYTHON, _payload_tar


def test_create_args(tmp_path):
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    spec = AgentSpec(image="img:1", workdir="/w", mounts=[Mount("/w")], docker_socket=True,
                     extra_docker_args=["--cpus", "2"])
    args = Docker(socket=str(sock)).create_args("c1", spec, {"k": "v"})
    assert args[:2] == ["create", "--name"]
    assert ["--entrypoint", RUNNER_PYTHON] == args[args.index("--entrypoint"):args.index("--entrypoint") + 2]
    assert f"{sock}:{sock}" in args and "/w:/w" in args and "--group-add" in args
    assert args[-3:] == ["img:1", "-m", "easy_claude_sdk.runner"]
    assert "-u" in args and args[args.index("-u") + 1] == f"{os.getuid()}:{os.getgid()}"


def test_payload_tar_is_private_to_container_user():
    raw = _payload_tar({"credential": {"ANTHROPIC_API_KEY": "secret"}}, "1234:5678")
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        (m,) = tar.getmembers()
        assert (m.name, m.uid, m.gid, m.mode) == ("payload.json", 1234, 5678, 0o400)
        assert json.load(tar.extractfile(m))["credential"]["ANTHROPIC_API_KEY"] == "secret"
