import subprocess

import httpx

from switchyard import subtest


def test_subscription_check_reports_pass_and_fail(monkeypatch, capsys):
    """Stand-in CLIs send what the real ones send; Claude succeeds, Codex is refused upstream."""
    def fake_cli(cmd, env, **kwargs):
        if cmd[0].endswith("claude"):
            assert "--strict-mcp-config" in cmd
            r = httpx.post(env["ANTHROPIC_BASE_URL"] + "/v1/messages", json={"model": "claude-haiku-4-5"},
                           headers={"authorization": "Bearer login-token",
                                    "x-api-key": env["ANTHROPIC_CUSTOM_HEADERS"].split(": ")[1]}, trust_env=False)
        else:
            assert "model_provider=switchyard" in cmd
            r = None
        ok = r is not None and r.status_code == 200
        return subprocess.CompletedProcess(cmd, 0 if ok else 1, stdout="OK" if ok else "denied", stderr="")

    def upstream(request):
        assert request.headers["authorization"] == "Bearer login-token"
        return httpx.Response(200, json={"usage": {"input_tokens": 5, "output_tokens": 2}})

    monkeypatch.setattr(subtest.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(subtest.subprocess, "run", fake_cli)
    assert subtest.run(transport=httpx.MockTransport(upstream)) == 1
    out = capsys.readouterr().out
    assert "PASS  Claude Code" in out and "(7 tokens)" in out
    assert "FAIL  Codex" in out
