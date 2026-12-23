import io
import json
import os
import stat
import subprocess
import sys
import time

import fake_upstream
import pytest

from switchyard import desktop, signins as mod
from switchyard.signins import plan_usage

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in CLI is a shebang script")

# Behaves like both CLIs: login prints a link, waits, then saves a sign-in in its own config folder.
FAKE = '''#!{python}
import os, sys, pathlib
args = sys.argv[1:]
claude = sys.argv[0].endswith("claude")
home = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR" if claude else "CODEX_HOME"])
saved = home / "login"
if "login" in args and "status" not in args:
    assert ("ANTHROPIC_API_KEY" if claude else "OPENAI_API_KEY") not in os.environ
    print("Local server on http://localhost:1455\\nOpen https://example.test/authorize?x=1", flush=True)
    code = sys.stdin.readline().strip()
    if code != "good":
        print("bad code"); sys.exit(1)
    saved.write_text("yes")
elif "logout" in args:
    saved.unlink(missing_ok=True)
elif claude:
    print('{{"loggedIn": %s, "email": "%s@example.test", "subscriptionType": "max"}}'
          % (str(saved.exists()).lower(), home.name))
    sys.exit(0 if saved.exists() else 1)
else:
    print("Logged in using ChatGPT" if saved.exists() else "Not logged in", file=sys.stderr)
    sys.exit(0 if saved.exists() else 1)
'''


@pytest.fixture()
def clis(tmp_path, monkeypatch):
    folder = tmp_path / "path"
    folder.mkdir()
    for name in ("claude", "codex"):
        f = folder / name
        f.write_text(FAKE.format(python=sys.executable))
        f.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")


def wait(client, signin_id, check):
    for _ in range(200):
        view = client.get(f"/api/signins/{signin_id}/login").json()
        if check(view):
            return view
        time.sleep(0.05)
    raise AssertionError(view)


def sign_in(client, cli, label, code="good"):
    r = client.post("/api/signins", json={"cli": cli, "label": label})
    assert r.status_code == 200, r.text
    i = r.json()["id"]
    assert wait(client, i, lambda v: v["url"])["url"] == "https://example.test/authorize?x=1"
    assert client.post(f"/api/signins/{i}/code", json={"code": code}).status_code == 200
    return i, wait(client, i, lambda v: v["state"] != "waiting")


def key_of(app, cli, label):
    row = app.state.signins.get(cli, label)
    return app.state.signins.box.open(row["router_key"])["key"]


def test_two_claude_and_two_chatgpt_accounts(app_env, clis):
    app, client, _ = app_env
    for cli in ("claude", "chatgpt"):
        for label in ("personal", "work"):
            assert sign_in(client, cli, label)[1]["state"] == "done"
    rows = client.get("/api/signins").json()["signins"]
    assert [(r["cli"], r["label"], r["signed_in"]) for r in rows] == [
        ("chatgpt", "personal", True), ("chatgpt", "work", True),
        ("claude", "personal", True), ("claude", "work", True)]
    assert rows[2]["identity"] == "personal@example.test · max"

    # each profile's traffic keeps its own login and is logged under its own name
    for cli, path in (("claude", "/anthropic/v1/messages"), ("chatgpt", "/codex/responses")):
        for label in ("personal", "work"):
            client.post(path, json={"model": "m"}, headers={
                "authorization": f"Bearer {cli}-{label}-token", "x-api-key": key_of(app, cli, label)})
            assert fake_upstream.CALLS[-1]["token"] == f"{cli}-{label}-token"
            assert app.state.db.one("SELECT account_label l FROM requests ORDER BY id DESC")["l"] == label
    assert "-token" not in str(app.state.db.all("SELECT * FROM signins"))


def test_failed_login_and_bad_names(app_env, clis):
    _, client, _ = app_env
    i, view = sign_in(client, "claude", "personal", code="nope")
    assert view["state"] == "failed" and "bad code" in view["error"] and "https://" not in view["error"]
    assert client.get("/api/signins").json()["signins"][0]["signed_in"] is False
    for label in ("../../etc", "a b", "", "x" * 33):
        assert client.post("/api/signins", json={"cli": "claude", "label": label}).status_code == 400
    assert client.post("/api/signins", json={"cli": "bash", "label": "x"}).status_code == 400
    client.cookies.clear()
    assert client.post("/api/signins", json={"cli": "claude", "label": "x"}).status_code == 401
    assert client.get("/api/signins").status_code == 401


