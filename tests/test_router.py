import json

import fake_upstream
from conftest import add_key


def chat(client, headers, model, content="hi", **extra):
    return client.post("/v1/chat/completions", headers=headers,
                       json={"model": model, "messages": [{"role": "user", "content": content}], **extra})


def test_requires_router_key(app_env):
    app, client, headers = app_env
    r = client.post("/v1/chat/completions", json={"model": "auto", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"


def test_merge_two_openai_accounts_with_failover(app_env):
    """Business account is rate limited -> request lands on personal automatically."""
    app, client, headers = app_env
    add_key(client, "openai", "business", key="sk-business", tags="business", priority=1)
    add_key(client, "openai", "personal", key="sk-personal", tags="personal", priority=5)
    fake_upstream.BEHAVIOUR["sk-business"] = "429"

    r = chat(client, headers, "openai/gpt-5")
    assert r.status_code == 200, r.text
    assert r.headers["x-switchyard-account"] == "personal"
    assert r.headers["x-switchyard-attempts"] == "2"
    assert "sk-personal" in r.json()["choices"][0]["message"]["content"]

    # the business account is now cooling down, so it is tried last next time
    accs = {a["label"]: a for a in client.get("/api/accounts").json()}
    assert accs["business"]["cooldown_until"] > 0
    assert "429" in accs["business"]["last_error"]
    r2 = chat(client, headers, "openai/gpt-5")
    assert r2.headers["x-switchyard-attempts"] == "1"


def test_out_of_credit_rolls_over(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "business", key="sk-b", priority=1)
    add_key(client, "anthropic", "personal-claude", key="sk-ant", priority=2)
    fake_upstream.BEHAVIOUR["sk-b"] = "402"
    client.put("/api/settings", json={"fallbacks": {"openai/gpt-5": ["anthropic/claude-*sonnet*"]}})
    r = chat(client, headers, "openai/gpt-5")
    assert r.status_code == 200
    assert r.headers["x-switchyard-provider"] == "anthropic"


def test_all_fail_reports_attempts(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "a", key="sk-a")
    add_key(client, "openai", "b", key="sk-b2")
    fake_upstream.BEHAVIOUR.update({"sk-a": "429", "sk-b2": "429"})
    r = chat(client, headers, "openai/gpt-5")
    assert r.status_code == 429
    assert len(r.json()["error"]["attempts"]) == 2


def test_bad_request_does_not_burn_other_accounts(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "a", key="sk-a")
    add_key(client, "openai", "b", key="sk-b")
    fake_upstream.BEHAVIOUR["sk-a"] = "400"
    r = chat(client, headers, "openai/gpt-5")
    assert r.status_code == 400
    assert sum(1 for c in fake_upstream.CALLS if c["path"].endswith("chat/completions")) == 1


def test_pin_and_tag_routing(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "business", key="sk-bus", tags="business", priority=1)
    add_key(client, "openai", "personal", key="sk-per", tags="personal", priority=5)
    assert chat(client, headers, "@personal/openai/gpt-5").headers["x-switchyard-account"] == "personal"
    assert chat(client, headers, "#personal/openai/gpt-5").headers["x-switchyard-account"] == "personal"
    assert chat(client, headers, "#business/gpt-5").headers["x-switchyard-account"] == "business"


def test_router_key_limited_to_tag(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "business", key="sk-bus", tags="business", priority=1)
    add_key(client, "openai", "personal", key="sk-per", tags="personal", priority=5)
    key = client.post("/api/keys", json={"name": "games pc", "allowed_tags": "personal"}).json()["key"]
    r = chat(client, {"Authorization": f"Bearer {key}"}, "openai/gpt-5")
    assert r.headers["x-switchyard-account"] == "personal"
    ids = [m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]]
    assert "openai/gpt-5" in ids


def test_budget_skips_account(app_env):
    app, client, headers = app_env
    a = add_key(client, "openrouter", "capped", key="sk-or-1", priority=1, monthly_budget=0.0004)
    add_key(client, "openrouter", "backup", key="sk-or-2", priority=2)
    r1 = chat(client, headers, "openrouter/openai/gpt-5")
    assert r1.headers["x-switchyard-account"] == "capped"  # exact cost 0.00042 is now over 0.0004
    r2 = chat(client, headers, "openrouter/openai/gpt-5")
    assert r2.headers["x-switchyard-account"] == "backup"
    usage = client.get("/api/usage").json()
    assert usage["totals"]["requests"] == 2
    assert round(usage["totals"]["cost"], 5) == 0.00084


def test_auto_router_tiers(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "oa", key="sk-oa")
    add_key(client, "anthropic", "ant", key="sk-ant")
    add_key(client, "google", "gem", key="AIza-fake")

    fast = client.get("/api/route", params={"model": "auto", "prompt": "what's 2+2"}).json()
    assert fast["tier"] == "fast"
    assert fast["attempts"][0]["model"] in ("gemini-2.5-flash", "gpt-5-nano", "claude-haiku-4-5")
    assert all("tts" not in a["model"] and "realtime" not in a["model"] for a in fast["attempts"])

    code = client.get("/api/route", params={"model": "auto", "prompt": "```py\ndef f(): pass\n``` fix this bug"}).json()
    assert code["tier"] == "code"
    assert code["attempts"][0]["provider"] == "anthropic"

    hard = client.get("/api/route", params={"model": "auto", "prompt":
                      "Prove step by step why this theorem holds and analyze the tradeoffs in depth"}).json()
    assert hard["tier"] == "smart"
    assert hard["attempts"][0]["model"] == "claude-opus-4-1"

    r = chat(client, headers, "auto", "hey")
    assert r.status_code == 200
    assert "auto" in r.headers["x-switchyard-route"]


def test_alias_and_bare_model(app_env):
    app, client, headers = app_env
    add_key(client, "openrouter", "or", key="sk-or")
    add_key(client, "anthropic", "ant", key="sk-ant")
    r = chat(client, headers, "claude")
    assert r.headers["x-switchyard-provider"] == "anthropic"
    r = chat(client, headers, "gpt-5")  # only reachable through OpenRouter here
    assert r.headers["x-switchyard-provider"] == "openrouter"
    assert r.headers["x-switchyard-model"] == "openai/gpt-5"


def test_streaming_passthrough_and_usage(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "oa", key="sk-oa")
    with client.stream("POST", "/v1/chat/completions", headers=headers,
                       json={"model": "openai/gpt-5", "stream": True,
                             "messages": [{"role": "user", "content": "hi"}]}) as r:
        assert r.status_code == 200
        text = "".join(r.iter_text())
    assert "streamed" not in text  # split across chunks
    assert '"str"' in text and "eamed" in text and "[DONE]" in text
    sent = [c for c in fake_upstream.CALLS if c["path"].endswith("chat/completions")][-1]
    assert sent["body"]["stream_options"]["include_usage"] is True
    row = client.get("/api/requests").json()[0]
    assert row["stream"] == 1 and row["prompt_tokens"] == 20 and row["status"] == 200


def test_stream_fallback_before_first_byte(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "first", key="sk-1", priority=1)
    add_key(client, "openai", "second", key="sk-2", priority=2)
    fake_upstream.BEHAVIOUR["sk-1"] = "503"
    with client.stream("POST", "/v1/chat/completions", headers=headers,
                       json={"model": "openai/gpt-5", "stream": True,
                             "messages": [{"role": "user", "content": "hi"}]}) as r:
        assert r.headers["x-switchyard-account"] == "second"
        assert "[DONE]" in "".join(r.iter_text())


def test_gemini_translation_tools_and_stream(app_env):
    app, client, headers = app_env
    add_key(client, "google", "gem", key="AIza-fake")
    r = client.post("/v1/chat/completions", headers=headers, json={
        "model": "google/gemini-2.5-flash",
        "messages": [{"role": "system", "content": "be brief"},
                     {"role": "user", "content": [{"type": "text", "text": "weather?"},
                                                  {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}],
        "tools": [{"type": "function", "function": {"name": "get_weather", "parameters": {
            "type": "object", "properties": {"city": {"type": "string"}}, "additionalProperties": False}}}],
        "max_tokens": 50, "temperature": 0.2, "response_format": {"type": "json_object"},
    })
    assert r.status_code == 200, r.text
    msg = r.json()["choices"][0]
    assert msg["finish_reason"] == "tool_calls"
    assert json.loads(msg["message"]["tool_calls"][0]["function"]["arguments"]) == {"city": "Fullerton"}
    assert r.json()["usage"]["completion_tokens"] == 6  # 4 + 2 thinking
    sent = [c for c in fake_upstream.CALLS if c["path"].endswith(":generateContent")][-1]
    assert sent["headers"]["x-goog-api-key"] == "AIza-fake"
    assert sent["body"]["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert sent["body"]["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
    assert "additionalProperties" not in json.dumps(sent["body"]["tools"])
    assert sent["body"]["generationConfig"] == {"temperature": 0.2, "maxOutputTokens": 50,
                                                "responseMimeType": "application/json"}

    with client.stream("POST", "/v1/chat/completions", headers=headers, json={
            "model": "google/gemini-2.5-flash", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}) as s:
        text = "".join(s.iter_text())
    assert '"hel"' in text and '"lo"' in text and "[DONE]" in text and '"prompt_tokens":5' in text


def test_embeddings_and_legacy_completions(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "oa", key="sk-oa")
    r = client.post("/v1/embeddings", headers=headers, json={"model": "openai/text-embedding-3-small", "input": "x"})
    assert r.status_code == 200 and r.json()["data"][0]["embedding"] == [0.1, 0.2]
    r = client.post("/v1/completions", headers=headers, json={"model": "openai/gpt-5", "prompt": "say hi"})
    assert r.status_code == 200 and r.json()["choices"][0]["text"].startswith("hi from")


def test_models_endpoint_lists_everything(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "oa", key="sk-oa")
    add_key(client, "openai", "oa2", key="sk-oa2")
    data = client.get("/v1/models", headers=headers).json()["data"]
    ids = {m["id"]: m for m in data}
    assert "auto" in ids and "auto:smart" in ids and "gpt" in ids
    assert ids["openai/gpt-5"]["accounts"] == ["oa", "oa2"]


def test_strategies(app_env):
    app, client, headers = app_env
    add_key(client, "openai", "one", key="sk-1")
    add_key(client, "openai", "two", key="sk-2")
    client.put("/api/settings", json={"strategy": "round_robin"})
    seen = {chat(client, headers, "openai/gpt-5").headers["x-switchyard-account"] for _ in range(4)}
    assert seen == {"one", "two"}
    client.put("/api/settings", json={"strategy": "least_spend"})
    assert chat(client, headers, "openai/gpt-5").status_code == 200
