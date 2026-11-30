from easy_claude_sdk import AgentSpec, Mount, StartupScript


def test_roundtrip(tmp_path):
    f = tmp_path / "setup.sh"
    f.write_text("echo hi\n")
    spec = AgentSpec(image="img", workdir="/w", mounts=[Mount("/w"), Mount("/data", "/d", read_only=True)],
                     startup_scripts=[StartupScript.from_file(f), StartupScript("true")], env={"A": "1"})
    again = AgentSpec.from_dict(spec.to_dict())
    assert again == spec
    assert again.startup_scripts[0].name == "setup.sh"


def test_mount_args():
    assert Mount("/w").docker_arg() == "/w:/w"
    assert Mount("/a", "/b", read_only=True).docker_arg() == "/a:/b:ro"


def test_from_dict_ignores_unknown_keys():
    assert AgentSpec.from_dict({"image": "i", "workdir": "/w", "future_field": 1}).image == "i"
