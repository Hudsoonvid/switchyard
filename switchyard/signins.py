"""Several Claude and ChatGPT sign-ins side by side, each in its own profile.

The sign-in itself is always done by the official CLI (`claude auth login`, `codex login`)
in a private config folder, which is how both CLIs keep accounts apart. Switchyard never
reads, copies or stores those tokens. It only remembers the profile's name, folder and
the router key that labels its traffic.

You pick the account when you start a session. Nothing switches accounts for you when
one hits its limit: both providers sell these plans for ordinary use of one account.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from . import handoff
from .config import Settings
from .crypto import SecretBox, hash_token, mask, new_router_key
from .db import Database


@dataclass(frozen=True)
class Cli:
    id: str
    binary: str
    name: str          # the account you sign in with
    client: str        # the program that does the signing in
    provider: str
    home_var: str
    login: tuple[str, ...]
    status: tuple[str, ...]
    logout: tuple[str, ...]
    drop_env: tuple[str, ...]  # would replace the subscription sign-in, or point it elsewhere
    install: str
    color: str


CLIS = {
    "claude": Cli("claude", "claude", "Claude", "Claude Code", "anthropic", "CLAUDE_CONFIG_DIR",
                  ("auth", "login", "--claudeai"), ("auth", "status"), ("auth", "logout"),
                  ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
                   "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                   "CLAUDE_CODE_USE_FOUNDRY"),
                  "npm install -g @anthropic-ai/claude-code@latest --allow-scripts=@anthropic-ai/claude-code", "#d97757"),
    "chatgpt": Cli("chatgpt", "codex", "ChatGPT", "Codex", "openai", "CODEX_HOME",
                   ("login",), ("login", "status"), ("logout",),
                   ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"),
                   "npm install -g @openai/codex", "#10a37f"),
}
LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
URL = re.compile(r"https://[^\s\x1b]+")
LOGIN_TIMEOUT = 15 * 60
KEY_VAR = "SWITCHYARD_PROFILE_KEY"


WARN_AT = 95.0  # percent of a plan's limit


class SignInError(Exception):
    pass


def program() -> list[str]:
    """How to start this same Switchyard again from anywhere."""
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "switchyard"]


def _number(value: str | None) -> float | None:
    try:
        n = float(value or "")
    except ValueError:
        return None
    return n if math.isfinite(n) else None


def plan_usage(provider: str, headers: Mapping[str, str]) -> dict[str, dict]:
    """Plan usage as the provider reports it on every answer: {window: {percent, resets_at}}."""
    found = {}
    if provider == "anthropic":
        for key, name in (("5h", "5 hour"), ("7d", "weekly")):
            used = _number(headers.get(f"anthropic-ratelimit-unified-{key}-utilization"))
            if used is not None:  # a fraction: 0.95 means 95%
                found[name] = {"percent": used * 100,
                               "resets_at": _number(headers.get(f"anthropic-ratelimit-unified-{key}-reset"))}
        return found
    for key in ("primary", "secondary"):
        used = _number(headers.get(f"x-codex-{key}-used-percent"))
        minutes = _number(headers.get(f"x-codex-{key}-window-minutes"))
        if used is not None and minutes:
            name = "weekly" if minutes == 10080 else f"{minutes / 60:g} hour"
            found[name] = {"percent": used, "resets_at": _number(headers.get(f"x-codex-{key}-reset-at"))}
    return found


def clean_env(cli: Cli, home: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in cli.drop_env}
    if getattr(sys, "frozen", False):  # PyInstaller points this at its own libraries
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("LD_LIBRARY_PATH", None)
        if original:
            env["LD_LIBRARY_PATH"] = original
    if home:
        env[cli.home_var] = str(home)
    return env


def through_router(cli: Cli, base: str, key: str, env: dict[str, str]) -> list[str]:
    """Point a CLI at Switchyard for this one process. Returns the extra arguments it needs."""
    for name in ("NO_PROXY", "no_proxy"):  # never send the hop to this machine through a proxy
        env[name] = ",".join(filter(None, [env.get(name), "127.0.0.1", "localhost"]))
    if cli.id == "claude":
        env["ANTHROPIC_BASE_URL"] = f"{base}/anthropic"
        env["ANTHROPIC_CUSTOM_HEADERS"] = f"x-api-key: {key}"
        # Before 2.1.304 Claude Code loads every connector's tools up front when it has a custom base URL,
        # which can fill the whole context before the first message.
        env.setdefault("ENABLE_TOOL_SEARCH", "true")
        return []
    env[KEY_VAR] = key
    # no quotes in these values: on Windows codex is a .cmd file and cmd.exe mangles them
    p, args = "model_providers.switchyard", []
    for setting in ("model_provider=switchyard", f"{p}.name=Switchyard", f"{p}.base_url={base}/codex",
                    f"{p}.wire_api=responses", f"{p}.requires_openai_auth=true",
                    f"{p}.env_http_headers.x-api-key={KEY_VAR}"):
        args += ["-c", setting]
    return args


def find(cli: Cli) -> str:
    exe = shutil.which(cli.binary)
    if not exe:
        raise SignInError(f"{cli.client} is not installed on the machine running Switchyard. "
                          f"Install it with: {cli.install}")
    if broken(cli, exe):
        raise SignInError(f"Your {cli.client} install is not finished. Close every {cli.client} window, "
                          f"then run: {cli.install}")
    return exe


def broken(cli: Cli, exe: str) -> bool:
    """npm installs Claude Code as a small text placeholder, then a script swaps in the real program. If that
    script was skipped or cut off, Windows calls the placeholder an "Unsupported 16-Bit Application"."""
    if cli.id != "claude":
        return False
    for path in (Path(exe).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe", Path(exe)):
        try:
            with path.open("rb") as f:
                if b"claude native binary not installed" in f.read(4096):
                    return True
        except OSError:
            pass
    return False


def _stop(proc: subprocess.Popen) -> None:
    """Stop a login and its children (npm installs wrap the real program in node)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()


