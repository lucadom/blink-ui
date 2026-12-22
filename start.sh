#!/bin/sh
set -eu

cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  if [ -e .venv ]; then
    echo "La directory .venv esiste ma non contiene un ambiente Python Linux valido." >&2
    exit 1
  fi
  if command -v python3.12 >/dev/null 2>&1; then
    python=python3.12
  else
    python=python3
  fi
  if ! command -v "$python" >/dev/null 2>&1 ||
     ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
    echo "Python 3.12 o successivo è richiesto." >&2
    exit 1
  fi
  "$python" -m venv .venv
fi

if ! .venv/bin/python -c 'import blink_backend, fastapi, uvicorn, webauthn' >/dev/null 2>&1; then
  .venv/bin/python -m pip install -r requirements.txt
fi

exec .venv/bin/python server.py --open "$@"
