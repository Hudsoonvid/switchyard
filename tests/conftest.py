import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_upstream  # noqa: E402
from switchyard.app import create_app  # noqa: E402
from switchyard.config import Settings  # noqa: E402


@pytest.fixture()
def app_env(tmp_path):
    fake_upstream.CALLS.clear()
    fake_upstream.BEHAVIOUR.clear()
    settings = Settings(data_dir=tmp_path, admin_password="test-password-123", port=4000,
                        hf_client_id="hf-client", google_client_id="g-client", google_client_secret="g-secret")
    app = create_app(settings, transport=fake_upstream.transport())
    with TestClient(app) as client:
        assert client.post("/api/login", json={"password": "test-password-123"}).status_code == 200
        key = app.state.first_run["router_key"]
        yield app, client, {"Authorization": f"Bearer {key}"}


def add_key(client, provider, label, key="sk-x", **extra):
    r = client.post("/api/accounts", json={"provider": provider, "label": label, "api_key": key, **extra})
    assert r.status_code == 200, r.text
    acc_id = r.json()["id"]
    client.post(f"/api/accounts/{acc_id}/models")  # synchronous discovery for deterministic tests
    return acc_id