def test_second_login_replaces_a_waiting_one(app_env, clis):
    _, client, _ = app_env
    first = client.post("/api/signins", json={"cli": "chatgpt", "label": "one"}).json()["id"]
    assert sign_in(client, "chatgpt", "two")[1]["state"] == "done"
    assert client.get(f"/api/signins/{first}/login").json()["state"] == "failed"


def test_profile_key_cannot_spend_api_accounts(app_env, clis):
    from conftest import add_key
    app, client, _ = app_env
    add_key(client, "openai", "paid")
    sign_in(client, "claude", "personal")
    key = key_of(app, "claude", "personal")
    r = client.post("/v1/chat/completions", headers={"authorization": f"Bearer {key}"},
                    json={"model": "openai/gpt-5", "messages": [{"role": "user", "content": "yo"}]})
    assert r.status_code >= 400
    assert client.post("/codex/responses", json={"model": "gpt-5"},
                       headers={"authorization": "Bearer t", "x-api-key": key}).status_code == 403


def test_sign_out_deletes_only_that_profile(app_env, clis):
    app, client, key = app_env
    a, _ = sign_in(client, "claude", "personal")
    sign_in(client, "claude", "work")
    s = app.state.signins
    row, other = s.get("claude", "personal"), s.get("claude", "work")
    old_key = key_of(app, "claude", "personal")
    assert client.delete(f"/api/signins/{a}").status_code == 200
    assert not s.home(row).exists() and not s.launcher(row).exists()
    assert (s.home(other) / "login").exists()
    assert client.post("/anthropic/v1/messages", json={}, headers={
        "authorization": "Bearer t", "x-api-key": old_key}).status_code == 401


def test_launch_command_and_script(app_env, clis):
    app, client, _ = app_env
    s = app.state.signins
    sign_in(client, "claude", "work")
    sign_in(client, "chatgpt", "work")
    cmd, env = s.command(s.get("claude", "work"), "http://127.0.0.1:4000", ["--resume"])
    assert cmd[1:] == ["--resume"] and env["CLAUDE_CONFIG_DIR"].endswith("profiles/claude/work")
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:4000/anthropic" and "ANTHROPIC_API_KEY" not in env
    cmd, env = s.command(s.get("chatgpt", "work"), "http://127.0.0.1:4000", ["exec", "hi"])
    assert cmd[-2:] == ["exec", "hi"] and env["CODEX_HOME"].endswith("profiles/chatgpt/work")
    script = s.launcher(s.get("claude", "work"))
    assert script.stat().st_mode & stat.S_IXUSR
    assert key_of(app, "claude", "work") not in script.read_text()
    out = subprocess.run([script], capture_output=True, text=True, cwd="/", env={"PATH": os.environ["PATH"]})
    assert "Switchyard is not running" in out.stdout


def test_plan_usage_headers():
    soon = time.time() + 1000
    claude = plan_usage("anthropic", {"anthropic-ratelimit-unified-5h-utilization": "0.96",
                                      "anthropic-ratelimit-unified-5h-reset": str(soon),
                                      "anthropic-ratelimit-unified-7d-utilization": "junk"})
    assert claude == {"5 hour": {"percent": 96.0, "resets_at": pytest.approx(soon)}}
    codex = plan_usage("openai", {"x-codex-primary-used-percent": "12", "x-codex-primary-window-minutes": "300",
                                  "x-codex-secondary-used-percent": "95", "x-codex-secondary-window-minutes": "10080"})
    assert codex["5 hour"]["percent"] == 12 and codex["weekly"]["percent"] == 95


def test_warns_at_95_but_never_switches(app_env, clis, monkeypatch):
    app, client, _ = app_env
    sign_in(client, "claude", "personal")
    sign_in(client, "claude", "work")
    s = app.state.signins
    row = s.get("claude", "personal")
    head = {"anthropic-ratelimit-unified-5h-utilization": "0.94",
            "anthropic-ratelimit-unified-5h-reset": str(time.time() + 1000)}
    s.record_usage(row["router_key_id"], "anthropic", head)
    assert client.get("/api/plan-warnings").json() == []
    s.record_usage(row["router_key_id"], "anthropic", {**head, "anthropic-ratelimit-unified-5h-utilization": "0.97"})
    assert client.get("/api/plan-warnings").json() == ["Claude 'personal' has used 97% of its 5 hour limit."]
    client.post("/anthropic/v1/messages", json={"model": "m"}, headers={
        "authorization": "Bearer personal-token", "x-api-key": key_of(app, "claude", "personal")})
    assert fake_upstream.CALLS[-1]["token"] == "personal-token"
    monkeypatch.setattr(mod.time, "time", lambda now=time.time(): now + 2000)
    assert s.warnings() == []  # the window has reset


