"""Entry point for the standalone executable. Double-clicking it starts the router."""

import os
import sys
import threading
import traceback
import webbrowser
from pathlib import Path


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # old Windows code pages can't print the banner
    # keep data next to the exe, whatever folder it was started from
    os.environ.setdefault("SWITCHYARD_DATA_DIR", str(Path(sys.executable).resolve().parent / "switchyard-data"))

    from switchyard.cli import main as cli

    double_clicked = len(sys.argv) == 1
    if double_clicked or sys.argv[1] == "serve":
        from switchyard import updates
        from switchyard.config import load_settings

        settings = load_settings()  # also reads .env, where updates can be turned off
        updates.at_start()
    if double_clicked:
        threading.Timer(2.5, webbrowser.open, [settings.base_url]).start()
    try:
        cli(["serve"] if double_clicked else sys.argv[1:])
    except Exception:
        if not double_clicked:
            raise
        traceback.print_exc()
        input("Switchyard stopped. Press Enter to close.")


if __name__ == "__main__":
    main()
