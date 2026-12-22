import fake_upstream

LOGIN = "sk-ant-oat01-my-own-login"


def headers(key_headers, token=LOGIN):
    return {"authorization": f"Bearer {token}", "x-api-key": key_headers["Authorization"][7:],
            "anthropic-beta": "oauth-2025-04-20", "chatgpt-account-id": "acct-1"}


def test_claude_login_is_forwarded_and_router_key_is_not(app_env):
    app, client, key = app_env
    fake_upstream.CALLS.clear()
    body = {"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "yo"}]}
    client.post("/anthropic/v1/messages?beta=true", json=body, headers=headers(key))
    call = fake_upstream.CALLS[-1]
    assert (call["host"], call["path"]) == ("api.anthropic.com", "/v1/messages")
    assert call["token"] == LOGIN
    assert call["headers"]["anthropic-beta"] == "oauth-2025-04-20"
    assert "x-api-key" not in call["headers"] and "cookie" not in call["headers"]
    assert call["body"] == body
    row = app.state.db.one("SELECT * FROM requests ORDER BY id DESC")
    assert row["account_label"] == "subscription" and row["cost_usd"] == 0
    assert LOGIN not in str(app.state.db.all("SELECT * FROM requests"))


def test_codex_goes_to_chatgpt_backend(app_env):
    _, client, key = app_env
    client.post("/codex/responses", json={"model": "gpt-5", "stream": True}, headers=headers(key, "chatgpt-token"))
    call = fake_upstream.CALLS[-1]
    assert (call["host"], call["path"]) == ("chatgpt.com", "/backend-api/codex/responses")
    assert call["token"] == "chatgpt-token" and call["headers"]["chatgpt-account-id"] == "acct-1"


def test_refuses_without_router_key_or_login(app_env):
    _, client, key = app_env
    fake_upstream.CALLS.clear()
    router_key = key["Authorization"][7:]
    assert client.post("/anthropic/v1/messages", json={}, headers={"authorization": f"Bearer {LOGIN}"}).status_code == 401
    assert client.post("/anthropic/v1/messages", json={}, headers={"x-api-key": router_key}).status_code == 401
    assert client.post("/anthropic/v1/messages", json={},
                       headers={"x-api-key": router_key, "authorization": f"Bearer {router_key}"}).status_code == 401
    assert client.post("/anthropic/api/oauth/profile", json={}, headers=headers(key)).status_code == 404
    assert fake_upstream.CALLS == []
