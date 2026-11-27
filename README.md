# Tempo: your games, your coach

Tempo turns your Chess.com games into a personal chess coach. It pulls your games from the
public Chess.com API, analyses every move with **Stockfish** on your own computer, and builds
a warm, phone-friendly dashboard you can add to your home screen.

## What you get

- **Game review**: every move labelled (brilliant, great, best… mistake, miss, blunder), a plain
  explanation of what went wrong and what was better, Hint / Best / Retry, autoplay.
- **Insights**: long-term patterns (when, how and why you blunder), your openings and where they go
  wrong, the tactics you miss or fall for, and the positional weaknesses your own moves create.
- **Train**: puzzles built from your own mistakes, filterable by theme or tactic, plus "learn from
  your positions" cards with the move you played and the better one.
- **Coach**: feedback on your last 15 games, monthly goals with a weekly check-in.
- Per time control (3+0 vs 3+2 vs 10+0…), dark mode, eight piece sets, haptics on iPhone.

## Run it yourself (macOS)

```bash
./kit/setup.sh                          # Homebrew → Stockfish + Python + python-chess
./kit/run.sh YOUR_CHESSCOM_USERNAME     # analyse ~100 recent games per format, open the dashboard
```

Or open the folder in Claude Code and paste `kit/PROMPT.txt`; `kit/CLAUDE.md` tells it what to do.
The first run takes 10–30 minutes at low priority; analysed games are cached.

## How it works

| File | Role |
|---|---|
| `analyze.py` | Fetches games (Chess.com Published-Data API), runs Stockfish (depth 13, multi-PV 2), labels moves, caches results |
| `themes.py` | Tactic motifs (fork, pin, skewer, discovered attack…) and strategic features (pawn structure, king safety, open files) |
| `build.py` | Aggregates everything into `summary.json`, per-game files, puzzles and goals; writes the static site |
| `template.html` | The whole app: one HTML file, vanilla JS + Chart.js + chess.js |
| `start.html`, `privacy.html`, `terms.html`, `about.html` | Public landing and legal pages |
| `server/tempo_auth.py` | Optional tiny auth service (access codes) for hosting a few private dashboards behind nginx |

Move labels follow Chess.com's categories but are an approximation based on the change in winning
chances; Chess.com does not publish its formula.

## Credits

Stockfish (GPLv3), python-chess (GPLv3), Chart.js (MIT), chess.js (BSD-2-Clause), Fraunces and
Manrope fonts (SIL OFL). Piece sets from the Lichess project. See `static/pieces/CREDITS.md`: some
sets are CC BY-NC-SA (non-commercial use only).

Not affiliated with, endorsed by or sponsored by Chess.com. Chess.com is a trademark of its owner.

## License

GPL-3.0 (see `LICENSE`). Piece sets keep their own licences.
