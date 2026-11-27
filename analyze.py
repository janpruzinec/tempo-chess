"""Tempo analysis pipeline.
  .venv/bin/python analyze.py [--rapid 100] [--blitz 60] [--workers 4]
1. Fetches every game from the Chess.com public API.
2. Runs Stockfish on the most recent N rapid + M blitz games (cached in cache/, so reruns are incremental).
3. Writes data.json for build.py.
Move labels approximate Chess.com's scheme from win-% drop; Chess.com's exact formula is not public.
"""
import io, json, math, os, subprocess, sys, time
from concurrent.futures import ProcessPoolExecutor
import chess, chess.pgn, chess.engine

# one profile per player; the owner's files keep their original names
LOCAL = json.load(open("tempo.local.json")) if os.path.exists("tempo.local.json") else {}  # private owner settings
OWNER = LOCAL.get("owner", "")
USER = (sys.argv[sys.argv.index("--user") + 1] if "--user" in sys.argv else OWNER).lower()
if not USER: sys.exit("Usage: analyze.py --user YOUR_CHESSCOM_USERNAME")
SUFFIX = "" if USER == OWNER else f"-{USER}"
CACHE = "cache" + SUFFIX
SF = "/opt/homebrew/bin/stockfish"
DEPTH = 13
DRAWS = {"agreed", "repetition", "stalemate", "insufficient", "50move", "timevsinsufficient"}
TAGS = ["brilliant", "great", "best", "excellent", "good", "book", "inaccuracy", "mistake", "miss", "blunder"]
VAL = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


