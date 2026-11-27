#!/usr/bin/env bash
# Analyse your Chess.com games with Stockfish and open your Tempo dashboard.
# Usage: ./run.sh USERNAME [rapid] [blitz] [bullet]   (how many recent games per format; default 100 each)
set -euo pipefail; cd "$(dirname "$0")"
U="${1:?Usage: ./run.sh YOUR_CHESSCOM_USERNAME}"; U=$(echo "$U" | tr 'A-Z' 'a-z')
SF=$(command -v stockfish || echo /opt/homebrew/bin/stockfish)
[ -x "$SF" ] || { echo "Stockfish not found. Run ./setup.sh first."; exit 1; }
sed -i '' "s|^SF = .*|SF = \"$SF\"|" analyze.py
[ -f "notes-$U.json" ] || echo "{\"display\": \"$1\", \"coach\": \"coach\"}" > "notes-$U.json"
nice -n 15 .venv/bin/python analyze.py --user "$U" --rapid "${2:-100}" --blitz "${3:-100}" --bullet "${4:-100}" --workers 3
.venv/bin/python build.py --user "$U"
echo "Opening http://localhost:8000  (press Ctrl+C here to stop)"
(sleep 1; open http://localhost:8000/) &
python3 -m http.server 8000 --bind 127.0.0.1 --directory site
