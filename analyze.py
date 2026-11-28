"""Tempo analysis pipeline.
  .venv/bin/python analyze.py [--rapid 100] [--blitz 60] [--workers 4]
1. Fetches every game from the Chess.com public API.
2. Runs Stockfish on the most recent N rapid + M blitz games (cached in cache/, so reruns are incremental).
3. Writes data.json for build.py.
Move labels approximate Chess.com's scheme from win-% drop; Chess.com's exact formula is not public.
"""
import calendar, io, json, math, os, re, subprocess, sys, time
from concurrent.futures import ProcessPoolExecutor
import chess, chess.pgn, chess.engine

# one profile per player; the owner's files keep their original names
LOCAL = json.load(open("tempo.local.json")) if os.path.exists("tempo.local.json") else {}  # private owner settings
OWNER = LOCAL.get("owner", "")
USER = (sys.argv[sys.argv.index("--user") + 1] if "--user" in sys.argv else OWNER).lower()
if not USER: sys.exit("Usage: analyze.py --user YOUR_CHESSCOM_USERNAME")
SUFFIX = "" if USER == OWNER else f"-{USER}"
CACHE = "cache" + SUFFIX
SF = os.environ.get("TEMPO_SF", "/opt/homebrew/bin/stockfish")  # the server sets its own path
DEPTH = 13
ARCHIVE_SETTLE = 2 * 86400  # seconds after a month's end (UTC) before its Chess.com archive is taken as final
DRAWS = {"agreed", "repetition", "stalemate", "insufficient", "50move", "timevsinsufficient"}
TAGS = ["brilliant", "great", "best", "excellent", "good", "book", "inaccuracy", "mistake", "miss", "blunder"]
VAL = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


