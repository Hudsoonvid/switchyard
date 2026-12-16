import time
import urllib.parse

import fake_upstream


def _qs(url):
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


def test_openrouter_sign_in_redirect_flow(app_env):
    app, client, headers = app_env
    r = client.post("/api/oauth/openrouter/start", json={"label": "personal", "tags": "personal"})
    assert r.status_code == 200
    q = _qs(r.json()["auth_url"])
    assert r.json()["auth_url"].startswith("https://openrouter.ai/auth?")
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) >= 43
    assert q["callback_url"] == "http://localhost:4000/oauth/openrouter/callback"

    cb = client.get("/oauth/openrouter/callback", params={"code": "good-code", "state": q["state"]},
                    follow_redirects=False)
    assert cb.status_code == 303 and "connected=" in cb.headers["location"]
    accs = client.get("/api/accounts").json()
    assert accs[0]["auth_type"] == "oauth_openrouter" and accs[0]["label"] == "personal"
    assert accs[0]["tags"] == ["personal"]
    exchange = [c for c in fake_upstream.CALLS if c["path"] == "/api/v1/auth/keys"][0]
    assert exchange["body"]["code_challenge_method"] == "S256" and exchange["body"]["code_verifier"]

    # the state is single use
    again = client.get("/oauth/openrouter/callback", params={"code": "good-code", "state": q["state"]})
    assert again.status_code == 400

    # and the issued key is what we use upstream
    client.post(f"/api/accounts/{accs[0]['id']}/models")
    r = client.post("/v1/chat/completions", headers=headers,
                    json={"model": "openrouter/openai/gpt-5", "messages": [{"role": "user", "content": "x"}]})
    assert "sk-or-from-oauth" in r.json()["choices"][0]["message"]["content"]


def test_openrouter_headless(app_env):
    app, client, headers = app_env
    r = client.post("/api/oauth/openrouter/start", json={"label": "phone", "headless": True}).json()
    assert "callback_url" not in _qs(r["auth_url"])
    bad = client.post("/api/oauth/complete", json={"state": r["state"], "code": "nope"})
    assert bad.status_code == 400
    r = client.post("/api/oauth/openrouter/start", json={"label": "phone", "headless": True}).json()
    ok = client.post("/api/oauth/complete", json={"state": r["state"], "code": "good-code"})
    assert ok.status_code == 200


def test_state_from_another_provider_rejected(app_env):
    app, client, headers = app_env
    r = client.post("/api/oauth/openrouter/start", json={}).json()
    cb = client.get("/oauth/huggingface/callback", params={"code": "x", "state": r["state"]})
    assert cb.status_code == 400


def test_huggingface_sign_in_and_refresh(app_env):
    app, client, headers = app_env
    r = client.post("/api/oauth/huggingface/start", json={"label": "hf"}).json()
    q = _qs(r["auth_url"])
    assert "inference-api" in q["scope"] and q["client_id"] == "hf-client"
    cb = client.get("/oauth/huggingface/callback", params={"code": "c", "state": q["state"]}, follow_redirects=False)
    assert cb.status_code == 303
    acc = client.get("/api/accounts").json()[0]
    assert acc["auth_type"] == "oauth_hf" and acc["meta"]["identity"] == "hudson"

    # expire the token: the next request must refresh it first
    db, box = app.state.db, app.state.oauth.box
    secret = box.open(db.get_account(acc["id"])["secret"])
    secret["expires_at"] = time.time() - 10
    db.update_account(acc["id"], secret=box.seal(secret))
    client.post(f"/api/accounts/{acc['id']}/models")
    r = client.post("/v1/chat/completions", headers=headers, json={
        "model": "huggingface/meta-llama/Llama-3.1-8B-Instruct", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 200
    assert "hf-access-2" in r.json()["choices"][0]["message"]["content"]


def test_hf_401_triggers_refresh_and_retry(app_env):
    app, client, headers = app_env
    r = client.post("/api/oauth/huggingface/start", json={"label": "hf"}).json()
    client.get("/oauth/huggingface/callback", params={"code": "c", "state": _qs(r["auth_url"])["state"]})
    fake_upstream.BEHAVIOUR["hf-access-1"] = "401"
    r = client.post("/v1/chat/completions", headers=headers, json={
        "model": "huggingface/meta-llama/Llama-3.1-8B-Instruct", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 200 and "hf-access-2" in r.text


def test_google_sign_in_sends_project_header(app_env):
    app, client, headers = app_env
    no_project = client.post("/api/oauth/google/start", json={"label": "gem"}).json()
    cb = client.get("/oauth/google/callback", params={"code": "c", "state": _qs(no_project["auth_url"])["state"]})
    assert cb.status_code == 400  # project id is required

    r = client.post("/api/oauth/google/start", json={"label": "gem", "project_id": "my-proj"}).json()
    q = _qs(r["auth_url"])
    assert "generative-language" in q["scope"] and q["access_type"] == "offline"
    client.get("/oauth/google/callback", params={"code": "c", "state": q["state"]})
    acc = client.get("/api/accounts").json()[0]
    assert acc["auth_type"] == "oauth_google" and acc["meta"]["project_id"] == "my-proj"
    client.post(f"/api/accounts/{acc['id']}/models")
    r = client.post("/v1/chat/completions", headers=headers, json={
        "model": "google/gemini-2.5-pro", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 200
    sent = [c for c in fake_upstream.CALLS if c["path"].endswith(":generateContent")][-1]
    assert sent["headers"]["authorization"] == "Bearer ya29.fake"
    assert sent["headers"]["x-goog-user-project"] == "my-proj"


def test_no_sign_in_for_openai_or_anthropic(app_env):
    app, client, headers = app_env
    for p in ("openai", "anthropic"):
        r = client.post(f"/api/oauth/{p}/start", json={})
        assert r.status_code == 400 and "API key" in r.json()["detail"]
    provs = {p["id"]: p for p in client.get("/api/providers").json()}
    assert provs["openai"]["sign_in"] is False and "Sign in with ChatGPT" in provs["openai"]["sign_in_note"]
    assert provs["openrouter"]["sign_in"] is True


def test_secrets_encrypted_at_rest(app_env):
    app, client, headers = app_env
    client.post("/api/accounts", json={"provider": "openai", "label": "x", "api_key": "sk-super-secret-123456"})
    raw = (app.state.settings.db_path).read_bytes()
    assert b"sk-super-secret-123456" not in raw
    view = client.get("/api/accounts").json()[0]
    assert view["secret_hint"] == "sk-su…3456"


def test_admin_api_needs_login(app_env):
    app, client, headers = app_env
    client.post("/api/logout")
    client.cookies.clear()
    assert client.get("/api/accounts").status_code == 401
    assert client.post("/api/login", json={"password": "nope"}).status_code == 401