def test_desktop_server(app_env, clis, monkeypatch):
    from conftest import add_key
    app, client, _ = app_env
    add_key(client, "openai", "paid")
    sign_in(client, "claude", "personal")
    st = app.state
    server = desktop.Server(st.settings, st.db, st.oauth, st.router, st.signins, fake_upstream.transport())
    call = lambda i, name, **args: {"jsonrpc": "2.0", "id": i, "method": "tools/call",  # noqa: E731
                                    "params": {"name": name, "arguments": args}}
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                call(3, "plan_usage"), call(4, "ask_model", prompt="yo", model="openai/gpt-5"), call(5, "nope")]
    stdin = io.TextIOWrapper(io.BytesIO("\n".join(map(json.dumps, messages)).encode()))
    raw = io.BytesIO()
    stdout = io.TextIOWrapper(raw)
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stdout", stdout)
    server.serve()
    replies = {r["id"]: r["result"] for r in map(json.loads, raw.getvalue().decode().splitlines())}
    assert replies[1]["serverInfo"]["name"] == "switchyard" and len(replies[2]["tools"]) == 3
    assert "Claude 'personal'" in replies[3]["content"][0]["text"]
    assert not replies[4]["isError"], replies[4]
    assert "account paid" in replies[4]["content"][0]["text"]
    assert replies[5]["isError"]


def test_desktop_install_keeps_other_servers(app_env, tmp_path):
    app, _, _ = app_env
    f = tmp_path / "Claude" / "claude_desktop_config.json"
    f.parent.mkdir()
    f.write_text('{"theme": "dark", "mcpServers": {"other": {"command": "x"}}}')
    desktop.install(app.state.signins, [f])
    data = json.loads(f.read_text())
    assert data["theme"] == "dark" and set(data["mcpServers"]) == {"other", "switchyard"}
    assert data["mcpServers"]["switchyard"]["args"][-2:] == ["desktop", "serve"]
    desktop.uninstall([f])
    assert set(json.loads(f.read_text())["mcpServers"]) == {"other"}
    f.write_text("{broken")
    with pytest.raises(ValueError):
        desktop.install(app.state.signins, [f])
    assert f.read_text() == "{broken"


def test_claude_first_run_setup_is_finished_only_when_signed_in(app_env, clis):
    s = app_env[0].state.signins
    row = s.ensure("claude", "work")
    config = s.home(row) / ".claude.json"
    s.command(row, "http://127.0.0.1:4000", [])
    assert not config.exists()  # not signed in: Claude Code shows its own setup

    (s.home(row) / "login").write_text("yes")
    config.write_text(json.dumps({"oauthAccount": {"id": "keep"}, "theme": "light"}))
    s.command(row, "http://127.0.0.1:4000", [])
    assert json.loads(config.read_text()) == {
        "oauthAccount": {"id": "keep"}, "theme": "light", "hasCompletedOnboarding": True}

    config.write_text("not json")
    s.command(row, "http://127.0.0.1:4000", [])
    assert config.read_text() == "not json"


def test_unfinished_claude_install_is_explained(app_env, clis, tmp_path):
    s = app_env[0].state.signins
    row = s.ensure("claude", "work")
    stub = tmp_path / "path/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
    stub.parent.mkdir(parents=True)
    stub.write_text('echo "Error: claude native binary not installed." >&2\n')
    with pytest.raises(mod.SignInError, match="not finished.*--allow-scripts"):
        s.command(row, "http://127.0.0.1:4000", [])
    assert "reinstall" in s.status(row)["problem"]
    stub.write_bytes(b"MZ the real program")
    _, env = s.command(row, "http://127.0.0.1:4000", [])
    assert env["ENABLE_TOOL_SEARCH"] == "true"