def arg(name, default):
    return int(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


def get(url):
    # a time limit and a few retries (timeouts, 429, 5xx), so one slow or refused request doesn't fail a whole run
    out = subprocess.run(["curl", "-sf", "-m", "90", "--retry", "3", "--retry-delay", "10",
                          "-A", "Tempo chess coach (hello.tempo.chess@gmail.com)", url], capture_output=True, check=True)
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


WP_M100, WP_P100 = win_pct(-100), win_pct(100)
WP_M600, WP_P600 = win_pct(-600), win_pct(600)


def game_accuracy(plies, mine):
    """Accuracy over the moves that test the player: book moves and moves played with the game already
    decided (|eval| > 6 pawns before the move) are left out, as they inflate or deflate the number for free.
    Falls back to every move when nothing is left."""
    side = [p for p in plies if p["mine"] == mine]
    keep = [p["drop"] for p in side if p.get("tag") != "book" and WP_M600 <= p.get("wp_before", 50) <= WP_P600]
    return accuracy(keep or [p["drop"] for p in side])


def material(board, color):
    return sum(VAL[p.piece_type] for p in board.piece_map().values() if p.color == color)


def balance(board, color):
    """Material of `color` minus the opponent's (pawn 1, minor 3, rook 5, queen 9)."""
    return material(board, color) - material(board, not color)


def _val_on(board, sq, promo_sq=None):
    pc = board.piece_at(sq)
    if not pc:
        return 0
    return 1 if sq == promo_sq else VAL[pc.piece_type]  # a freshly promoted piece only cost a pawn


def legal_captures(board, sq):
    """Captures the side to move can LEGALLY make on `sq` (pins and checks respected)."""
    if board.piece_at(sq) is None:
        return []
    return [m for m in board.legal_moves if m.to_square == sq]


def see(board, sq, promo_sq=None):
    """Static exchange: the most material the side to move wins by capturing on `sq`
    (least valuable attacker first, legal moves only; they can always stop, so the result is >= 0)."""
    caps = legal_captures(board, sq)
    if not caps:
        return 0
    m = min(caps, key=lambda c: (VAL[board.piece_at(c.from_square).piece_type] or 99, c.promotion or 0))
    gain = _val_on(board, sq, promo_sq)
    b = board.copy(stack=False)
    b.push(m)
    return max(0, gain - see(b, sq))


def captured_value(board, mv):
    if board.is_en_passant(mv):
        return 1
    pc = board.piece_at(mv.to_square)
    return VAL[pc.piece_type] if pc else 0


def move_context(before, mv, prev_uci=None):
    """Facts the labels need that can't be recovered from the stored position after the move:
    number of legal moves, answering a check, taking back on the square the previous move captured on,
    taking a piece that can't be taken back."""
    ctx = {"nlegal": before.legal_moves.count()}
    if before.is_check():
        ctx["incheck"] = True
    if before.is_capture(mv):
        if prev_uci and mv.to_square == chess.parse_square(prev_uci[2:4]):
            ctx["recap"] = True
        after = before.copy(stack=False); after.push(mv)
        if not legal_captures(after, mv.to_square):
            ctx["freecap"] = True
    return ctx


def is_sacrifice(board_before, mv, board_after, pv=None):
    """A real sacrifice: the moved piece (minor or more; a promoted piece counts as a pawn) can be LEGALLY
    taken and the exchange costs us material (at least a point, as Chess.com counts it), or the engine line
    shows us 2+ points down after their capture and still 2+ down two plies later (a line that ends in our
    checkmate earlier counts too). Promoted pieces count as the pawn they cost for as long as they are on the
    board. Never when in check or with 3 or fewer legal moves."""
    if board_before.is_check() or board_before.legal_moves.count() <= 3:
        return False
    pc = board_after.piece_at(mv.to_square)
    if not pc:
        return False
    me = pc.color
    promo_sq = mv.to_square if mv.promotion else None
    moved_val = 1 if mv.promotion else VAL[pc.piece_type]
    if moved_val >= 3 and legal_captures(board_after, mv.to_square):
        if captured_value(board_before, mv) - see(board_after, mv.to_square, promo_sq) <= -1:  # gives up material, as Chess.com counts it
            return True
    if pv and len(pv) >= 2 and pv[0] == mv:
        start = balance(board_before, me)
        b = board_before.copy(stack=False)
        promo = {}  # square of a piece promoted in this line -> (colour, points it is worth beyond the pawn it cost)
        bal = []
        for k, m in enumerate(pv[:4]):
            if m not in b.legal_moves:
                return False
            if k == 1 and not b.is_capture(m):
                return False  # they don't take anything: no sacrifice
            promo.pop(m.to_square, None)  # a promoted piece taken here is gone
            if m.from_square in promo:
                promo[m.to_square] = promo.pop(m.from_square)
            if m.promotion:
                promo[m.to_square] = (b.turn, VAL[m.promotion] - 1)
            b.push(m)
            bal.append(balance(b, me) - sum(v if c == me else -v for c, v in promo.values()))
        if len(bal) >= 4:
            return bal[1] <= start - 2 and bal[3] <= start - 2
        if b.is_checkmate() and b.turn != me:  # a shorter line that ends in our mate
            return bal[1] <= start - 2
    return False


_SAN = r"(?:[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8](?:=?[QRBN])?|O-O(?:-O)?)[+#]?"


def theory_plies(opening):
    """How many plies Chess.com's opening name (or ECO URL) covers, read from its move tokens:
    "... Variation 3.Bf4 Nf6 4.e3" -> 7 plies. None when the name has no moves in it."""
    if not opening:
        return None
    s = opening.rsplit("/", 1)[-1].replace("-", " ")
    s = re.sub(r"\bO O O\b", "O-O-O", s)
    s = re.sub(r"\bO O\b", "O-O", s)
    last = None
    for num, dots, bare in re.findall(r"(\d+)(\.{3}|\.)\s*" + _SAN + r"|(?<![\w.])(" + _SAN + r")(?!\w)", s):
        if num:
            last = 2 * int(num) - (1 if dots == "..." else 2)
        elif bare and last is not None:
            last += 1
    return None if last is None else last + 1


def _is_trade(before, played, after, reply):
    """Their capture only finishes an exchange we started (we took something at least as valuable)."""
    if before is None or played is None or reply is None:
        return False
    took = captured_value(before, played)
    lost = after.piece_at(reply.to_square)
    return bool(took and lost and reply.to_square == played.to_square and took >= VAL[lost.piece_type])


def blunder_type(board_after, reply, reply_score, mover, wp_before=None, before=None, played=None, pv=None):
    """Why was it a blunder? Built from the opponent's best reply (and the engine line after it when known).
    The tactical cause always wins; being clearly winning beforehand is a separate flag (while_winning)."""
    if board_after.is_stalemate():
        return "stalemate"
    sc = reply_score.pov(not mover) if reply_score is not None else None
    if sc is not None and sc.is_mate() and sc.mate() > 0:
        return "allowed mate" if sc.mate() <= 4 else "let them attack"
    if reply is None or reply not in board_after.legal_moves:
        return "other"
    if _is_trade(before, played, board_after, reply):
        return "other"
    tgt = board_after.piece_at(reply.to_square)
    if tgt and tgt.color == mover and VAL[tgt.piece_type] >= 3 and see(board_after, reply.to_square) >= 2:
        return "hung piece"
    b2 = board_after.copy(stack=False); b2.push(reply)
    piece = b2.piece_at(reply.to_square)
    if piece and piece.piece_type != chess.KING:
        fv = VAL[piece.piece_type]
        targets = [s for s in b2.attacks(reply.to_square)
                   if b2.piece_at(s) and b2.piece_at(s).color == mover and b2.piece_at(s).piece_type != chess.PAWN
                   and (b2.piece_at(s).piece_type == chess.KING or VAL[b2.piece_at(s).piece_type] > fv or not b2.attackers(mover, s))]
        if len(targets) >= 2:
            if pv and len(pv) >= 3 and pv[0] == reply:  # the engine line really wins material
                b = board_after.copy(stack=False)
                for m in pv[:5]:
                    if m not in b.legal_moves: break
                    b.push(m)
                gain = balance(b, not mover) - balance(board_after, not mover)
            else:  # no line stored: the forking piece must at least be safe to sit there
                gain = 2 if see(b2, reply.to_square) < 2 else 0
            if gain >= 2:
                return "fork"
    return "other"


def classify(p, prev_opp_drop, theory=None):
    """Label one move. `theory` = plies covered by the game's named opening line (None if unknown).
    Optional context on p (set by review/relabel): nlegal, incheck, recap, freecap, wp_second."""
    d, ply, wb, wa = p["drop"], p["ply"], p["wp_before"], p["wp_after"]
    nl = p.get("nlegal")
    forced = nl is not None and (nl <= 1 or (p.get("incheck") and nl <= 2))
    disagreed = p.get("bcheck") and p.get("wp_second") is not None and p["wp_second"] >= wb  # a deeper search preferred another move
    if (p["is_best"] and p["sac"] and (wb <= 97 or wa >= 99.9) and wa >= 50 and ply >= 10 and not p.get("incheck") and (nl is None or nl > 3)
            and not disagreed):  # roughly Chess.com's standard: a sound sacrifice; when already crushing only if it forces mate
        return "brilliant"
    if p["is_best"] and p["only_move"] and 30 <= wb <= 75 and not p.get("recap") and not p.get("freecap") and not forced:
        return "great"  # the one move that holds or wins; never just taking back or taking a free piece
    in_line = ply < theory if theory else ply < 16
    if (in_line and d <= 3 and WP_M100 < wb < WP_P100 and not (p.get("freecap") and not p.get("recap"))  # winning a loose piece isn't book
            and (theory or p["is_best"] or d <= 2)):
        return "book"
    if d >= 20:
        return "blunder"
    if prev_opp_drop >= 15 and wb >= 65 and not p["is_best"] and d >= 5 and (wa < 60 or d >= 10):
        return "miss"
    if p["is_best"]: return "best"
    if d <= 2: return "excellent"
    if d <= 5: return "good"
    if d <= 10: return "inaccuracy"
    return "mistake"


QUIET = ("book", "best", "excellent", "good")
BAD = ("blunder", "mistake", "miss")
LABEL_VERSION = 2  # bump when the label or blunder-cause rules change: build.py re-bases stored goals made under older rules
_CTX = ("nlegal", "incheck", "recap", "freecap", "why", "while_winning")


def uci_moves(ucis):
    """A stored engine line as moves ([] when there is none or it's broken)."""
    try:
        return [chess.Move.from_uci(u) for u in ucis or []]
    except ValueError:
        return []


def label_ply(P, i, theory, before=None, after=None, over=None, pv=None, reply=None, reply_score=None, reply_pv=None):
    """THE labelling of ply i, shared by review() (bulk analysis), relabel.py (old caches) and deepcheck.py
    (deeper re-check), so the three can never drift apart. P[i] must already hold the engine numbers
    (uci, fen, drop, is_best, only_move, wp_before, wp_after and wp_second/bcheck when known); this sets the
    move context, sac, tag, and for blunders/mistakes/misses why, while_winning and mate_in.
      pv           engine line from the position before the move (for the sacrifice check)
      reply, reply_score, reply_pv   the opponent's best answer after the move, its score and line
    Boards are rebuilt from the stored positions when not passed in."""
    p = P[i]
    if before is None:
        before = chess.Board(P[i - 1]["fen"] if i else chess.STARTING_FEN)
    if after is None:
        after = chess.Board(p["fen"])
    if over is None:
        over = after.is_game_over()
    mv = chess.Move.from_uci(p["uci"])
    mover = before.turn
    prev_uci = None
    if i:  # did the previous move capture? (for "taking back")
        b0 = chess.Board(P[i - 2]["fen"] if i > 1 else chess.STARTING_FEN)
        m0 = chess.Move.from_uci(P[i - 1]["uci"])
        if m0 in b0.legal_moves and b0.is_capture(m0):
            prev_uci = P[i - 1]["uci"]
    for k in _CTX:
        p.pop(k, None)
    p.update(move_context(before.copy(stack=False), mv, prev_uci))
    p["sac"] = bool((not over) and p["is_best"] and is_sacrifice(before, mv, after, pv))
    p["tag"] = classify(p, P[i - 1]["drop"] if i else 0, theory)
    mate_in = None
    if p["tag"] in BAD:
        if after.is_stalemate():
            p["why"] = "stalemate"
        elif not over:
            p["why"] = blunder_type(after, reply, reply_score, mover, p["wp_before"], before, mv, reply_pv)
            sc = reply_score.pov(not mover) if reply_score is not None else None
            if sc is not None and sc.is_mate() and sc.mate() > 0:
                mate_in = sc.mate()  # stored, so a later relabel knows how long the mate was
        if p["wp_before"] >= 85:
            p["while_winning"] = True
    if mate_in:
        p["mate_in"] = mate_in
    else:
        p.pop("mate_in", None)
    return p


def game_summary(P):
    """Per-game accuracy, label counts and best position, always from the current labels."""
    side = lambda mine: [p for p in P if p["mine"] == mine]
    return {"accuracy": {"me": game_accuracy(P, True), "opp": game_accuracy(P, False)},
            "counts": {"me": {t: sum(p["tag"] == t for p in side(True)) for t in TAGS},
                       "opp": {t: sum(p["tag"] == t for p in side(False)) for t in TAGS}},
            "max_wp": max((p["wp_after"] for p in side(True)), default=50)}


def _pgn(g):
    """The game's PGN: on the row for the running month, else re-read from the month's saved archive."""
    if "pgn" in g:
        return g["pgn"]
    for x in json.load(open(g["src"]))["games"]:
        if x.get("url") == g["url"]:
            return x["pgn"]
    raise KeyError(g["url"])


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
    pg = chess.pgn.read_game(io.StringIO(_pgn(g)))
    theory = theory_plies(pg.headers.get("ECOUrl") or g.get("opening"))
    board = pg.board()
    my = chess.WHITE if g["color"] == "white" else chess.BLACK
    info = eng.analyse(board, lim, multipv=2)
    plies, pvs = [], []
    for i, node in enumerate(pg.mainline()):
        mv = node.move
        mover = board.turn
        best = info[0]["pv"][0]
        line = info[0].get("pv", [])[:6]
        wp_before = win_pct(cp_of(info[0]["score"], mover))
        wp_second = win_pct(cp_of(info[1]["score"], mover)) if len(info) > 1 else None
        only = wp_second is not None and wp_before - wp_second >= 15 and wp_before >= 30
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
             "clock": node.clock(),
             "phase": "opening" if i < 20 else ("endgame" if material(board, chess.WHITE) + material(board, chess.BLACK) <= 26 else "middlegame")}
        if wp_second is not None:
            p["wp_second"] = round(wp_second, 1)
        plies.append(p)
        rpv = (info[0].get("pv") or []) if info else []
        label_ply(plies, i, theory, before, board, over, line, rpv[0] if rpv else None, info[0]["score"] if info else None, rpv)
        pvs.append([m.uci() for m in line])
        if over:
            break
    eng.quit()
    # keep the engine line (6 plies) where an explanation can use it: key moves and the move right after them
    for i, p in enumerate(plies):
        if p["tag"] not in QUIET or (i and plies[i - 1]["tag"] not in QUIET):
            p["pv"] = pvs[i]
    res = {"url": g["url"], "plies": plies, "theory": theory, "labels": LABEL_VERSION,
           "end": g.get("end"), "analysed": int(time.time()),  # deepcheck's "recent" filter reads these, not the file time
           **game_summary(plies)}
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
    os.makedirs(CACHE, exist_ok=True)
    # Chess.com's monthly archives turn over at midnight Pacific time (07:00 or 08:00 UTC on the 1st), not at midnight
    # UTC. So a month only counts as finished two days after it ended in UTC, and a saved copy is only trusted when it
    # was written after that point (one saved too early is fetched again). Without this, games played in the first
    # hours of the 1st land in an archive that was already saved and are never seen.
    now = time.time()
    open_months = {time.strftime("%Y/%m", time.gmtime(t)) for t in (now, now - ARCHIVE_SETTLE)}

    def settled(url, keep):
        y, m = int(url.rstrip("/")[-7:-3]), int(url.rstrip("/")[-2:])
        return os.path.getmtime(keep) >= calendar.timegm((y + (m == 12), m % 12 + 1, 1, 0, 0, 0)) + ARCHIVE_SETTLE

    def months():
        """(games, saved archive file or None), month by month, so only one month's archive is in memory at a time."""
        for url in get(f"https://api.chess.com/pub/player/{USER}/games/archives")["archives"]:
            # finished months never change: keep a copy so later runs only fetch the current month
            keep = os.path.join(CACHE, "archive-" + url.rstrip("/").replace("/", "-")[-7:] + ".json")
            done = not any(url.rstrip("/").endswith(m) for m in open_months)
            if done and os.path.exists(keep) and settled(url, keep):
                try:
                    yield json.load(open(keep))["games"], keep
                    continue
                except (OSError, ValueError, KeyError):
                    pass  # broken copy (interrupted write): fetch the month again
            month = get(url)
            if done:
                with open(keep + ".tmp", "w") as f:
                    json.dump(month, f)
                os.replace(keep + ".tmp", keep)  # atomic, so a kill never leaves half an archive
            time.sleep(0.2)
            yield month["games"], (keep if done else None)

    rows = []
    for g, src in ((g, src) for games, src in months() for g in games):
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
                     "opening": name, "family": family(name), "moves": (nply + 1) // 2, "castled": castled,
                     # the PGN is only needed to analyse a game: finished months re-read it from their archive file
                     **({"src": src} if src else {"pgn": g["pgn"]})})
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
    tmp = f"data{SUFFIX}.json.tmp"  # write then rename, so an interrupted run never leaves a half-written file
    # the reviews are written one by one as they come in, so they are never all in memory at once
    with open(tmp, "w") as f, ProcessPoolExecutor(max_workers=arg("--workers", 4)) as ex:
        head = {"generated": int(time.time()), "stats": stats, "profile": profile,
                # how far back this run analyses every game (--days), so the site can say what the analysis covers
                "analysis": {"days": arg("--days", 365) if "--days" in sys.argv else None},
                "games": [{k: v for k, v in r.items() if k not in ("pgn", "src", "cache")} for r in rows]}
        f.write(json.dumps(head)[:-1] + ', "reviews": {')
        seen, n = set(), 0
        for k in range(0, len(pick), 40):  # in batches, so finished reviews can't pile up faster than they are written
            for res in ex.map(review, pick[k:k + 40]):
                n += 1
                if res["url"] not in seen:
                    f.write((", " if seen else "") + json.dumps(res["url"]) + ": " + json.dumps(res))
                    seen.add(res["url"])
                if n % 10 == 0: print(f"  reviewed {n}/{len(pick)}", flush=True)
        f.write("}}")
    os.replace(tmp, f"data{SUFFIX}.json")
    print(f"wrote data{SUFFIX}.json", flush=True)


if __name__ == "__main__":
    main()
