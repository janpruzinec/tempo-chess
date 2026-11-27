# Tempo: your personal chess coach (Mac)

Tempo downloads your Chess.com games (public API, no password), analyses them with the Stockfish
engine on your Mac, and builds your own dashboard: game review, insights, puzzles from your own
mistakes, and a coach page with monthly goals. Not affiliated with Chess.com.

## Easiest: let Claude Code do it
1. Unzip this folder.
2. Open it in Claude Code (desktop app → Code → choose this folder, or `cd` into it and run `claude`).
3. Paste the text from PROMPT.txt with your username filled in.

## Or in Terminal
```
./setup.sh
./run.sh YOUR_CHESSCOM_USERNAME
```
The first run analyses up to 100 recent games per format (10–30 minutes, low priority), then opens
your dashboard at http://localhost:8000. For more games: `./run.sh USERNAME 300 300 300`
(rapid, blitz, bullet). Games already analysed are cached.

Piece sets come from the Lichess project (see static/pieces/CREDITS.md); for private, non-commercial use.
