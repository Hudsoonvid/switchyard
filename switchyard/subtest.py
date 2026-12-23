"""`switchyard test-subscriptions`: send one tiny real request through a throwaway
router with each of your own Claude and ChatGPT sign-ins, and say whether it worked.

Uses a temporary port, data folder and router key. Your CLI config files are not edited.
"""

from __future__ import annotations

import contextlib
import io
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .app import create_app
from .config import Settings
from .signins import CLIS, Cli, clean_env, through_router

PROMPT = "Reply with the single word OK."


def _command(cli: Cli, exe: str, base: str, key: str, home: Path | None) -> tuple[list[str], dict[str, str]]:
    env = clean_env(cli, home)
    extra = through_router(cli, base, key, env)
    if cli.id == "claude":
        # no connectors or user plugins: their tool definitions alone can overflow the small model's context
        return [exe, *extra, "-p", PROMPT, "--model", "haiku", "--strict-mcp-config",
                "--setting-sources", "project,local"], env
    return [exe, "exec", "--skip-git-repo-check", *extra, PROMPT], env


def run(transport=None, timeout: float = 180, profiles: list[tuple[Cli, str, Path]] | None = None) -> int:
    """Checks each profile, or the CLIs' normal sign-ins if there are none.

    Returns 0 if everything that could be checked worked, 1 otherwise."""
    checks = [(cli, f"{cli.client} ({label})", home, f"switchyard signin {cli.id} {label}")
              for cli, label, home in profiles or []]
    checks = checks or [(CLIS["claude"], "Claude Code", None, "claude, then /login"),
                        (CLIS["chatgpt"], "Codex", None, "codex login")]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        import uvicorn

        with contextlib.redirect_stdout(io.StringIO()):  # hide the first-run banner for this throwaway
            app = create_app(Settings(data_dir=Path(tmp), port=port), transport=transport)
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical"))
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            while not server.started and thread.is_alive():
                time.sleep(0.05)
        if not server.started:
            print("Could not start the test router.")
            return 1
        try:
            return _check_clients(app, f"http://127.0.0.1:{port}", tmp, timeout, checks)
        finally:
            server.should_exit = True
            thread.join(10)


def _check_clients(app, base: str, workdir: str, timeout: float, checks: list) -> int:
    key, db = app.state.first_run["router_key"], app.state.db
    results = []
    for cli, name, home, login in checks:
        exe = shutil.which(cli.binary)
        if not exe:
            print(f"SKIP  {name}: `{cli.binary}` is not installed or not on PATH")
            continue
        print(f"....  {name}: sending one short message on your plan")
        cmd, env = _command(cli, exe, base, key, home)
        last = db.one("SELECT COALESCE(MAX(id),0) id FROM requests")["id"]
        try:
            done = subprocess.run(cmd, env=env, cwd=workdir, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=timeout)
            code, output = done.returncode, (done.stdout + done.stderr).strip()
        except subprocess.TimeoutExpired:
            code, output = -1, f"no answer after {timeout:.0f}s"
        time.sleep(0.3)  # the log row is written as the stream closes
        rows = db.all("SELECT status, prompt_tokens, completion_tokens FROM requests WHERE provider=? AND id>?",
                      (cli.provider, last))
        good = [r for r in rows if r["status"] == 200]
        if code == 0 and good:
            tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in good)
            print(f"PASS  {name}: went through Switchyard on your sign-in ({tokens} tokens)")
            results.append(True)
            continue
        statuses = ", ".join(str(r["status"]) for r in rows) or "none reached Switchyard"
        print(f"FAIL  {name}: exit code {code}, upstream status: {statuses}")
        print("      " + "\n      ".join(output.splitlines()[-6:]))
        if not rows or any(r["status"] in (401, 403) for r in rows):
            print(f"      Signed in? Run: {login}")
        results.append(False)
    if not results:
        print("Nothing to test. Install Claude Code or Codex and sign in first.")
    return 0 if results and all(results) else 1
