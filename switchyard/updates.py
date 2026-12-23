"""Keeps the standalone app up to date from this project's GitHub releases.

The app looks once when it starts and installs a newer version before the router comes up. While it is
running the dashboard only offers the update, because restarting cuts off whatever is using the router.
A download is used only if it matches the release's SHA256SUMS.txt and starts. Turn it off with
SWITCHYARD_AUTO_UPDATE=0.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import signal
import subprocess
import sys
from pathlib import Path

import httpx

from . import __version__

RELEASES = "https://github.com/Hudsoonvid/switchyard/releases"
FILES = {("win32", "amd64"): "switchyard-windows-x64.exe", ("linux", "x86_64"): "switchyard-linux-x64",
         ("darwin", "arm64"): "switchyard-macos-arm64"}
CHECK_EVERY = 6 * 3600
JUST_UPDATED = "SWITCHYARD_JUST_UPDATED"  # set for the restarted app, so it can never update in a loop


class UpdateError(Exception):
    pass


def enabled() -> bool:
    return os.environ.get("SWITCHYARD_AUTO_UPDATE", "1").strip().lower() not in ("0", "false", "no", "off")


def can_install() -> bool:
    """Only the downloaded app can replace itself. Git, pip and Docker installs have their own ways."""
    return bool(getattr(sys, "frozen", False)) and file_name() is not None


def file_name() -> str | None:
    return FILES.get((sys.platform, platform.machine().lower()))


def newer(version: str, than: str = __version__) -> bool:
    return _numbers(version) > _numbers(than)


def _numbers(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+(\.\d+){1,3}", version):
        raise UpdateError(f"Unexpected version '{version[:40]}'.")
    return tuple(int(n) for n in version.split("."))


def parse(response: httpx.Response) -> tuple[str, dict[str, str]]:
    """(version, {file name: sha256}) from .../latest/download/SHA256SUMS.txt, which redirects to a tag."""
    response.raise_for_status()
    tag = next((m[1] for r in (*response.history, response)
                if (m := re.search(r"/releases/download/v([\d.]+)/", f"{r.url} {r.headers.get('location', '')}"))), "")
    _numbers(tag)
    sums = dict(reversed(m) for m in re.findall(r"^([0-9a-f]{64}) [ *](\S+)$", response.text, re.M))
    return tag, sums


SUMS_URL = f"{RELEASES}/latest/download/SHA256SUMS.txt"


def install(client: httpx.Client, version: str, sums: dict[str, str]) -> None:
    """Replace the running program's file. The old one stays next to it until the next start."""
    name, exe = file_name(), Path(sys.executable).resolve()
    if not name or name not in sums:
        raise UpdateError(f"{version} has no file for this system yet.")
    new = exe.with_name(f"{exe.stem}.new{exe.suffix}")
    old = exe.with_name(f"{exe.name}.old-{__version__}")
    try:
        digest = hashlib.sha256()
        with client.stream("GET", f"{RELEASES}/download/v{version}/{name}") as r, new.open("wb") as f:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                digest.update(chunk)
                f.write(chunk)
        if digest.hexdigest() != sums[name]:
            raise UpdateError("The download does not match its checksum.")
        new.chmod(0o755)
        check = subprocess.run([str(new), "--version"], env=_fresh_env(), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=90)
        if check.returncode or check.stdout.strip() != version:
            raise UpdateError("The new version does not start on this system.")
        old.unlink(missing_ok=True)
        os.rename(exe, old)  # Windows allows renaming a running program, but not overwriting it
        try:
            os.rename(new, exe)
        except OSError:
            os.rename(old, exe)
            raise
    except (httpx.HTTPError, OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(str(exc) or type(exc).__name__) from exc
    finally:
        try:
            new.unlink(missing_ok=True)
        except OSError:
            pass


def http() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(30, connect=5), follow_redirects=True,
                        headers={"User-Agent": f"Switchyard/{__version__}"})


def at_start() -> None:
    """Install a newer release and restart into it. Any problem just means starting the current version."""
    just_updated = os.environ.pop(JUST_UPDATED, None)
    exe = Path(sys.executable).resolve()
    for old in exe.parent.glob(f"{exe.name}.old-*"):
        try:
            old.unlink()
        except OSError:
            pass  # still running somewhere; next time
    if just_updated or not enabled() or not can_install():
        return
    try:
        with http() as client:
            version, sums = parse(client.get(SUMS_URL, timeout=8))
            if not newer(version) or file_name() not in sums:
                return
            print(f"Updating Switchyard {__version__} to {version}…", flush=True)
            install(client, version, sums)
    except (UpdateError, httpx.HTTPError) as exc:
        print(f"Could not update ({exc or type(exc).__name__}). Starting {__version__}.", flush=True)
        return
    restart(sys.argv[1:])


def restart(args: list[str]) -> None:
    """Run the program file again in place of this process. Does not return."""
    cmd, env = [str(Path(sys.executable).resolve()), *args], {**_fresh_env(), JUST_UPDATED: "1"}
    sys.stdout.flush()
    if os.name != "nt":
        os.execve(cmd[0], cmd, env)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C belongs to the new one
    sys.exit(subprocess.run(cmd, env=env).returncode)


def _fresh_env() -> dict[str, str]:
    """Without this, a PyInstaller program started by another one reuses the old one's unpacked files."""
    env = {k: v for k, v in os.environ.items() if k not in ("LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG")}
    if original := os.environ.get("LD_LIBRARY_PATH_ORIG"):
        env["LD_LIBRARY_PATH"] = original
    return {**env, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
