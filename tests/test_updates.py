import hashlib
import sys

import httpx
import pytest

from switchyard import __version__, updates


def script(version):
    return f"#!/bin/sh\necho {version}\n".encode()


def github(version, files, sums=None):
    sums = sums or {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}
    text = "".join(f"{h}  {n}\n" for n, h in sums.items())

    def reply(request):
        path = request.url.path
        if path.endswith("/latest/download/SHA256SUMS.txt"):
            return httpx.Response(302, headers={"location": f"{updates.RELEASES}/download/v{version}/SHA256SUMS.txt"})
        if path.endswith("SHA256SUMS.txt"):
            return httpx.Response(302, headers={"location": "https://files.example/sums"})
        if request.url.host == "files.example":
            return httpx.Response(200, text=text)
        return httpx.Response(200, content=files[path.rsplit("/", 1)[1]])
    return httpx.MockTransport(reply)


@pytest.fixture()
def program(tmp_path, monkeypatch):
    exe = tmp_path / "switchyard"
    exe.write_bytes(script(__version__))
    exe.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(updates, "file_name", lambda: "app")
    monkeypatch.delenv("SWITCHYARD_AUTO_UPDATE", raising=False)
    monkeypatch.delenv(updates.JUST_UPDATED, raising=False)
    restarts = []
    monkeypatch.setattr(updates, "restart", restarts.append)

    def serve(*args, **kwargs):
        monkeypatch.setattr(updates, "http", lambda: httpx.Client(
            transport=github(*args, **kwargs), follow_redirects=True))
    return exe, restarts, serve


posix = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in program is a shell script")


def test_versions():
    assert updates.newer("1.10.0", "1.9.9") and not updates.newer("1.2.0", "1.2.0") and not updates.newer("1.1.9", "1.2.0")
    with pytest.raises(updates.UpdateError):
        updates.newer("../../evil")


@posix
def test_start_installs_a_newer_release(program, monkeypatch):
    exe, restarts, serve = program
    serve("99.0.0", {"app": script("99.0.0")})
    monkeypatch.setattr(sys, "argv", ["switchyard", "serve"])
    updates.at_start()
    assert exe.read_bytes() == script("99.0.0") and restarts == [["serve"]]
    assert [p.name for p in exe.parent.iterdir() if p != exe] == [f"switchyard.old-{__version__}"]

    monkeypatch.setenv(updates.JUST_UPDATED, "1")  # the restarted app cleans up and does not update again
    updates.at_start()
    assert list(exe.parent.iterdir()) == [exe] and len(restarts) == 1


@posix
@pytest.mark.parametrize("version,files,sums", [
    ("99.0.0", {"app": script("99.0.0")}, {"app": "0" * 64}),   # tampered or cut off
    ("99.0.0", {"app": script("oops")}, None),                  # does not start as that version
    ("99.0.0", {"other": b"x"}, None),                          # not built for this system yet
    ("0.0.1", {"app": script("0.0.1")}, None),                  # older
])
def test_start_keeps_the_current_version(program, version, files, sums):
    exe, restarts, serve = program
    serve(version, files, sums)
    updates.at_start()
    assert exe.read_bytes() == script(__version__) and not restarts and list(exe.parent.iterdir()) == [exe]


def test_can_be_turned_off(program, monkeypatch):
    exe, restarts, _ = program
    monkeypatch.setenv("SWITCHYARD_AUTO_UPDATE", "0")
    monkeypatch.setattr(updates, "http", lambda: pytest.fail("must not go online"))
    updates.at_start()
    assert not restarts


@posix
def test_dashboard_update_button(app_env, program):
    app, client, _ = app_env
    exe, _, serve = program
    transport = github("99.0.0", {"app": script("99.0.0")})
    engine_client = httpx.AsyncClient(transport=transport)
    serve("99.0.0", {"app": script("99.0.0")})
    assert client.post("/api/update", json={}).status_code == 400  # nothing found yet
    app.state.internals["client"] = engine_client
    assert client.get("/api/update").json()["version"] == "99.0.0"
    asked = []
    app.state.restart = lambda: asked.append(True)
    assert client.post("/api/update", json={}).json() == {"ok": True, "version": "99.0.0"}
    assert exe.read_bytes() == script("99.0.0")
    client.cookies.clear()
    assert client.post("/api/update", json={}).status_code == 401
