#!/usr/bin/env sh
# One command on macOS/Linux:  ./start.sh
set -e
main() {  # a function, so an update can safely replace this file while it runs
  cd "$(dirname "$0")"
  before=$(cksum pyproject.toml)
  if [ "${SWITCHYARD_AUTO_UPDATE:-1}" != 0 ] && ! grep -qs '^SWITCHYARD_AUTO_UPDATE=0' .env \
    && [ -d .git ] && [ "$(git symbolic-ref --short -q HEAD)" = main ]; then
    GIT_TERMINAL_PROMPT=0 git pull --quiet --ff-only || echo "Could not update, starting the version you have."
  fi
  if [ ! -d .venv ]; then
    echo "Setting up a private Python environment in .venv (first run only)…"
    python3 -m venv .venv
    .venv/bin/python -m pip install --quiet --upgrade pip
    .venv/bin/python -m pip install --quiet -e .
  elif [ "$before" != "$(cksum pyproject.toml)" ]; then
    .venv/bin/python -m pip install --quiet -e .
  fi
  exec .venv/bin/switchyard serve "$@"
}
main "$@"