def arg(name, default):
    return int(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


def get(url):
    out = subprocess.run(["curl", "-sf", "-A", "Tempo chess coach (hello.tempo.chess@gmail.com)", url], capture_output=True, check=True)
    return json.loads(out.stdout)


def opening_name(g):
    eco = g.get("eco", "")
    return (eco.rsplit("/", 1)[-1] if "/openings/" in eco else "Unknown").replace("-", " ")


def family(name):
    n = name.lower()
    if "caro kann" in n: return "Caro-Kann"
    if "london" in n or "zukertort" in n or "queens pawn" in n: return "London / d4 setups"
    return "Other"


def win_pct(cp):
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def cp_of(score, pov):
    return score.pov(pov).score(mate_score=10000)


def accuracy(drops):
    if not drops: return None
    return round(sum(max(0, min(100, 103.1668 * math.exp(-0.04354 * d) - 3.1669)) for d in drops) / len(drops), 1)


def material(board, color):
    return sum(VAL[p.piece_type] for p in board.piece_map().values() if p.color == color)


def is_sacrifice(board_before, mv, board_after):
    """Moved piece (>= minor) lands where the opponent can take it for profit, and the move
    itself was not a capture of equal-or-greater value (so ordinary trades don't count)."""
    pc = board_after.piece_at(mv.to_square)
    if not pc or VAL[pc.piece_type] < 3:
        return False
    captured = board_before.piece_at(mv.to_square)
    if captured and VAL[captured.piece_type] >= VAL[pc.piece_type]:
        return False
    att = board_after.attackers(not pc.color, mv.to_square)
    if not att:
        return False
    cheapest = min(VAL[board_after.piece_at(a).piece_type] or 99 for a in att)
    defended = bool(board_after.attackers(pc.color, mv.to_square))
    return (not defended) or cheapest < VAL[pc.piece_type]


def blunder_type(board_after, reply, reply_score, mover, wp_before):
    """Why was it a blunder? Uses the opponent's best reply."""
    if reply_score.pov(not mover).is_mate() and reply_score.pov(not mover).mate() > 0:
        return "allowed mate"
    if reply is not None:
        tgt = board_after.piece_at(reply.to_square)
        b2 = board_after.copy(); b2.push(reply)
        piece = b2.piece_at(reply.to_square)
        forked = [s for s in b2.attacks(reply.to_square)
                  if b2.piece_at(s) and b2.piece_at(s).color == mover and VAL[b2.piece_at(s).piece_type] >= 3
                  or (b2.piece_at(s) and b2.piece_at(s).piece_type == chess.KING and b2.piece_at(s).color == mover)]
        if piece and piece.piece_type in (chess.KNIGHT, chess.PAWN, chess.BISHOP, chess.QUEEN) and len(forked) >= 2:
            return "fork"
        if tgt and tgt.color == mover and VAL[tgt.piece_type] >= 3:
            return "hung piece"
    if wp_before >= 85:
        return "threw a winning position"
    return "other"


def classify(p, prev_opp_drop):
    d, ply = p["drop"], p["ply"]
    if p["is_best"] and p["sac"] and p["wp_before"] < 95 and p["wp_after"] >= 50 and ply >= 10:
        return "brilliant"
    if ply < 16 and d <= 3:  # stand-in for an opening book (no book file): early, essentially no loss
        return "book"
    if p["is_best"] and p["only_move"]:
        return "great"
    if d >= 20:
        return "blunder"
    if prev_opp_drop >= 10 and d >= 5 and not p["is_best"]:
        return "miss"
    if p["is_best"]: return "best"
    if d <= 2: return "excellent"
    if d <= 5: return "good"
    if d <= 10: return "inaccuracy"
    return "mistake"


def review(g):
    os.makedirs(g["cache"], exist_ok=True)
    cpath = os.path.join(g["cache"], g["url"].rsplit("/", 1)[-1] + f"_d{DEPTH}.json")
    if os.path.exists(cpath):
        try:
            return json.load(open(cpath))
        except ValueError:
            pass  # half-written file from an interrupted run: redo it
    eng = chess.engine.SimpleEngine.popen_uci(SF)
    eng.configure({"Threads": 1, "Hash": 32})
    lim = chess.engine.Limit(depth=DEPTH)
    pg = chess.pgn.read_game(io.StringIO(g["pgn"]))
    board = pg.board()
    my = chess.WHITE if g["color"] == "white" else chess.BLACK
    info = eng.analyse(board, lim, multipv=2)
    plies, prev_drop = [], {chess.WHITE: 0, chess.BLACK: 0}
    for i, node in enumerate(pg.mainline()):
        mv = node.move
        mover = board.turn
        best = info[0]["pv"][0]
        wp_before = win_pct(cp_of(info[0]["score"], mover))
        only = len(info) > 1 and wp_before - win_pct(cp_of(info[1]["score"], mover)) >= 15 and wp_before >= 30
        san, best_san = board.san(mv), board.san(best)
        before = board.copy()
        board.push(mv)
        over = board.is_game_over()
        info = eng.analyse(board, lim, multipv=2) if not over else None
        after_cp = 10000 if board.is_checkmate() else 0 if over else cp_of(info[0]["score"], mover)
        wp_after = win_pct(after_cp)
        p = {"ply": i, "san": san, "uci": mv.uci(), "fen": board.fen(), "mine": mover == my,
             "eval": max(-1500, min(1500, after_cp if mover == my else -after_cp)),
             "drop": round(max(0.0, wp_before - wp_after), 1), "is_best": mv == best,
             "best": None if mv == best else best_san, "only_move": only,
             "wp_before": round(wp_before, 1), "wp_after": round(wp_after, 1),
             "sac": (not over) and mv == best and is_sacrifice(before, mv, board),
             "clock": node.clock(),
             "phase": "opening" if i < 20 else ("endgame" if material(board, chess.WHITE) + material(board, chess.BLACK) <= 26 else "middlegame")}
        p["tag"] = classify(p, prev_drop[not mover])
        if p["tag"] in ("blunder", "mistake", "miss") and not over:
            p["why"] = blunder_type(board, info[0]["pv"][0] if info[0].get("pv") else None, info[0]["score"], mover, wp_before)
        prev_drop[mover] = p["drop"]
        plies.append(p)
        if over:
            break
    eng.quit()
    side = lambda mine: [p for p in plies if p["mine"] == mine]
    res = {"url": g["url"], "plies": plies,
           "accuracy": {"me": accuracy([p["drop"] for p in side(True)]), "opp": accuracy([p["drop"] for p in side(False)])},
           "counts": {"me": {t: sum(p["tag"] == t for p in side(True)) for t in TAGS},
                      "opp": {t: sum(p["tag"] == t for p in side(False)) for t in TAGS}},
           "max_wp": max((p["wp_after"] for p in side(True)), default=50)}
    json.dump(res, open(cpath + ".tmp", "w"))
    os.replace(cpath + ".tmp", cpath)  # atomic, so a kill never leaves a broken cache file
    return res


def main():
    stats = get(f"https://api.chess.com/pub/player/{USER}/stats")
    try:
        prof = get(f"https://api.chess.com/pub/player/{USER}")
        country = prof.get("country", "").rsplit("/", 1)[-1]
        profile = {k: prof.get(k) for k in ("username", "name", "avatar", "joined", "last_online", "title", "status", "followers")}
        profile["country"] = country
    except Exception:
        profile = {}
    games = []
    for url in get(f"https://api.chess.com/pub/player/{USER}/games/archives")["archives"]:
        games += get(url)["games"]
        time.sleep(0.2)
    rows = []
    for g in games:
        if g.get("rules") != "chess" or "pgn" not in g:
            continue
        me = "white" if g["white"]["username"].lower() == USER else "black"
        op = "black" if me == "white" else "white"
        res = g[me]["result"]
        outcome = "W" if res == "win" else ("D" if res in DRAWS else "L")
        pg = chess.pgn.read_game(io.StringIO(g["pgn"]))
        board, castled, nply = pg.board(), None, 0
        for mv in pg.mainline_moves():
            if castled is None and board.turn == (me == "white") and board.is_castling(mv):
                castled = board.fullmove_number
            board.push(mv); nply += 1
        name = opening_name(g)
        rows.append({"url": g["url"], "end": g["end_time"], "tc": g["time_class"], "time_control": g["time_control"],
                     "color": me, "outcome": outcome, "how": g[op]["result"] if outcome == "W" else res,
                     "rating": g[me]["rating"], "opp": g[op]["username"], "opp_rating": g[op]["rating"],
                     "opening": name, "family": family(name), "moves": (nply + 1) // 2, "castled": castled, "pgn": g["pgn"]})
    rows.sort(key=lambda r: r["end"])
    print(f"{len(rows)} games fetched", flush=True)

    def last(tc, n):
        xs = [r for r in rows if r["tc"] == tc and r["moves"] >= 6]
        return xs[-n:] if n > 0 else []
    pick = last("rapid", arg("--rapid", 100)) + last("blitz", arg("--blitz", 60)) + last("bullet", arg("--bullet", 0))
    if "--days" in sys.argv:  # every game from the last N days, all formats
        since = time.time() - arg("--days", 365) * 86400
        pick += [r for r in rows if r["tc"] in ("rapid", "blitz", "bullet") and r["moves"] >= 6 and r["end"] >= since and r not in pick]
    if "--blitz-per-month" in sys.argv:  # spread blitz reviews over every month, for development trends
        per, seen = arg("--blitz-per-month", 30), {}
        for r in reversed([r for r in rows if r["tc"] == "blitz" and r["moves"] >= 6]):
            m = time.strftime("%Y-%m", time.localtime(r["end"]))
            if seen.get(m, 0) < per and r not in pick:
                pick.append(r); seen[m] = seen.get(m, 0) + 1
    for r in pick:
        r["cache"] = CACHE
    if "--cached-only" in sys.argv:  # build from what's already analysed, no engine
        pick = [r for r in pick if os.path.exists(os.path.join(CACHE, r["url"].rsplit("/", 1)[-1] + f"_d{DEPTH}.json"))]
    reviews = {}
    with ProcessPoolExecutor(max_workers=arg("--workers", 4)) as ex:
        for n, res in enumerate(ex.map(review, pick), 1):
            reviews[res["url"]] = res
            if n % 10 == 0: print(f"  reviewed {n}/{len(pick)}", flush=True)
    for r in rows:
        r.pop("pgn"); r.pop("cache", None)
    json.dump({"generated": int(time.time()), "stats": stats, "profile": profile, "games": rows, "reviews": reviews}, open(f"data{SUFFIX}.json", "w"))
    print(f"wrote data{SUFFIX}.json", flush=True)


if __name__ == "__main__":
    main()
