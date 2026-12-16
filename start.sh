#!/usr/bin/env sh
# One command on macOS/Linux:  ./start.sh
set -e
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "Setting up a private Python environment in .venv (first run only)…"
  python3 -m venv .venv
  .venv/bin/python -m pip install --quiet --upgrade pip
  .venv/bin/python -m pip install --quiet -e .
fi
exec .venv/bin/switchyard serve "$@"
