#!/usr/bin/env bash
# Tempo one-time setup on a Mac: Homebrew → Stockfish + Python → chess library.
set -euo pipefail; cd "$(dirname "$0")"
if ! command -v brew >/dev/null; then
  echo "Homebrew is missing. Install it first (it asks for your Mac password):"
  echo '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
  exit 1
fi
command -v stockfish >/dev/null || brew install stockfish
command -v python3 >/dev/null || brew install python
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q chess
echo "Setup done. Next: ./run.sh YOUR_CHESSCOM_USERNAME"
