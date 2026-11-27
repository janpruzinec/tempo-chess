# Tempo: set up and run (instructions for Claude Code)

The user wants their personal Tempo chess dashboard. Do this, explaining each step briefly:

1. Ask for their Chess.com username if they haven't given it.
2. Run `./setup.sh`. If Homebrew is missing, show them the one-line install command it prints and let *them* run it, because it needs their Mac password. Then run `./setup.sh` again.
3. Run `./run.sh <username>` in the background. The first run analyses up to 100 recent games per format with Stockfish, which takes about 10–30 minutes at low priority. Report progress from the "reviewed N/M" lines.
4. When it says "Opening http://localhost:8000", the dashboard is ready. Tell them to keep that terminal open while they browse.
5. To analyse more games later: `./run.sh <username> 300 300 300` (rapid, blitz, bullet). Games already analysed are cached.

Rules: only use the public Chess.com API (no scraping), don't ask for their Chess.com password (it's never needed), and keep the Mac usable (the scripts already run at low priority).