class _Login:
    """One running `login` command, driven from the dashboard."""

    def __init__(self, exe: str, cli: Cli, home: Path):
        self.output = ""
        self.cancelled = False
        self.proc = subprocess.Popen(
            [exe, *cli.login], env=clean_env(cli, home), cwd=home, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.timer = threading.Timer(LOGIN_TIMEOUT, _stop, [self.proc])
        self.timer.daemon = True
        self.timer.start()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        while chunk := self.proc.stdout.read1(4096):
            self.output += chunk.decode("utf-8", "replace")
        self.proc.wait()
        self.timer.cancel()

    def stop(self) -> None:
        self.cancelled = True
        _stop(self.proc)

    def view(self) -> dict:
        code = self.proc.poll()
        # only complete lines, so a half-printed link is never shown; skip the local callback address
        lines = self.output if code is not None else self.output[:self.output.rfind("\n") + 1]
        state = "waiting" if code is None else "done" if code == 0 else "failed"
        url = URL.search(lines)
        error = None
        if state == "failed":
            error = "Sign-in was cancelled." if self.cancelled else (
                "\n".join(URL.sub("(link)", self.output).strip().splitlines()[-4:]) or f"exit code {code}")
        return {"state": state, "url": url.group(0) if url and state == "waiting" else None, "error": error}


class SignIns:
    def __init__(self, db: Database, box: SecretBox, settings: Settings):
        self.db, self.box = db, box
        self.root = settings.data_dir.resolve()
        self.logins: dict[str, tuple[int, _Login]] = {}  # one per CLI: codex always uses the same local port
        self._lock = threading.Lock()

    # ------------------------------------------------------------- profiles
    def list(self) -> list[dict]:
        return self.db.all("SELECT * FROM signins ORDER BY cli, id")

    def get(self, cli: str, label: str) -> dict | None:
        return self.db.one("SELECT * FROM signins WHERE cli=? AND label=?", (cli, label.strip().lower()))

    def by_id(self, signin_id: int) -> dict | None:
        return self.db.one("SELECT * FROM signins WHERE id=?", (signin_id,))

    def home(self, row: dict) -> Path:
        return self.root / "profiles" / row["cli"] / row["label"]

    def ensure(self, cli_id: str, label: str) -> dict:
        """Get or create a profile, with a working router key."""
        if cli_id not in CLIS:
            raise SignInError(f"Unknown sign-in '{cli_id}'. Use one of: {', '.join(CLIS)}.")
        label = label.strip().lower()
        if not LABEL.fullmatch(label):
            raise SignInError("Use a short name with only letters, numbers, - and _ (like personal or work-2).")
        find(CLIS[cli_id])
        row = self.get(cli_id, label)
        if not row or not self._key_active(row):
            key = new_router_key()
            # The tag matches no account, so this key can only be used for this kind of sign-in,
            # never to spend from your API-key accounts.
            key_id = self.db.execute(
                "INSERT INTO router_keys(name,key_hash,key_hint,allowed_tags,allowed_models,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (f"sign-in {cli_id}/{label}", hash_token(key), mask(key), f"signin:{cli_id}/{label}",
                 f"{CLIS[cli_id].provider}/*", time.time())).lastrowid
            sealed = self.box.seal({"key": key})
            if row:
                self.db.execute("UPDATE signins SET router_key_id=?, router_key=? WHERE id=?",
                                (key_id, sealed, row["id"]))
            else:
                self.db.execute("INSERT INTO signins(cli,label,router_key_id,router_key,created_at) VALUES(?,?,?,?,?)",
                                (cli_id, label, key_id, sealed, time.time()))
            row = self.get(cli_id, label)
        home = self.home(row)
        home.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            home.chmod(0o700)
        self.write_launcher(row)
        return row

    def _key_active(self, row: dict) -> bool:
        return bool(self.db.one("SELECT 1 FROM router_keys WHERE id=? AND revoked=0", (row["router_key_id"],)))

    def remove(self, row: dict) -> None:
        """Sign out with the CLI, then delete the profile folder (its session history too)."""
        cli, home = CLIS[row["cli"]], self.home(row)
        with self._lock:
            running = self.logins.get(row["cli"])
            if running and running[0] == row["id"]:
                running[1].stop()
                del self.logins[row["cli"]]
        exe = shutil.which(cli.binary)
        if exe and home.is_dir():
            self._ask(exe, cli.logout, cli, home)
        shutil.rmtree(home, ignore_errors=True)
        if home.exists():
            raise SignInError(f"Could not delete {home}. Close any {cli.client} session using it and try again.")
        shutil.rmtree(self.handoff_dir(row), ignore_errors=True)
        self.launcher(row).unlink(missing_ok=True)
        self.db.execute("UPDATE router_keys SET revoked=1 WHERE id=?", (row["router_key_id"],))
        self.db.execute("DELETE FROM signins WHERE id=?", (row["id"],))

    # --------------------------------------------------------------- usage
    def record_usage(self, router_key_id: int, provider: str, headers: Mapping[str, str]) -> None:
        seen = plan_usage(provider, headers)
        row = self.db.one("SELECT id, usage FROM signins WHERE router_key_id=?", (router_key_id,)) if seen else None
        if row:
            self.db.execute("UPDATE signins SET usage=? WHERE id=?",
                            (json.dumps({**json.loads(row["usage"]), **seen}), row["id"]))

    @staticmethod
    def usage(row: dict) -> list[dict]:
        """Last seen usage, without windows that have reset since."""
        now = time.time()
        return [{"name": name, **w} for name, w in json.loads(row["usage"]).items()
                if not w["resets_at"] or w["resets_at"] > now]

    def near_limit(self, row: dict) -> dict | None:
        """The fullest window at or over the warning level, if any."""
        worst = max(self.usage(row), key=lambda w: w["percent"], default=None)
        return worst if worst and worst["percent"] >= WARN_AT else None

    def warnings(self) -> list[str]:
        """Only tells the user. Which account to use next is their choice."""
        out = []
        for row in self.list():
            w = self.near_limit(row)
            if w:
                out.append(f"{CLIS[row['cli']].name} '{row['label']}' has used {w['percent']:.0f}% "
                           f"of its {w['name']} limit.")
        return out

    # -------------------------------------------------------------- status
    @staticmethod
    def _ask(exe: str, args: tuple[str, ...], cli: Cli, home: Path) -> tuple[int, str]:
        try:
            done = subprocess.run([exe, *args], env=clean_env(cli, home), cwd=home, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            return -1, type(exc).__name__
        return done.returncode, done.stdout + "\n" + done.stderr

    def status(self, row: dict) -> dict:
        """Ask the CLI itself whether this profile is signed in. Sends no model request."""
        cli, home = CLIS[row["cli"]], self.home(row)
        exe = shutil.which(cli.binary)
        if not exe:
            return {"signed_in": False, "identity": "", "problem": f"{cli.client} is not installed"}
        if broken(cli, exe):
            return {"signed_in": False, "identity": "",
                    "problem": f"{cli.client} needs a reinstall. Close it, then run: {cli.install}"}
        if not home.is_dir():
            return {"signed_in": False, "identity": "", "problem": None}
        code, out = self._ask(exe, cli.status, cli, home)
        if cli.id == "chatgpt":
            line = next((x.strip() for x in out.splitlines() if x.startswith("Logged in")), "")
            ok = code == 0 and "chatgpt" in line.lower()
            problem = "signed in with an API key, not a ChatGPT plan" if line and not ok else None
            return {"signed_in": ok, "identity": "", "problem": problem}
        try:
            data = json.loads(out[out.index("{"):out.rindex("}") + 1])
        except ValueError:
            data = {}
        plan = str(data.get("subscriptionType") or "")
        return {"signed_in": bool(data.get("loggedIn")), "problem": None,
                "identity": " · ".join(filter(None, [str(data.get("email") or ""), plan]))}

    # -------------------------------------------------------------- sign in
    def login_here(self, row: dict) -> bool:
        """Run the CLI's own sign-in in this terminal."""
        cli = CLIS[row["cli"]]
        home = self.home(row)
        subprocess.run([find(cli), *cli.login], env=clean_env(cli, home), cwd=home)
        return self.status(row)["signed_in"]

    def start_login(self, row: dict) -> None:
        with self._lock:
            old = self.logins.pop(row["cli"], None)
            if old:
                old[1].stop()
            cli = CLIS[row["cli"]]
            self.logins[row["cli"]] = (row["id"], _Login(find(cli), cli, self.home(row)))

    def login_view(self, row: dict) -> dict:
        current = self.logins.get(row["cli"])
        if not current or current[0] != row["id"]:
            return {"state": "failed", "url": None, "error": "This sign-in is no longer running. Start it again."}
        return current[1].view()

    def submit_code(self, row: dict, code: str) -> None:
        current = self.logins.get(row["cli"])
        code = code.strip()
        if not current or current[0] != row["id"] or current[1].proc.poll() is not None:
            raise SignInError("This sign-in is no longer running. Start it again.")
        if not code or any(c.isspace() for c in code):
            raise SignInError("Paste the code from the sign-in page.")
        try:
            current[1].proc.stdin.write(code.encode() + b"\n")
            current[1].proc.stdin.flush()
        except OSError as exc:
            raise SignInError("This sign-in is no longer running. Start it again.") from exc

    def cancel_login(self, row: dict) -> None:
        with self._lock:
            current = self.logins.get(row["cli"])
            if current and current[0] == row["id"]:
                current[1].stop()

    def close(self) -> None:
        for _, login in self.logins.values():
            login.stop()

    # -------------------------------------------------------------- running
    def command(self, row: dict, base: str, args: list[str]) -> tuple[list[str], dict[str, str]]:
        if not self._key_active(row):
            raise SignInError(f"The router key for this sign-in was revoked. Run: "
                              f"switchyard signin {row['cli']} {row['label']}")
        cli = CLIS[row["cli"]]
        if cli.id == "claude":
            self._finish_setup(row)
        env = clean_env(cli, self.home(row))
        extra = through_router(cli, base, self.box.open(row["router_key"])["key"], env)
        return [find(cli), *extra, *args], env

    def _finish_setup(self, row: dict) -> None:
        """`claude auth login` signs in but leaves Claude Code's first-run setup undone. That setup would ask
        for the sign-in again, and closes the app if its connection check fails, so skip it once signed in.
        Claude Code still asks whether to trust each new folder."""
        path = self.home(row) / ".claude.json"
        try:
            config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            return  # leave a file we can't read to Claude Code
        if not isinstance(config, dict) or (config.get("hasCompletedOnboarding") and config.get("theme")):
            return
        if not self.status(row)["signed_in"]:
            return
        config["hasCompletedOnboarding"] = True
        config.setdefault("theme", "dark")
        tmp = path.with_name(".claude.json.switchyard")
        tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
        if os.name != "nt":
            tmp.chmod(0o600)
        os.replace(tmp, path)

    def program_env(self) -> dict[str, str]:
        """Lets a Switchyard started from any folder find this one's data and settings."""
        env = {"SWITCHYARD_DATA_DIR": str(self.root)}
        env_file = Path(os.environ.get("SWITCHYARD_ENV_FILE", ".env")).resolve()
        if env_file.is_file():
            env["SWITCHYARD_ENV_FILE"] = str(env_file)
        return env

    def launcher(self, row: dict) -> Path:
        return self.root / "bin" / f"{row['cli']}-{row['label']}{'.cmd' if os.name == 'nt' else ''}"

    def switcher(self) -> Path:
        return self.root / "bin" / f"switch-account{'.cmd' if os.name == 'nt' else ''}"

    def write_launcher(self, row: dict) -> None:
        """A small script that starts this account from any folder. Holds no key and no token."""
        self._write_script(self.launcher(row), ["run", row["cli"], row["label"]])
        self._write_script(self.switcher(), ["switch"])

    def _write_script(self, path: Path, args: list[str]) -> None:
        exe, env = program(), self.program_env()
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            esc = lambda s: s.replace("%", "%%")  # noqa: E731
            lines = ["@echo off", "chcp 65001 >nul", "setlocal"]
            lines += [f'set "{k}={esc(v)}"' for k, v in env.items()]
            lines.append(" ".join(f'"{esc(x)}"' for x in exe) + f" {' '.join(args)} %*")
            path.write_bytes(("\r\n".join(lines) + "\r\n").encode())
        else:
            lines = ["#!/bin/sh"] + [f"export {k}={shlex.quote(v)}" for k, v in env.items()]
            lines.append(f'exec {shlex.join([*exe, *args])} "$@"')
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            path.chmod(0o755)

    # -------------------------------------------------- carrying on elsewhere
    def latest_session(self, folder: str, skip: dict | None = None) -> handoff.Session | None:
        rows = [r for r in self.list() if not skip or r["id"] != skip["id"]]
        return handoff.latest([(r, self.home(r)) for r in rows], folder)

    def handoff_dir(self, row: dict) -> Path:
        return self.root / "handoffs" / f"{row['cli']}-{row['label']}"

    def hand_over(self, session: handoff.Session, target: dict, folder: str) -> list[str]:
        """Write the conversation down for the target account. Returns the arguments that make it read it."""
        where = self.handoff_dir(target)
        where.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            where.chmod(0o700)
        path = where / "handoff.md"
        path.write_text(handoff.render(session, folder), encoding="utf-8")
        if target["cli"] == "claude":  # it asks before reading outside the project, so allow this one file
            return [handoff.prompt(path), "--allowedTools", handoff.read_rule(path)]
        return [handoff.prompt(path)]

    def refresh_launchers(self) -> None:
        for row in self.list():
            self.write_launcher(row)
