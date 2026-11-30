import json

import easy_claude_sdk.runner as runner
from easy_claude_sdk import AgentSpec, StartupScript


def payload(tmp_path, scripts, **kw):
    spec = AgentSpec(image="i", workdir=str(tmp_path), startup_scripts=scripts, env={"MY_VAR": "v"}, **kw)
    return {"session_id": "0b6c1d1e-2f3a-4b5c-8d9e-0f1a2b3c4d5e", "resume": False, "prompt": "p",
            "spec": spec.to_dict(), "database_url": "postgresql://x/y",
            "credential": {"ANTHROPIC_API_KEY": "sk-secret"}}


def run_main(tmp_path, monkeypatch, capsys, p):
    f = tmp_path / "payload.json"
    f.write_text(json.dumps(p))
    monkeypatch.setattr(runner, "PAYLOAD_PATH", str(f))
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = {}

    async def fake_run_claude(pl):
        import os
        seen["key"] = os.environ.get("ANTHROPIC_API_KEY")
        return 0
    monkeypatch.setattr(runner, "run_claude", fake_run_claude)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    rc = runner.main()
    out = [json.loads(l[len(runner.RESULT_PREFIX):]) for l in capsys.readouterr().out.splitlines()
           if l.startswith(runner.RESULT_PREFIX)]
    return rc, out, seen


def test_startup_scripts_run_in_order_without_credential(tmp_path, monkeypatch, capsys):
    scripts = [StartupScript('echo "$MY_VAR" > a; echo "key=${ANTHROPIC_API_KEY:-none}" >> a', "one"),
               StartupScript("cat a > b; echo noise", "two")]
    rc, out, seen = run_main(tmp_path, monkeypatch, capsys, payload(tmp_path, scripts))
    assert rc == 0 and out == []
    assert (tmp_path / "b").read_text() == "v\nkey=none\n"
    assert seen["key"] == "sk-secret"  # exposed to Claude only after the scripts


def test_failing_startup_script_stops_the_run(tmp_path, monkeypatch, capsys):
    scripts = [StartupScript("false", "bad"), StartupScript("touch never", "after")]
    rc, out, seen = run_main(tmp_path, monkeypatch, capsys, payload(tmp_path, scripts))
    assert rc == runner.EXIT_STARTUP_FAILED
    assert out[0]["stage"] == "startup" and out[0]["script"] == "bad"
    assert not (tmp_path / "never").exists() and "key" not in seen


def test_build_options(tmp_path):
    p = payload(tmp_path, [], system_prompt="extra", max_turns=5)
    o = runner.build_options(p, store=object())
    assert o.cwd == str(tmp_path) and o.session_id == p["session_id"] and o.resume is None
    assert o.system_prompt == {"type": "preset", "preset": "claude_code", "append": "extra"}
    assert o.max_turns == 5 and o.setting_sources == [] and o.session_store_flush == "eager"
    p["resume"] = True
    p["spec"]["system_prompt_mode"] = "replace"
    o = runner.build_options(p, store=object())
    assert o.resume == p["session_id"] and o.session_id is None and o.system_prompt == "extra"
