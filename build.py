"""Turn data[-user].json + notes[-user].json into the static site (site/ for the owner, site/<slug>/ for others).
  .venv/bin/python build.py [--user USERNAME] [--out SITE_DIR]
The output root is site/ unless --out or the TEMPO_OUT environment variable says otherwise."""
import json, sys, datetime as dt, collections as C, hashlib, math
import os, shutil
import chess
import analyze as A  # shared move-scoring helpers (accuracy rule, win %)

LOCAL = json.load(open("tempo.local.json")) if os.path.exists("tempo.local.json") else {}  # private owner settings
PARTNER = str(LOCAL.get("partner", "")).lower()  # a second always-on profile (head to head, notifications); set in the private settings file
OWNER = LOCAL.get("owner", "")
USER = (sys.argv[sys.argv.index("--user") + 1] if "--user" in sys.argv else OWNER).lower()
if not USER: sys.exit("Usage: build.py --user YOUR_CHESSCOM_USERNAME")
SUFFIX = "" if USER == OWNER else f"-{USER}"
notes = json.load(open(f"notes{SUFFIX}.json")) if os.path.exists(f"notes{SUFFIX}.json") else {}
_PLY_DROP = ("ply", "nlegal", "incheck", "recap", "freecap", "deep", "bcheck", "mate_in", "is_best", "sac")  # per-move fields the site never reads


def _slim(pairs):
    """JSON object hook: short strings (labels, moves) are shared and the per-move fields nothing here reads are
    dropped, which keeps a big profile well under the server's memory limit."""
    o = {k: (sys.intern(v) if type(v) is str and len(v) < 12 else v) for k, v in pairs}
    if "fen" in o:
        for k in _PLY_DROP: o.pop(k, None)
    return o


def _start_of(generated):
    """Owner: from owner_start in tempo.local.json; other players: the last 12 months."""
    return (dt.datetime.fromisoformat(LOCAL["owner_start"]).timestamp() if USER == OWNER and LOCAL.get("owner_start")
            else generated - 365 * 86400)


def load_data(path):
    """Read the data file without holding its whole text and all of its objects at once: the head (stats, games list)
    first, then one review at a time, keeping only the reviews of games inside the window."""
    dec = json.JSONDecoder(object_pairs_hook=_slim)
    ws = json.decoder.WHITESPACE.match
    mark = '"reviews": {'
    with open(path) as f:
        buf = f.read(1 << 20)
        while mark not in buf:
            chunk = f.read(1 << 20)
            if not chunk: raise ValueError("no reviews in " + path)
            buf += chunk
        k = buf.find(mark)
        head = dec.decode(buf[:k].rstrip().rstrip(",") + "}")
        since = _start_of(head["generated"])
        want = {g["url"] for g in head["games"] if g["end"] >= since}
        reviews, buf, pos = {}, buf[k + len(mark):], 0
        while True:
            try:
                i = ws(buf, pos).end()
                if buf[i] == ",": i = ws(buf, i + 1).end()
                if buf[i] == "}": break
                key, i = dec.raw_decode(buf, i)
                i = ws(buf, i).end()
                if buf[i] != ":": raise ValueError("unexpected layout")
                val, i = dec.raw_decode(buf, ws(buf, i + 1).end())
            except (ValueError, IndexError):  # the buffer ends inside this entry: read on and try it again
                chunk = f.read(1 << 20)
                if not chunk: raise ValueError("truncated " + path)
                buf, pos = buf[pos:] + chunk, 0
                continue
            pos = i
            if key in want: reviews[key] = val
    head["reviews"] = reviews
    return head


try:
    d = load_data(f"data{SUFFIX}.json")
except ValueError:  # a layout the streaming reader doesn't know: plain load
    with open(f"data{SUFFIX}.json") as _f:
        d = json.load(_f, object_pairs_hook=_slim)
SITE = (sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else os.environ.get("TEMPO_OUT") or "site").rstrip("/")
OUT = SITE + ("/" + notes["slug"] if notes.get("slug") else "")
os.makedirs(OUT, exist_ok=True)


def write_if_changed(path, data):
    """Write only when the bytes differ, so unchanged files keep their time stamp (and ETag)."""
    if isinstance(data, str):
        data = data.encode()
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def dump_if_changed(path, obj, **kw):
    return write_if_changed(path, json.dumps(obj, **kw))


def copy_if_changed(src, dst):
    """Copy with metadata (copy2) only when the content differs."""
    try:
        with open(src, "rb") as a, open(dst, "rb") as b:
            if a.read() == b.read():
                return False
    except OSError:
        pass
    shutil.copy2(src, dst)
    return True


def r1(x):
    return None if x is None else round(x, 1) + 0.0  # + 0.0: never "-0.0"


def mean_se(xs):
    """Mean and standard error of a list of numbers."""
    n = len(xs)
    if not n:
        return None, None
    m = sum(xs) / n
    if n < 2:
        return m, None
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    return m, math.sqrt(var / n)


def won3(r):
    """'Clearly winning': +3 or better on three of your moves in a row (one rule everywhere)."""
    ev = [p["eval"] for p in r["plies"] if p["mine"]]
    return any(all(v >= 300 for v in ev[k:k + 3]) for k in range(max(0, len(ev) - 2)))
TCS = ("rapid", "blitz", "bullet")
# ---- one name per mistake category: every generated label and sentence takes it from here (also sent as payload.labels) ----
CAT = {"hang": "Hanging pieces", "fork": "Forks", "mate": "Mating attacks", "checks": "Enemy checks", "pawns": "Loose pawns",
       "cca": "Checks and captures", "endgame": "Endgame technique", "convert": "Finishing won games", "other": "Positional slips",
       "punish": "Punish their mistakes", "fork_shot": "Forks", "mate_shot": "Mating attacks", "quiet": "Quiet tactics"}
WHY_CAT = {"hung piece": "hang", "fork": "fork", "dropped a pawn": "pawns", "let them attack": "mate", "allowed mate": "mate",
           "allowed a check": "checks", "missed a capture or check": "cca", "positional slip": "other",
           "endgame technique": "endgame"}  # blunder cause (the per-move "why") -> category
BLUNDERS_PG = "Blunders a game"


def why_name(w):
    """The category name of a blunder cause: "hung piece" -> "Hanging pieces". "other" stays "other" (the app's own word)."""
    return CAT[WHY_CAT[w]] if w in WHY_CAT else {"stalemate": "Stalemate"}.get(w, w)


def focus_metric_label(theme):
    """The result goal's title for one category: "Blunders a game: hanging pieces"."""
    return f"{BLUNDERS_PG}: {CAT[theme].lower()}"
START = _start_of(d["generated"])  # owner: from owner_start in tempo.local.json; other players: last 12 months
G = [g for g in d["games"] if g["end"] >= START]
d["games"] = None  # only the games in the window (G) are used from here on
for _g in G:  # owner's call: an abandoned game counts as a resignation
    if _g["how"] == "abandoned":
        _g["how"] = "resigned"
_inG = {g["url"] for g in G}
R = {u: r for u, r in d["reviews"].items() if u in _inG}
d["reviews"] = None  # R is the only reference now
# ---- split the vague "other" blunder type into something a player can act on ----
_V = {1: 1, 2: 3, 3: 3, 4: 5, 5: 9, 6: 0}
def _refine(g, r):
    P = r["plies"]; me = chess.WHITE if g["color"] == "white" else chess.BLACK
    bal = lambda b: sum(_V[q.piece_type] * (1 if q.color == me else -1) for q in b.piece_map().values())
    for i, p in enumerate(P):
        if p.get("why") in ("threw a winning position", "let a won game slip"):  # caches from before the relabel pass
            p["why"] = "other"
        if p.get("tag") in ("blunder", "mistake", "miss") and p.get("wp_before", 0) >= 85:
            p["while_winning"] = True  # kept as a flag; the cause is still the tactical one
        if not (p["mine"] and p.get("why") == "other"):
            continue
        if i + 1 >= len(P):
            p["why"] = "positional slip"; continue
        best = p.get("best") or ""
        try:
            after = chess.Board(p["fen"])
            nxt = P[i + 1] if i + 1 < len(P) else None
            rep = after.parse_san(nxt["best"] or nxt["san"]) if nxt else None
        except ValueError:
            rep = None
        before = chess.Board(P[i - 1]["fen"]) if i else chess.Board()
        lost = bal(before) - bal(chess.Board(P[min(i + 4, len(P) - 1)]["fen"]))
        b2 = after.copy()
        if rep: b2.push(rep)
        if rep and b2.is_check():
            p["why"] = "allowed a check"  # their best reply is a check; a real king attack ("let them attack", mate) is named by analyze
        elif (rep and after.is_capture(rep) and after.piece_at(rep.to_square) and after.piece_at(rep.to_square).piece_type == chess.PAWN) or 1 <= lost < 3:
            p["why"] = "dropped a pawn"
        elif ("x" in best or "+" in best):
            p["why"] = "missed a capture or check"
        elif p.get("phase") == "endgame":
            p["why"] = "endgame technique"
        else:
            p["why"] = "positional slip"
_GM = {g["url"]: g for g in G}
for _u, _r in R.items():
    _g = _GM.get(_u)
    if _g: _refine(_g, _r)
    # accuracy without book moves and decided positions (|eval| > 6); see analyze.game_accuracy
    _r["accuracy"] = {"me": A.game_accuracy(_r["plies"], True), "opp": A.game_accuracy(_r["plies"], False)}

# rating change per game = rating after this game minus rating after the previous game in the same rating pool
_last = {}
for _g in sorted(G, key=lambda g: g["end"]):
    _p = _last.get(_g["tc"])
    _g["rating_diff"] = (_g["rating"] - _p) if _p is not None else None
    _last[_g["tc"]] = _g["rating"]

ts = lambda s: dt.datetime.fromtimestamp(s)
wr = lambda xs: (round(100 * sum(x["outcome"] == "W" for x in xs) / len(xs)) if xs else None, len(xs))
wr10 = lambda xs: wr(xs) if len(xs) >= 10 else (None, len(xs))  # a win rate is only stated from 10 games

# ---- specific time controls (3+2 is not 5+0): the same aggregates as a class, keyed "blitz:180+2" ----
cls_of = lambda k: k.split(":", 1)[0]
def tc_label(tcs):
    """ "180+2" -> "3+2", "600" -> "10+0" """
    base, _, inc = tcs.partition("+")
    if "/" in base: return "Daily"
    m = int(base) // 60 if base.isdigit() else 0
    sec = int(base) % 60 if base.isdigit() else 0
    return (f"{m}" if not sec else f"{int(base)}s") + f"+{inc or 0}"
fmt_name = lambda k: k if ":" not in k else f"{tc_label(k.split(':', 1)[1])} {cls_of(k)}"  # "blitz:180+2" -> "3+2 blitz", for texts
in_fmt = lambda g, k: g["tc"] == k if ":" not in k else f'{g["tc"]}:{g["time_control"]}' == k
_an = C.Counter(f'{g["tc"]}:{g["time_control"]}' for g in G if g["url"] in R and g["tc"] in TCS)
_cl = C.Counter(g["tc"] for g in G if g["url"] in R)
TCX = []
for _tc in TCS:
    _ks = [k for k, n in _an.most_common() if cls_of(k) == _tc and n >= 30]  # 30 analysed games at least
    if len(_ks) == 1 and _an[_ks[0]] >= 0.95 * _cl[_tc]:
        _ks = []  # the class is (almost) only this time control: no duplicate option
    TCX += _ks
KEYS = TCS + tuple(TCX)

# ---- rating series & monthly ----
series = {tc: [[g["end"], g["rating"]] for g in G if in_fmt(g, tc)] for tc in KEYS}
monthly = C.OrderedDict()
for g in G:
    if g["tc"] not in TCS: continue
    m = ts(g["end"]).strftime("%Y-%m")
    row = monthly.setdefault(m, {tc: [] for tc in KEYS})
    for k in KEYS:
        if in_fmt(g, k): row[k].append(g)
monthly = [{"m": m, **{tc: wr(v[tc]) for tc in KEYS}} for m, v in monthly.items() if m >= ts(START).strftime("%Y-%m")]

# ---- recent window splits (last 90 days) ----
cut = d["generated"] - 90 * 86400
def splits(tc):
    X = [g for g in G if in_fmt(g, tc) and g["end"] >= cut]
    lost = [g for g in X if g["outcome"] == "L"]
    # tilt: next game in same tc started within 20 min of previous one ending
    after = {"W": [], "L": []}
    streak_after_2L = []
    for a, b in zip(X, X[1:]):
        if b["end"] - a["end"] < 20 * 60 + 1200 and a["outcome"] in after:
            after[a["outcome"]].append(b)
    for a, b, c in zip(X, X[1:], X[2:]):
        if a["outcome"] == b["outcome"] == "L" and c["end"] - b["end"] < 2400:
            streak_after_2L.append(c)
    return {"all": wr(X), "scope": f"last 90 days, all {fmt_name(tc)} games",
            "color": {c: wr([g for g in X if g["color"] == c]) for c in ("white", "black")},
            "family": sorted([[f"{f} ({c})", *wr([g for g in X if g['family'] == f and g['color'] == c])]
                              for f in {g["family"] for g in X} for c in ("white", "black")
                              if len([g for g in X if g['family'] == f and g['color'] == c]) >= 5], key=lambda r: -r[2]),
            "how": C.Counter(g["how"] for g in lost).most_common(),
            "tilt": {"after_win": wr10(after["W"]), "after_loss": wr10(after["L"]), "after_2_losses": wr10(streak_after_2L)},
            "castle": {"by10": wr([g for g in X if g["castled"] and g["castled"] <= 10 and g["moves"] > 15]),
                       "late": wr([g for g in X if (not g["castled"] or g["castled"] > 10) and g["moves"] > 15])}}
recent = {tc: splits(tc) for tc in KEYS}

# ---- engine aggregates ----
meta = {g["url"]: g for g in G}
def level_moves(r):
    """The player's moves played when the position before was roughly level (|eval| <= 1.5 pawns)."""
    P = r["plies"]
    return [p for i, p in enumerate(P) if p["mine"] and abs(P[i - 1]["eval"] if i else 0) <= 150]
CLOCK_MIN = 100  # moves in a clock bin before its blunder rate is shown (33 moves is two blunders either way)
LEVEL_SCOPE = "in level positions (within 1.5 pawns either way)"  # what the by-phase blunder rates are measured on


def clock_bins(mine, tc):
    """Blunder rate by time left, only for bins with CLOCK_MIN moves; [] unless two bins qualify (nothing to compare)."""
    out = []
    for lo, hi, lab in BINS[cls_of(tc)]:
        ms = [p for p in mine if p.get("clock") is not None and lo <= p["clock"] < hi]
        if len(ms) >= CLOCK_MIN:
            out.append([lab, round(100 * sum(p["tag"] == "blunder" for p in ms) / len(ms), 1), len(ms)])
    return out if len(out) >= 2 else []


BINS = {"rapid": [(0, 60, "<1 min"), (60, 180, "1–3 min"), (180, 360, "3–6 min"), (360, 1e9, "6+ min")],
        "blitz": [(0, 15, "<15s"), (15, 45, "15–45s"), (45, 90, "45–90s"), (90, 1e9, "90s+")],
        "bullet": [(0, 5, "<5s"), (5, 15, "5–15s"), (15, 30, "15–30s"), (30, 1e9, "30s+")]}
def engine(tc):
    revs = [(meta[u], r) for u, r in R.items() if in_fmt(meta[u], tc)]
    revs.sort(key=lambda x: x[0]["end"])
    if len(revs) < 10: return None  # too few analysed games in this format to show anything
    mine = [p for _, r in revs for p in r["plies"] if p["mine"]]
    level = [p for _, r in revs for p in level_moves(r)]
    phase = {}
    for ph in ("opening", "middlegame", "endgame"):  # only moves played in a roughly level position (|eval| <= 1.5)
        ms = [p for p in level if p["phase"] == ph]
        if len(ms) >= 30:  # a blunder rate needs 30 moves
            phase[ph] = [round(100 * sum(p["tag"] == "blunder" for p in ms) / len(ms), 1), len(ms)]
    clock = clock_bins(mine, tc)
    # blunder causes under the one category name each has everywhere ("Hanging pieces"); "other" stays "other"
    why = C.Counter(why_name(p.get("why", "other")) for p in mine if p["tag"] == "blunder").most_common()
    winning = [(g, r) for g, r in revs if won3(r)]
    lost_how = C.Counter(g["how"] for g, _ in winning if g["outcome"] == "L").most_common()
    lost_n = sum(n for _, n in lost_how)
    # "most ended ...": from 5 games, and one way clearly ahead (not a 1-1 or 3-3 split)
    lost_top = lost_how[0][0] if lost_n >= 5 and (len(lost_how) == 1 or lost_how[0][1] > lost_how[1][1]) else None
    labels = C.Counter(p["tag"] for p in mine)
    return {"n": len(revs), "from": revs[0][0]["end"], "to": revs[-1][0]["end"], "scope": f"all {len(revs)} analysed {fmt_name(tc)} games",
            "acc_series": [[g["end"], r["accuracy"]["me"], g["outcome"], g["url"].rsplit("/", 1)[-1]] for g, r in revs],
            "acc_avg": round(sum(r["accuracy"]["me"] for _, r in revs) / len(revs), 1),
            "opp_acc_avg": round(sum(r["accuracy"]["opp"] for _, r in revs) / len(revs), 1),
            "blunders_pg": round(labels["blunder"] / len(revs), 1),
            "misses_pg": round(labels["miss"] / len(revs), 1),
            "phase": phase, "phase_scope": LEVEL_SCOPE, "clock": clock, "clock_min": CLOCK_MIN, "why": why,
            "convert": [sum(g["outcome"] == "W" for g, _ in winning), len(winning),
                        sum(g["outcome"] == "L" for g, _ in winning)],
            # the page says "Most ended ...": only filled when one way is clearly the most common; the full counts are in winning_lost
            "winning_lost_how": lost_how if lost_top else [],
            "winning_lost": {"n": lost_n, "how": lost_how, "top": lost_top},
            "labels": labels}
eng = {tc: engine(tc) for tc in KEYS}


# ---- development over time (rapid, month by month, engine-reviewed games) ----
def development(tc):
    by = C.OrderedDict()
    for u, r in sorted(R.items(), key=lambda x: meta[x[0]]["end"]):
        g = meta[u]
        if not in_fmt(g, tc): continue
        by.setdefault(ts(g["end"]).strftime("%Y-%m"), []).append((g, r))
    out = []
    for m, xs in by.items():
        if len(xs) < 10:  # too few to compare months; the app can say "November: too few games yet"
            out.append({"m": m, "games": len(xs), "too_few": True}); continue
        mine = [p for _, r in xs for p in r["plies"] if p["mine"]]
        level = [p for _, r in xs for p in level_moves(r)]
        lab = C.Counter(p["tag"] for p in mine)
        def phase_rate(ph):
            ms = [p for p in level if p["phase"] == ph]
            return round(100 * sum(p["tag"] == "blunder" for p in ms) / len(ms), 1) if len(ms) >= 20 else None
        spm = []
        for g, r in xs:
            base, _, inc = g["time_control"].partition("+")
            cl = [p["clock"] for p in r["plies"] if p["mine"] and p.get("clock") is not None]
            if cl and base.isdigit():
                spm.append((int(base) + int(inc or 0) * len(cl) - cl[-1]) / len(cl))
        winning = [g for g, r in xs if won3(r)]
        out.append({"m": m, "n": len(xs), "win": round(100 * sum(g["outcome"] == "W" for g, _ in xs) / len(xs)),
                    "rating": round(sum(g["rating"] for g, _ in xs) / len(xs)),
                    "acc": round(sum(r["accuracy"]["me"] for _, r in xs) / len(xs), 1),
                    "blunders": round(lab["blunder"] / len(xs), 1), "mistakes": round(lab["mistake"] / len(xs), 1),
                    "misses": round(lab["miss"] / len(xs), 1),
                    "best_share": round(100 * (lab["best"] + lab["great"] + lab["brilliant"]) / max(1, len(mine))),
                    "ph": {ph: phase_rate(ph) for ph in ("opening", "middlegame", "endgame")},
                    "convert": round(100 * sum(g["outcome"] == "W" for g in winning) / len(winning)) if len(winning) >= 10 else None,
                    "sec_per_move": round(sum(spm) / len(spm), 1) if spm else None,
                    "len": round(sum(g["moves"] for g, _ in xs) / len(xs)),
                    "endgame_share": round(100 * sum(any(p["phase"] == "endgame" for p in r["plies"]) for _, r in xs) / len(xs)),
                    "castle": (lambda c: round(sum(c) / len(c), 1) if c else None)([g["castled"] for g, _ in xs if g["castled"]]),
                    "openings": C.Counter(f"{g['family']} ({g['color'][0].upper()})" for g, _ in xs).most_common(3)})
    return out
dev = {tc: development(tc) for tc in KEYS}


# ---- book rules (How to Win at Chess, 2023), checked on every reviewed game ----
def undeveloped_minors(fen, white):
    rows = fen.split()[0].split("/")
    row = rows[7] if white else rows[0]
    sq, f = {}, 0
    for c in row:
        if c.isdigit(): f += int(c)
        else: sq[f] = c; f += 1
    want = {1: "N", 6: "N", 2: "B", 5: "B"}
    return sum(1 for f, p in want.items() if sq.get(f) == (p if white else p.lower()))


def game_rule_stats(g, r):
    mine = [p for p in r["plies"] if p["mine"]]
    white = g["color"] == "white"
    ply10 = r["plies"][18 if white else 19] if len(r["plies"]) > 19 else None  # position after your 10th move
    base, _, inc = g["time_control"].partition("+")
    spent, prev = [], int(base) if base.isdigit() else None
    for p in mine:
        if p.get("clock") is None or prev is None: spent.append(None); continue
        spent.append(prev - p["clock"] + int(inc or 0)); prev = p["clock"]
    eg_win = any(p["phase"] == "endgame" and p["eval"] >= 300 for p in mine)
    return {
        "castled10": bool(g["castled"] and g["castled"] <= 10) if g["moves"] > 12 else None,
        "undeveloped": (undeveloped_minors(ply10["fen"], white) >= 2) if ply10 else None,
        "missed_cca": sum(1 for p in mine if p["best"] and ("x" in p["best"] or "+" in p["best"]) and p["drop"] >= 10),
        "allowed_tactic": sum(1 for p in mine if p["tag"] == "blunder" and p.get("why") in ("fork", "hung piece", "allowed mate")),
        "eg_win": eg_win, "eg_won": eg_win and g["outcome"] == "W",
        # advanced ("Next Level") checks
        "worse": any(p["eval"] <= -200 for p in mine), "saved": any(p["eval"] <= -200 for p in mine) and g["outcome"] in ("W", "D"),
        "won3": won3(r),
        "eg_moves": sum(1 for p in mine if p["phase"] == "endgame"), "eg_blunders": sum(1 for p in mine if p["phase"] == "endgame" and p["tag"] == "blunder"),
        "low_moves": sum(1 for p in mine if p.get("clock") is not None and base.isdigit() and p["clock"] < 0.1 * int(base)),
        "low_blunders": sum(1 for p in mine if p.get("clock") is not None and base.isdigit() and p["clock"] < 0.1 * int(base) and p["tag"] == "blunder"),
        "passive15": (undeveloped_minors(r["plies"][28 if white else 29]["fen"], white) >= 1) if len(r["plies"]) > 29 else None,
        "outcome": g["outcome"],
    }


RULES = [
    ("cca", "Checks, captures, attacks: look at them every move",
     "The book’s core routine (chapter 14): before you move, scan every check, capture and attack for both sides.",
     "Times a game the engine’s move was a check or capture you missed (cost ≥10% win chance)",
     "low", lambda S: sum(s["missed_cca"] for s in S) / len(S), "{:.1f} a game"),
    ("hang", "Don’t hang pieces; ask what their move attacks",
     "Most games under 1200 are decided by a hanging piece or a simple fork, not by strategy.",
     "Blunders a game that let them win a piece, fork you or mate you",
     "low", lambda S: sum(s["allowed_tactic"] for s in S) / len(S), "{:.1f} a game"),
    ("castle", "Castle your king",
     "Opening fundamentals: centre, develop, castle. A king in the centre gets hit.",
     "Games where you castled by move 10",
     "high", lambda S: (lambda v: 100 * sum(v) / len(v) if v else None)([s["castled10"] for s in S if s["castled10"] is not None]), "{:.0f}%"),
    ("develop", "Develop your pieces before anything else",
     "Get knights and bishops out early instead of moving the same piece twice.",
     "Games where 2+ of your knights/bishops were still at home on move 10",
     "low", lambda S: (lambda v: 100 * sum(v) / len(v) if v else None)([s["undeveloped"] for s in S if s["undeveloped"] is not None]), "{:.0f}%"),
    ("endgame", "Know your basic endgames",
     "Winning a won endgame is a skill: trade down, push passed pawns, use the king.",
     "Games won after reaching a winning endgame (+3)",
     "high", lambda S: (lambda v: 100 * sum(s["eg_won"] for s in v) / len(v) if v else None)([s for s in S if s["eg_win"]]), "{:.0f}%"),
]


pct = lambda v: 100 * sum(v) / len(v) if v else None
RULES_NEXT = [
    ("cca", "Checks, captures and attacks, for both sides",
     "Tactics are still where most games turn. Scan forcing moves for you and your opponent every move.",
     "Missed checks or captures that cost ≥10% win chance, a game",
     "low", lambda S: sum(s["missed_cca"] for s in S) / len(S), "{:.1f} a game"),
    ("convert", "Convert winning positions",
     "Once you’re clearly winning, simplify and take away counterplay.",
     "Games won after being +3 for 3 moves in a row",
     "high", lambda S: (lambda v: 100 * sum(s["outcome"] == "W" for s in v) / len(v) if v else None)([s for s in S if s["won3"]]), "{:.0f}%"),
    ("defend", "Defend worse positions",
     "Make it hard for them when you’re worse; plenty of games are saved, not won.",
     "Drew or won after being −2 or worse",
     "high", lambda S: (lambda v: 100 * sum(s["saved"] for s in v) / len(v) if v else None)([s for s in S if s["worse"]]), "{:.0f}%"),
    ("endgame", "Play endgames precisely",
     "Endgames reward calm technique: king active, passed pawns, no loose pieces.",
     "Share of your endgame moves that were blunders",
     "low", lambda S: (lambda m, b: 100 * b / m if m >= 20 else None)(sum(s["eg_moves"] for s in S), sum(s["eg_blunders"] for s in S)), "{:.1f}%"),
    ("time", "Manage the clock",
     "Spend time in the critical middlegame moments, not in a last-seconds scramble.",
     "Blunder rate when under 10% of your starting time",
     "low", lambda S: (lambda m, b: 100 * b / m if m >= 20 else None)(sum(s["low_moves"] for s in S), sum(s["low_blunders"] for s in S)), "{:.1f}%"),
    ("activity", "Keep every piece in the game",
     "Active pieces win games; a knight or bishop still at home on move 15 is a sign of drifting.",
     "Games with a knight or bishop still undeveloped at move 15",
     "low", lambda S: pct([s["passive15"] for s in S if s["passive15"] is not None]), "{:.0f}%"),
]


def rules():
    stats = {}
    for u, r in R.items():
        g = meta[u]
        stats.setdefault(g["tc"], []).append((g, game_rule_stats(g, r)))
    items, hidden = [], 0
    advanced = USER != OWNER
    for rid, rule, why, check, good, fn, fmt in (RULES_NEXT if advanced else RULES):
        item = {"id": rid, "rule": rule, "why": why, "check": check}
        for tc in TCS:
            xs = sorted(stats.get(tc, []), key=lambda x: x[0]["end"])
            if not xs: continue
            recent = [s for g, s in xs if g["end"] >= d["generated"] - 60 * 86400] or [s for _, s in xs[-30:]]
            need = 20 if "%" in fmt else 10  # too few games: no number at all
            val = fn(recent) if len(recent) >= need else None
            by = C.OrderedDict()
            for g, s in xs: by.setdefault(ts(g["end"]).strftime("%Y-%m"), []).append(s)
            trend = [[m, round(fn(v), 1)] for m, v in by.items() if len(v) >= need and fn(v) is not None]
            if val is None and len(trend) < 2:  # nothing to show for this format: leave the cell out
                hidden += 1 if eng.get(tc) else 0; continue  # count only formats the app shows
            item[tc] = {"value": None if val is None else round(val, 1), "label": "too few games" if val is None else fmt.format(val),
                        "trend": trend, "good": good, "n": len(recent)}
        if any(tc in item for tc in TCS): items.append(item)  # a rule with no data in any format is left out
    return {"too_few": hidden, "too_few_note": (f"{hidden} more check{' shows' if hidden == 1 else 's show'} up once you have more analysed games." if hidden else None),
            "source": ("How to Win at Chess: Next Level (Ten Speed Press, 2026). The numbers are ours."
                       if advanced else "How to Win at Chess (Ten Speed Press, 2023)"),
            "window": "last 60 days", "items": items}

# ---- learning: puzzles from the player's own mistakes ----
# Two kinds: "Find the shot" (the solution is forcing: a check, a capture or a named tactic) and
# "Spot the threat" (your move allowed something; the solution is the quiet move that stops it).
SHOT, THREAT = "Find the shot", "Spot the threat"
BETTER = "Play the better move"  # no threat to stop and no shot to find: endgame technique, finishing won games, positional slips
THEMES = {  # id: (name, about, group); one name per id, shared with FOCI below
    "punish": (CAT["punish"], "They made a mistake and you missed the punishment.", SHOT),
    "fork_shot": (CAT["fork_shot"], "You had a fork: one piece hitting two of theirs.", SHOT),
    "mate_shot": (CAT["mate_shot"], "You had a mating attack against their king.", SHOT),
    "cca": (CAT["cca"], "The best move was a check or a capture you didn’t look at.", SHOT),
    "quiet": (CAT["quiet"], "The best move was a quiet one with a point: a pin, a skewer, a discovered attack or a pawn on its way to promote.", SHOT),
    "hang": (CAT["hang"], "You left a piece where it could be taken.", THREAT),
    "fork": (CAT["fork"], "One enemy piece attacked two of yours.", THREAT),
    "mate": (CAT["mate"], "Your move let them mate you or start a winning attack on your king.", THREAT),
    "checks": (CAT["checks"], "Your move let them give a strong check.", THREAT),
    "pawns": (CAT["pawns"], "A pawn was left hanging or traded away for nothing.", THREAT),
    "endgame": (CAT["endgame"], "A slip in the endgame.", BETTER),
    "convert": (CAT["convert"], "You were winning and let it slip.", BETTER),
    "other": (CAT["other"], "A calm move that quietly hands them a better position.", BETTER),
}
PROMPT = {SHOT: "Find the shot.", THREAT: "What is their threat? Stop it.", BETTER: "Find the better move."}
PROMPT_SAFE = "Find the safe move."  # a "threat" puzzle where nothing is threatened yet: only the move you played allowed it
WP_EQ, WP_PLUS = A.win_pct(-100), A.win_pct(150)


def theme(p, motif, forcing, loud=True):
    """Name the puzzle after what its solution does. loud: the solution is a check or a capture."""
    if forcing:
        if p["tag"] == "miss": return "punish"
        if motif == "fork": return "fork_shot"
        if motif in ("mate", "backrank"): return "mate_shot"
        return "cca" if loud else "quiet"  # "Checks and captures" only holds checks and captures
    w = p.get("why")
    if w == "hung piece": return "hang"
    if w == "fork": return "fork"
    if w in ("allowed mate", "let them attack"): return "mate"
    if w == "allowed a check": return "checks"
    if w == "dropped a pawn": return "pawns"
    if w in ("endgame technique", "stalemate") or p.get("phase") == "endgame": return "endgame"
    if p.get("while_winning"): return "convert"
    return "other"


def threat_exists(b, after, reply):
    """Is the punishing reply already on the board before the player's move? It is when they could play the same
    move (taking the same kind of piece, if it takes) if the player passed. Never when the player is in check
    (no pass possible)."""
    if reply is None or b.is_check():
        return False
    nb = b.copy(stack=False); nb.push(chess.Move.null())
    if reply not in nb.legal_moves or nb.piece_at(reply.from_square) != after.piece_at(reply.from_square):
        return False
    if after.is_capture(reply):
        if not nb.is_capture(reply): return False
        x, y = after.piece_at(reply.to_square), nb.piece_at(reply.to_square)
        return (x.piece_type if x else chess.PAWN) == (y.piece_type if y else chess.PAWN)
    return True


import themes as TH
puzzles = []
for u, r in R.items():
    g = meta[u]
    gid = u.rsplit("/", 1)[-1]
    prev_fen = chess.STARTING_FEN
    for i, p in enumerate(r["plies"]):
        if p["mine"] and p["tag"] in ("blunder", "mistake", "miss") and p["best"] and p["drop"] >= 15:
            # a fair puzzle: one clearly best move (only move, or a 20% gap to the second), and it doesn't leave you worse
            gap = p["wp_before"] - p["wp_second"] if p.get("wp_second") is not None else None
            if not (p.get("only_move") or (gap is not None and gap >= 20)) or p["wp_before"] < WP_EQ:
                prev_fen = p["fen"]; continue
            try:
                b = chess.Board(prev_fen); mv = b.parse_san(p["best"])
            except ValueError:
                prev_fen = p["fen"]; continue
            if b.legal_moves.count() <= 2:  # nothing to find with one or two legal moves
                prev_fen = p["fen"]; continue
            try:
                motif = TH.classify_tactic(b, mv)
            except Exception:
                motif = None
            b2 = b.copy(stack=False); b2.push(mv)
            loud = b.is_capture(mv) or b2.is_check()
            forcing = bool(motif) or loud
            if forcing and p["wp_before"] < WP_PLUS:  # an attacking solution must leave you clearly better (+1.5)
                prev_fen = p["fen"]; continue
            th = theme(p, motif, forcing, loud)
            grp = THEMES[th][2]
            prompt = PROMPT[grp]
            if not forcing and grp == THREAT:  # "What is their threat?" only when the threat is on the board before your move
                nx = r["plies"][i + 1] if i + 1 < len(r["plies"]) else None
                try:
                    after = chess.Board(p["fen"]); reply = after.parse_san(nx["best"] or nx["san"]) if nx else None
                except ValueError:
                    reply = None
                if not threat_exists(b, after, reply):
                    prompt = PROMPT_SAFE
            puzzles.append({"motif": motif, "motif_name": TH.TACTICS[motif][0] if motif in TH.TACTICS else None,
                            "id": f"{gid}-{i}", "gid": gid, "ply": i, "end": g["end"], "tc": g["tc"], "fen": prev_fen,
                            "played": p["san"], "best": p["best"], "best_uci": mv.uci(), "theme": th,
                            "kind": "shot" if forcing else "threat", "group": grp, "prompt": prompt,
                            "drop": p["drop"], "phase": p.get("phase"), "opp": g["opp"], "color": g["color"]})
        prev_fen = p["fen"]
puzzles.sort(key=lambda x: -x["end"])
_seen_pz, _uniq = set(), []
for _x in puzzles:  # the same position with the same answer only once (the most recent game keeps it)
    _k = (" ".join(_x["fen"].split()[:4]), _x["best_uci"])
    if _k not in _seen_pz:
        _seen_pz.add(_k); _uniq.append(_x)
puzzles = _uniq
by_theme = C.Counter(x["theme"] for x in puzzles)
recent_cut = d["generated"] - 60 * 86400
learn_summary = {"themes": [{"id": k, "name": THEMES[k][0], "about": THEMES[k][1], "group": THEMES[k][2], "prompt": PROMPT[THEMES[k][2]],
                             "count": n, "recent": sum(1 for x in puzzles if x["theme"] == k and x["end"] >= recent_cut)}
                            for k, n in by_theme.most_common()],
                 "groups": [{"name": gname, "prompt": PROMPT[gname], "count": sum(1 for x in puzzles if x["group"] == gname)} for gname in (SHOT, THREAT, BETTER)],
                 "total": len(puzzles)}

# ---- brilliant / great moves in one place ----
def highlights():
    out = []
    for u, r in R.items():
        g = meta[u]
        P = r["plies"]
        for i, p in enumerate(P):
            if p["mine"] and (p.get("tag") == "brilliant" or (p.get("tag") == "great" and p.get("wp_after", 0) >= 55 and i >= 16)):
                out.append({"gid": u.rsplit("/", 1)[-1], "ply": i, "tag": p["tag"], "san": p["san"], "uci": p["uci"],
                            "fen": P[i - 1]["fen"] if i else chess.STARTING_FEN, "end": g["end"], "tc": g["tc"],
                            "opp": g["opp"], "color": g["color"], "outcome": g["outcome"], "move": i // 2 + 1})
    out.sort(key=lambda x: (x["tag"] != "brilliant", -x["end"]))
    # every brilliant move, plus the 60 most recent great ones
    return [x for x in out if x["tag"] == "brilliant"] + [x for x in out if x["tag"] == "great"][:60]


# ---- openings: what works and where it goes wrong ----
import re as _re
_SANW = _re.compile(r"^(\d.*|\.\.\..*|[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8].*|O-O.*|O)$")
_PAIRS = {("Caro", "Kann"): "Caro-Kann", ("Nimzo", "Indian"): "Nimzo-Indian", ("Bogo", "Indian"): "Bogo-Indian",
          ("Nimzo", "Larsen"): "Nimzo-Larsen", ("Botvinnik", "Carls"): "Botvinnik-Carls", ("Smith", "Morra"): "Smith-Morra",
          ("Max", "Lange"): "Max-Lange", ("Von", "Hennig"): "von Hennig", ("Schara", "Hennig"): "Schara-Hennig"}
_POSS = {"Queens": "Queen’s", "Kings": "King’s", "Bishops": "Bishop’s", "Alekhines": "Alekhine’s", "Petrovs": "Petrov’s",
         "Owens": "Owen’s", "Birds": "Bird’s", "Larsens": "Larsen’s", "Philidors": "Philidor’s", "Ponzianis": "Ponziani’s"}
_FAMILY_END = {"Opening", "Defense", "Defence", "Game", "System", "Attack", "Gambit"}
_CONNECT = {"with", "of", "and", "the", "for", "in", "on"}


def first_moves(plies, n=3):
    """'1.d4 d5 2.c4' from the first n plies of a reviewed game."""
    return " ".join((f"{i // 2 + 1}." if i % 2 == 0 else "") + p["san"] for i, p in enumerate(plies[:n]))


def opening_group(name, plies=None):
    """Chess.com's opening name, cut to family + main variation and written with punctuation:
    "Queens Pawn Opening Zukertort Chigorin Variation 3.Bf4" -> "Queen’s Pawn Opening: Zukertort, Chigorin"."""
    if not name or name in ("Undefined", "Unknown"):
        return first_moves(plies) if plies else "Other openings"
    raw = [w for w in name.replace("...", " ...").split() if not _SANW.match(w)]  # drop move tokens ("2.Nf3", "d5", "O O")
    words = []
    for w in raw:  # keep hyphenated pairs as one word
        if words and (words[-1], w) in _PAIRS:
            words[-1] = _PAIRS[(words[-1], w)]
        else:
            words.append(w)
    cut, ended = [], False
    for w in words:
        if w.lower() in ("variation", "line") and len(cut) >= 3:
            ended = True; break
        cut.append(w)
        if w.lower() in ("attack", "gambit") and len(cut) >= 3: break
        if len(cut) >= 5: break
    while cut and cut[-1].lower() in _CONNECT:  # no trailing "with", "of", "and"
        cut.pop()
    cut = [_POSS.get(w, w).replace("Defense", "Defence") for w in cut]
    k = next((i for i, w in enumerate(cut) if i >= 1 and w in _FAMILY_END), None)
    if k is None or k == len(cut) - 1:
        return " ".join(cut) or "Other openings"
    fam, rest = cut[:k + 1], [w for w in cut[k + 1:] if w.lower() not in ("variation", "line")]
    if not rest:
        return " ".join(fam)
    sep = ", " if ended and len(rest) <= 3 and not any(w in _FAMILY_END for w in rest) else " "  # "Zukertort, Chigorin Variation"
    return " ".join(fam) + ": " + sep.join(rest)

_FAMILY_ALIAS = {"Giuoco Piano Game": "Italian Game", "Giuoco Piano": "Italian Game"}


def opening_family(group):
    """The family part of an opening_group name: "Italian Game: Two Knights" -> "Italian Game"; Giuoco Piano counts as Italian."""
    fam = group.split(": ")[0]
    return _FAMILY_ALIAS.get(fam, fam)


OPEN_REASON = {}  # format -> why its opening list is empty or only holds rows with few games (payload.openings_reason)
OPEN_OCC = {}  # position (pieces + side to move) -> {(game url, ply)}: the player's opening mistakes there, all formats


def openings():
    res = {}
    for tc in KEYS:
        lines = {}
        for u, r in R.items():
            g = meta[u]
            if not in_fmt(g, tc): continue
            lines.setdefault((g["color"], opening_group(g["opening"], r["plies"])), []).append((g, r))
        small = sum(len(xs) for xs in lines.values()) < 60  # a small profile: families from 5 games (marked few)
        def pool():  # a line with under 10 games is pooled into its family ("Italian Game"), so spread-out repertoires still show up
            shown = {(c, opening_family(n)) for (c, n), xs in lines.items() if len(xs) >= 10}
            out = {}
            for (c, n), xs in lines.items():
                fam = opening_family(n)
                key = (c, n) if len(xs) >= 10 else (c, fam + " (other lines)" if (c, fam) in shown else fam)
                out.setdefault(key, []).extend(xs)
            return out
        groups = pool() if small else lines
        def make_row(color, name, xs):
            def ev_at(r, move):  # evaluation right after the player's own move number `move`
                k = 2 * move - (2 if color == "white" else 1)
                return r["plies"][k]["eval"] if len(r["plies"]) > k else None
            e10 = [v for v in (ev_at(r, 10) for _, r in xs) if v is not None]
            errs = C.Counter(); best_alt = {}; examples = {}
            ob = 0
            for g, r in xs:
                P = r["plies"]
                for i, p in enumerate(P[:24]):
                    if p["mine"] and (p.get("tag") in ("mistake", "blunder", "miss") or (p.get("tag") == "inaccuracy" and p["drop"] >= 8)):
                        # the same mistake = the same move in the same position (pieces + side to move), whatever the move order
                        pos = " ".join((P[i - 1]["fen"] if i else chess.STARTING_FEN).split()[:2])
                        key = (pos, p["san"])
                        errs[key] += 1; best_alt.setdefault(key, C.Counter())[p.get("best") or "?"] += 1
                        OPEN_OCC.setdefault(pos, set()).add((g["url"], i))  # every format: for the opening drill
                        examples.setdefault(key, (g["url"].rsplit("/", 1)[-1], i, f"{i // 2 + 1}{'.' if i % 2 == 0 else '...'} {p['san']}"))
                        if p["tag"] == "blunder": ob += 1
            recurring = [{"move": examples[k][2], "times": n, "better": best_alt[k].most_common(1)[0][0], "gid": examples[k][0], "ply": examples[k][1],
                          "pos": k[0]}
                         for k, n in errs.most_common(4) if n >= 2]
            n = len(xs)
            ev10 = round(sum(e10) / len(e10)) if e10 else None
            return {"name": name, "color": color, "games": n,
                         "win": round(100 * sum(g["outcome"] == "W" for g, _ in xs) / n),
                         "draw": round(100 * sum(g["outcome"] == "D" for g, _ in xs) / n),
                         "acc": round(sum(r["accuracy"]["me"] for _, r in xs) / n, 1),
                         "eval10": 0 if ev10 is not None and abs(ev10) < 5 else ev10,  # shown to one decimal of a pawn: no "-0.0"
                         "worse10": round(100 * sum(v <= -100 for v in e10) / len(e10)) if e10 else None,
                         "opening_blunders": round(ob / n, 1),
                         "recurring": recurring, "few": n < 20,  # percentages on under 20 games are shaky
                         "last": max(g["end"] for g, _ in xs)}
        # too few games in a line to say anything: under 10 (5 in a small profile)
        rows = [make_row(c, n, xs) for (c, n), xs in groups.items() if len(xs) >= (5 if small else 10)]
        total = sum(len(xs) for xs in lines.values())
        if not rows and not small:
            # plenty of games but no single line with 10 (75 blitz games, the most played line 6): families, as in a small profile
            rows = [{**make_row(c, n, xs), "pooled": True} for (c, n), xs in pool().items() if len(xs) >= 5]
            if rows: OPEN_REASON[tc] = "No single line played 10 times yet, so lines are grouped by opening"
        if not rows and total:
            # nothing played often enough even so: the three most played families, marked few, and the reason
            fams = {}
            for (c, n), xs in lines.items():
                fams.setdefault((c, opening_family(n)), []).extend(xs)
            top = sorted(fams.items(), key=lambda kv: -len(kv[1]))[:3]
            rows = [{**make_row(c, n, xs), "few": True} for (c, n), xs in top if len(xs) >= 2]
            OPEN_REASON[tc] = ("No opening played often enough yet" if total >= 20
                               else f"Not enough analysed {fmt_name(tc)} games yet")
        rows.sort(key=lambda x: -x["games"])
        res[tc] = rows
    return res


def opening_drill(O):
    """Puzzle-like items from the Openings page's recurring mistakes, one per position: play the better move.
    Only when the engine's better move is the same in (at least 3 of 4 of) your mistakes there and it is legal; the
    played move cost at least 8% win chance on average. times counts every game it happened in, all formats."""
    rows = {}  # position -> (times shown on the Openings page, row, recurring entry, format)
    for tc, rs in O.items():
        for row in rs:
            for x in row["recurring"]:
                if x["pos"] not in rows or x["times"] > rows[x["pos"]][0]:
                    rows[x["pos"]] = (x["times"], row, x, cls_of(tc))
    out = []
    for pos, (_, row, x, tc) in rows.items():
        occ = sorted(OPEN_OCC.get(pos, ()), key=lambda o: (-meta[o[0]]["end"], o[1]))  # the latest game is the example
        P_ = [(u, i, R[u]["plies"][i]) for u, i in occ]
        bests = C.Counter(p.get("best") for _, _, p in P_ if p.get("best"))
        if not bests: continue
        best, nb = bests.most_common(1)[0]
        if nb < 2 or nb < 0.75 * len(P_): continue  # the engine isn't sure what's better here
        drops = [p["drop"] for _, _, p in P_]
        if sum(drops) / len(drops) < 8: continue
        u, i, _ = next(o for o in P_ if o[2].get("best") == best)
        fen = R[u]["plies"][i - 1]["fen"] if i else chess.STARTING_FEN
        try:
            b = chess.Board(fen); mv = b.parse_san(best)
        except ValueError:
            continue
        played = C.Counter(p["san"] for _, _, p in P_).most_common(1)[0][0]
        out.append({"id": "op-" + hashlib.sha1(pos.encode()).hexdigest()[:10], "fen": fen, "best_uci": mv.uci(), "best_san": best,
                    "played_san": played, "times": len({o[0] for o in P_}), "opening": row["name"], "color": row["color"], "tc": tc,
                    "gid": u.rsplit("/", 1)[-1], "ply": i, "drop": round(sum(drops) / len(drops), 1),
                    "move_no": f"{i // 2 + 1}{'.' if i % 2 == 0 else '...'}"})
    out.sort(key=lambda z: (-z["times"], -z["drop"]))
    return out


# ---- monthly goals with weekly check-ins (frozen per month in goals<-user>.json) ----
def _spm(g, r):
    base, _, inc = g["time_control"].partition("+")
    cl = [p["clock"] for p in r["plies"] if p["mine"] and p.get("clock") is not None]
    return (int(base) + int(inc or 0) * len(cl) - cl[-1]) / len(cl) if cl and base.isdigit() else None


def _cca(p):
    return bool(p.get("best") and ("x" in p["best"] or "+" in p["best"]) and p["drop"] >= 10)


def _metrics(games_reviewed, games_all, tc, theme=None):
    """Per-game averages (with their standard errors in *_se) for one window."""
    S = [(meta[u], r) for u, r in games_reviewed]
    out = {"n": len(S)}
    if S:
        def put(key, per, nd=1):
            m, se = mean_se(per)
            out[key] = None if m is None else round(m, nd); out[key + "_se"] = se
        put("blunders", [sum(p["tag"] == "blunder" for p in r["plies"] if p["mine"]) for _, r in S])
        put("cca", [sum(_cca(p) for p in r["plies"] if p["mine"]) for _, r in S])
        if theme:  # blunders of the focus type, per game
            put("focus_blunders", [sum(p["tag"] == "blunder" and FOCI.get(p.get("why"), (0, 0, None))[2] == theme
                                       for p in r["plies"] if p["mine"]) for _, r in S], 2)  # small numbers: 2 decimals
        win = [g for g, r in S if won3(r)]
        if len(win) >= 10:
            q = sum(g["outcome"] == "W" for g in win) / len(win)
            out["convert"] = round(100 * q); out["convert_se"] = 100 * math.sqrt(q * (1 - q) / len(win))
        else:
            out["convert"] = None
        spm = [x for x in (_spm(g, r) for g, r in S) if x is not None]
        out["spm"] = round(sum(spm) / len(spm), 1) if spm else None
    out["abandons"] = sum(1 for g in games_all if g["outcome"] == "L" and g["how"] == "abandoned")
    out["played"] = len(games_all)
    return out

GOAL_DEFS = {
    "blunders": (BLUNDERS_PG, "low"),
    "focus_blunders": ("Blunders a game of your focus type", "low"),
    "cca": ("Missed checks and captures a game", "low"),
    "convert": ("Won when clearly winning", "high"),
    "spm": ("Seconds a move", "high"),
    "abandons": ("Abandoned games", "low"),
    "rapid_share": ("Share of games played as rapid", "high"),
}

# blunder type -> (tip, puzzle theme). The focus title is the theme's own name, so it reads the same everywhere.
_FOCUS_TIPS = {
    "hung piece": ("Before every move: what does my move leave undefended, and what did their last move attack?", "hang"),
    "fork": ("Before each move, look at every square their knight and queen can reach next.", "fork"),
    "dropped a pawn": ("Count attackers and defenders on a pawn before you push it or move its defender away.", "pawns"),
    "let them attack": ("Before each move, look at their checks and captures near your king.", "mate"),
    "allowed a check": ("Before each move, look at every check they could give next and where it leads.", "checks"),
    "allowed mate": ("Before each move, check every check they could give next.", "mate"),
    "missed a capture or check": ("Every move, list all checks and captures for both sides before anything else.", "cca"),
    "positional slip": ("When nothing is happening, improve your worst piece instead of pushing a pawn.", "other"),
    "endgame technique": ("Activate your king, push passed pawns and trade pieces when you’re ahead.", "endgame"),
}
FOCI = {k: (THEMES[th][0], tip, th, "focus_blunders") for k, (tip, th) in _FOCUS_TIPS.items()}
assert all(WHY_CAT[k] == th for k, (_, th) in _FOCUS_TIPS.items())  # the focus theme of a cause is its category


def ranked_whys(counter):
    """Blunder types, most common first. 'Positional slip' is the catch-all for blunders with no tactical cause,
    so it only leads when nothing concrete is left; 'other' never does."""
    xs = [w for w, _ in counter.most_common() if w in FOCI]
    return [w for w in xs if w != "positional slip"] + [w for w in xs if w == "positional slip"]
GOALS_VERSION = 3


FOCUS_FAMILY = {"fork": ("fork", "fork_shot"), "mate": ("mate", "mate_shot"), "cca": ("cca", "punish")}  # same idea, both sides


def train_label(n, theme):
    return f"Solve {n} puzzles: {CAT[theme]}"


def canon_item(it, focus_theme):
    """A goal as it is shown, with today's names: plans frozen in earlier months said "Blunders per game",
    "Pieces hung a game" or "Solve 20 hanging pieces puzzles"."""
    if it["id"] == "blunders":
        return {**it, "label": BLUNDERS_PG}
    if it["id"] == "focus_blunders" and focus_theme in CAT:
        return {**it, "label": focus_metric_label(focus_theme)}
    if it["id"] == "train" and it.get("theme") in CAT and it.get("target"):
        return {**it, "label": train_label(it["target"], it["theme"])}
    return it


RECENT_BASE = 40  # games in the "latest games" baseline, used when the usual one (the 3 months before) is missing or stale


def train_item(theme):
    """Training goal sized to the puzzles that exist: up to 20 of the focus type (or its twin, a fork you allowed vs a
    fork you missed, whichever has more); never a different theme, so the goal always trains the focus. None with under
    10 puzzles in all or under 3 of the focus."""
    if len(puzzles) < 10: return None
    theme = max(FOCUS_FAMILY.get(theme, (theme,)), key=lambda t: (by_theme[t], t == theme))
    n = min(20, by_theme[theme])
    if n < 3: return None
    return {"id": "train", "kind": "training", "label": train_label(n, theme), "theme": theme, "target": n}


def daily5_item():
    """Daily 5 on 4 days a week is 20 puzzles a week: only with at least 20 puzzles."""
    return {"id": "daily5", "kind": "habit", "label": "Daily 5 on 4 days a week", "target": 4} if len(puzzles) >= 20 else None


def goals():
    """Coach-style monthly plan: one focus (the most common blunder type of the last 3 months), one habit, one training
    goal and one small result target: blunders of the focus type a game, one standard error below the 3-month baseline.
    Frozen per month in goals<-user>.json; a plan without a result goal is not frozen (it's rebuilt next time).
    A target that is already beaten when the plan is made says the baseline is stale (a new profile whose games are
    nearly all from this month): baseline and target then come from the last 40 analysed games (recent_base), and when
    the focus type is too rare there, from all blunders. A plan the player already had is only re-based once, and only
    when the month's number is under half its target from 20 games or more.
    Each plan records the label rules it was made under ("labels" = analyze.LABEL_VERSION): when the rules have changed
    since, the running month's focus, baseline and target are worked out again once, so a goal is never measured
    against numbers from older labels. Closed months are never touched.
    One plan per format the app shows (rapid, blitz, and exact time controls such as "blitz:180+2"), each made with the
    same rules from that format's own games. In the goals file a month is still one plan (the format it was first made
    for: the player's main format), and the plans of the other formats sit beside it under "by_format". A format with
    too few games for a result goal gets a one-line note instead of a plan; its plan is not stored. "draft" marks a
    month whose main plan has no result goal yet (it is made again on every build, as before) but that holds
    by_format plans."""
    gfile = f"goals{SUFFIX}.json"
    store = json.load(open(gfile)) if os.path.exists(gfile) else {}
    store = {k: v for k, v in store.items() if isinstance(v, dict) and v.get("version") in (2, GOALS_VERSION)}
    main = max(TCS, key=lambda tc: sum(1 for g in G if g["tc"] == tc and g["end"] >= d["generated"] - 60 * 86400))
    def window(t0, t1, tc, theme=None):
        rv = [(u, r) for u, r in R.items() if in_fmt(meta[u], tc) and t0 <= meta[u]["end"] < t1]
        al = [g for g in G if in_fmt(g, tc) and t0 <= g["end"] < t1]
        m = _metrics(rv, al, tc, theme)
        allf = [g for g in G if t0 <= g["end"] < t1 and g["tc"] in TCS]
        m["rapid_share"] = round(100 * sum(g["tc"] == "rapid" for g in allf) / len(allf)) if allf else None
        whys = C.Counter(p.get("why") for _, r in rv for p in r["plies"] if p["mine"] and p.get("tag") == "blunder" and p.get("why"))
        m["whys"] = ranked_whys(whys)
        return m
    def month_bounds(y, mo):
        a = dt.datetime(y, mo, 1); b = dt.datetime(y + (mo == 12), mo % 12 + 1, 1)
        return a.timestamp(), b.timestamp()
    now = ts(d["generated"])
    def baseline(t_start, tc, theme=None):  # last 3 months, or the format's whole history when that's under 15 games
        w = window(t_start - 90 * 86400, t_start, tc, theme)
        return w if w["n"] >= 15 else window(0, t_start, tc, theme)
    def recent_base(tc, theme=None):
        """The same numbers as baseline(), from the last RECENT_BASE analysed games of the format (up to now)."""
        rv = sorted(((u, r) for u, r in R.items() if in_fmt(meta[u], tc)), key=lambda x: meta[x[0]]["end"])[-RECENT_BASE:]
        m = _metrics(rv, [meta[u] for u, _ in rv], tc, theme)
        whys = C.Counter(p.get("why") for _, r in rv for p in r["plies"] if p["mine"] and p.get("tag") == "blunder" and p.get("why"))
        m["whys"] = ranked_whys(whys)
        m["recent"] = True
        return m
    def result_item(t_start, tc, why, base_all=None, base=None, focus_first=True):
        """The focus type first; when it is too rare to measure (under 10 in the baseline), all blunders.
        One standard error below the baseline, and at least 10% below it so the target means something."""
        title, _, theme, metric = FOCI[why]
        base_all = base_all or baseline(t_start, tc)
        base = base or baseline(t_start, tc, theme)
        for mid, B, lab in ((metric, base, focus_metric_label(theme)), ("blunders", base_all, BLUNDERS_PG)):
            if mid == metric and not focus_first: continue
            b, se = B.get(mid), B.get(mid + "_se")
            if b is None or B["n"] < 10 or b * B["n"] < 10: continue
            t = round(max(0.0, min(b - (se or 0.05 * b), 0.9 * b)), 2)
            it = {"id": mid, "kind": "result", "label": lab, "better": "low", "baseline": b, "target": t,
                  "note": "a small step down from your last 3 months"}
            if B.get("recent"):  # measured on the latest games, not on the months before this one
                it.update(note=f"a small step down from your last {B['n']} games", baseline_scope="last_games", baseline_games=B["n"])
            return it
        return None
    def make_plan(t_start, tc, running=False, strict=False):
        """strict: the plan is for exactly this format (the per-format plans); otherwise a main format with nothing
        analysed falls back to the format with the most analysed games."""
        base = baseline(t_start, tc)
        # hardly any analysed games before this month (a new profile): the running month is planned on the latest games
        late = lambda t, b: recent_base(t) if running and b["n"] < 10 else None
        rb = late(tc, base)
        if base["n"] == 0 and not (rb and rb["n"] >= 10) and not strict:
            # nothing analysed in the most-played format: plan on the format with the most analysed games
            tc = max(TCS, key=lambda t: sum(1 for u in R if meta[u]["tc"] == t and meta[u]["end"] < t_start))
            base = baseline(t_start, tc)
            rb = late(tc, base)
        recent = bool(rb and rb["n"] >= 10)
        if recent: base = rb
        base_all = base
        why = (base["whys"] or ["hung piece"])[0]
        title, tip, theme, metric = FOCI[why]
        base = recent_base(tc, theme) if recent else baseline(t_start, tc, theme)
        items = [x for x in (result_item(t_start, tc, why, base_all, base), train_item(theme), daily5_item()) if x]
        if USER == OWNER and LOCAL.get("goal_rapid_share") and cls_of(tc) != "rapid":
            items.append({"id": "rapid_share", "kind": "habit", "label": "Play at least half your games as rapid", "better": "high",
                          "baseline": base.get("rapid_share"), "target": 50})
        return {"version": GOALS_VERSION, "labels": A.LABEL_VERSION, "set": d["generated"], "format": tc,
                **({"rebased": d["generated"]} if recent else {}),
                "focus": {"id": why, "title": title, "tip": tip, "theme": theme},
                "rotation": [w for w in base["whys"] if FOCI[w][2] != theme][:3], "items": items}
    has_result = lambda e: any(it["kind"] == "result" for it in e["items"])
    def repair(e, t0):
        """A frozen plan keeps its focus and baseline, but its result goal must be at least 10% below the baseline, and
        a focus type too rare to measure switches to the metric result_item picks now (all blunders)."""
        it = next((x for x in e["items"] if x["kind"] == "result"), None)
        why = e["focus"].get("id")
        if it is None or why not in FOCI or e.get("rebased"): return e  # a re-based plan keeps the goal it was given
        fresh = result_item(t0, e["format"], why)
        if fresh and fresh["id"] != it["id"]:
            it = fresh
        elif round(it["baseline"] - it["target"], 3) < round(0.1 * it["baseline"], 3) - 0.005:  # 0.005: the 2-decimal rounding
            it = {**it, "target": round(0.9 * it["baseline"], 2)}
        else:
            return e
        return {**e, "items": [it] + [x for x in e["items"] if x["kind"] != "result"]}
    def beaten(e, t0, margin, need):
        """Is the result target already beaten: this month's number at or under margin x target, from `need` games?"""
        it = next((x for x in e["items"] if x["kind"] == "result"), None)
        if it is None or it.get("better") != "low": return False
        cur = window(t0, d["generated"] + 1, e["format"], e["focus"].get("theme"))
        v = cur.get(it["id"])
        return v is not None and cur["n"] >= need and v <= margin * it["target"]
    def rebase(e, t0):
        """Baseline and target again from the latest games (the focus stays). Still far under the target (under three
        quarters of it): the focus type is measured on too few games, so the goal becomes all blunders. Done once a plan."""
        why, tc, theme = e["focus"].get("id"), e["format"], e["focus"].get("theme")
        if why not in FOCI: return e
        ba, bf = recent_base(tc), recent_base(tc, theme)
        fresh = result_item(t0, tc, why, ba, bf)
        if fresh is None: return e
        out = {**e, "rebased": d["generated"], "items": [fresh] + [x for x in e["items"] if x["kind"] != "result"]}
        if fresh["id"] != "blunders" and beaten(out, t0, 0.75, 10):
            alt = result_item(t0, tc, why, ba, bf, focus_first=False)
            if alt: out["items"][0] = alt
        return out
    # the first month this profile had a plan: no "last month" goals from before it (back-filled, never seen)
    first = min((ts(v["set"]).strftime("%Y-%m") for v in store.values() if v.get("set")), default=now.strftime("%Y-%m"))
    def resolve(e, back, t0, fmt, primary):
        """The plan of one format for one month, and whether it is frozen (kept in the goals file). e: what the file has.
        A format other than the month's own never gets a plan for a month that is over (it was never shown), and only
        gets a new one from EXTRA_MIN analysed games: under that, a target would be a guess."""
        if e is None or (back == 0 and (e.get("version") != GOALS_VERSION or not has_result(e))):
            if not primary and (back == 1 or analysed[fmt] < EXTRA_MIN): return None, False
            e = make_plan(t0, fmt, running=back == 0, strict=not primary)
            if back == 0 and not e.get("rebased") and beaten(e, t0, 1.0, 10):  # a new plan must not start out already reached
                e = rebase(e, t0)
            return e, has_result(e)
        if back == 0 and e.get("labels") != A.LABEL_VERSION:
            # planned under older label rules: focus, baseline and target are worked out again (same format, same start date)
            e = {**make_plan(t0, e["format"], running=True, strict=not primary), "set": e.get("set", d["generated"])}
            if not e.get("rebased") and beaten(e, t0, 0.5, 20):  # the player has had this plan: only when it is far off
                e = rebase(e, t0)
            return e, has_result(e)
        if back == 0:
            e = repair(e, t0)
            if not e.get("rebased") and beaten(e, t0, 0.5, 20):
                e = rebase(e, t0)
        return e, True
    def shown(e, key, back, t0, t1):
        """A stored plan as the app shows it: today's names, and each goal's number for the month so far."""
        cur = window(t0, min(t1, d["generated"] + 1), e["format"], e["focus"].get("theme"))
        items = []
        e_theme = e["focus"].get("theme")
        for it in e["items"]:
            it = canon_item(dict(it), e_theme)
            if it["kind"] == "result" or it["id"] == "rapid_share":
                v = cur.get(it["id"])
                enough = cur["n"] >= 10 or it["id"] == "rapid_share"
                ok = None if v is None else (v <= it["target"] if it["better"] == "low" else v >= it["target"])
                closed = back == 1
                it["value"] = v
                it["status"] = "too early" if v is None or not enough else ("achieved" if ok and closed else "missed" if closed else "on track" if ok else "off track")
            else:
                it["status"] = "client"  # training/habit progress is tracked on the player's device
                if it["id"] == "train" and by_theme[it.get("theme")] < it["target"]:  # frozen before the pool was checked
                    it = train_item(it.get("theme"))
                    if it: it["status"] = "client"
                elif it["id"] == "daily5" and not daily5_item():
                    it = None
            if it: items.append(it)
        focus = {**e["focus"], "title": CAT.get(e_theme, e["focus"].get("title"))}  # today's name, also for older months
        return {"month": key, "closed": back == 1, "format": e["format"], "games": cur["n"], "focus": focus, "items": items,
                **({"rebased": True} if e.get("rebased") else {})}
    EXTRA_MIN = 20
    analysed = {f: sum(1 for u in R if in_fmt(meta[u], f)) for f in FORMATS}
    PLAN_KEYS = ("by_format", "draft")  # what a month entry holds besides its own plan
    months, per, cur_plan = [], {f: {"months": []} for f in FORMATS}, None
    for back in (1, 0):
        y, mo = now.year, now.month - back
        if mo == 0: y, mo = y - 1, 12
        key = f"{y}-{mo:02d}"
        t0, t1 = month_bounds(y, mo)
        if back == 1 and key < first and USER not in (OWNER, PARTNER): continue  # the always-on profiles already saw that month
        top = store.get(key)
        others = dict((top or {}).get("by_format") or {})
        if top is not None:
            top = None if top.get("draft") else {k: v for k, v in top.items() if k not in PLAN_KEYS}
        # the month's own format: the one its plan was made for; a running month without a usable plan follows the main format
        own = top["format"] if top and (back == 1 or (top.get("version") == GOALS_VERSION and has_result(top))) else main
        e, keep = resolve(top, back, t0, own, True)
        own = e["format"]  # make_plan may have moved to the format with analysed games
        others.pop(own, None)
        months.append(shown(e, key, back, t0, t1))
        if own in per: per[own]["months"].append(months[-1])
        if back == 0:
            cur_plan = e
        for f in FORMATS:
            if f == own: continue
            fe, fkeep = resolve(others.get(f), back, t0, f, False)
            if fe is not None and fkeep:
                others[f] = fe
                per[f]["months"].append(shown(fe, key, back, t0, t1))
                if back == 0: per[f]["plan"] = fe
            else:
                others.pop(f, None)
                if back == 0:  # too few games for a result goal: say so, no invented target
                    per[f]["note"] = f"Not enough {fmt_name(f)} games yet for goals."
        others = {f: others[f] for f in FORMATS if f in others}  # a format the app no longer shows is dropped
        if keep or others:
            store[key] = {**e, **({} if keep else {"draft": True}), **({"by_format": others} if others else {})}
        else:
            store.pop(key, None)
    dump_if_changed(gfile, store, indent=1)
    # this week: a concrete step of the same focus (drill, habit, review, slow down), never a different theme
    named = lambda e: {**e["focus"], "title": CAT.get(e["focus"].get("theme"), e["focus"].get("title"))}
    main = cur_plan["format"]
    out = {"main": main, "focus": named(cur_plan), "week": week_item(named(cur_plan), main, now), "months": months, "formats": {}}
    for f in FORMATS:
        p = per[f]
        if f == main:
            p = {"focus": out["focus"], "week": out["week"], "months": p["months"]}
        elif p.get("plan"):
            fo = named(p.pop("plan"))
            p = {"focus": fo, "week": week_item(fo, f, now), "months": p["months"]}
        else:
            p = {"note": p.get("note"), "months": []}
        if p.get("focus"):
            th = p["focus"].get("theme")
            p["train"] = {"themes": [t for t in FOCUS_FAMILY.get(th, (th,)) if by_theme[t] >= 5]}  # as train_links.focus
        out["formats"][f] = p
    return out


def last_games(tc):
    """The last analysed games in one format, oldest first: the feedback table's window (the last 40 when there are
    80 or more, else half; all of them when there are under 40)."""
    xs = sorted([(meta[u], r) for u, r in R.items() if in_fmt(meta[u], tc)], key=lambda x: x[0]["end"])
    N = min(40, len(xs) // 2) if len(xs) >= 40 else len(xs)
    return xs[-N:] if N else []


def theme_of(p):
    """The focus theme a blunder belongs to (hang, fork, mate, ...), or None."""
    return FOCI.get(p.get("why"), (0, 0, None))[2]


def week_item(focus, tc, now):
    """This week's step of the month's focus. Steps rotate by week of the month: drill (with 5+ puzzles of the focus),
    habit, review (with recent games that have a blunder of the focus type), slow down."""
    th, T = focus.get("theme"), focus["title"].lower()
    W = last_games(tc)
    ex = [g["url"].rsplit("/", 1)[-1] for g, r in reversed(W)
          if any(p["mine"] and p.get("tag") == "blunder" and theme_of(p) == th for p in r["plies"])][:3]
    pz = max([by_theme[t] for t in FOCUS_FAMILY.get(th, (th,))] or [0])
    steps = []
    if pz >= 5:
        steps.append(("drill", f"Drill: {T}", f"Solve 5 {T} puzzles from your own games, slowly: name the idea before you touch a piece."))
    steps.append(("habit", f"Habit: {T}", "Run your focus check before every move of every game this week, even when the position looks quiet."))
    if ex:
        steps.append(("review", f"Review: {T}", f"Replay {len(ex)} of your recent {fmt_name(tc)} games with a blunder of this type ({T}) and find the move where it started."))
    steps.append(("slow", f"Slow down: {T}", "Take five extra seconds on every move this week for this check, even when the move looks obvious."))
    k, title, tip = steps[((now.day - 1) // 7) % len(steps)]
    return {"title": title, "tip": tip, "theme": th, "step": k, "focus": focus.get("id"), **({"games": ex} if k == "review" else {})}


# ---- coach feedback: the last 40 analysed games against the 40 before, per format ----
lower1 = lambda t: t[:1].lower() + t[1:]


def feedback(focus=None):
    """A change is only reported when it's bigger than twice its standard error; otherwise "No clear change yet".
    focus: format -> the focus title of that format's plan."""
    out = {}
    _ids = {c["id"]: c["name"] for c in (json.load(open("coaches.json")).get("coaches", []) if os.path.exists("coaches.json") else [])}
    coach = _ids.get(notes.get("coach", ""), "Coach")
    for tc in KEYS:
        xs = sorted([(meta[u], r) for u, r in R.items() if in_fmt(meta[u], tc)], key=lambda x: x[0]["end"])
        if len(xs) < 40: continue  # 20 a side at the very least
        N = min(40, len(xs) // 2)
        last, prev = xs[-N:], xs[-2 * N:-N]
        def per(S):
            return {"acc": [r["accuracy"]["me"] for _, r in S],
                    "blunders": [sum(p["tag"] == "blunder" for p in r["plies"] if p["mine"]) for _, r in S],
                    "missed": [sum(p["tag"] == "miss" for p in r["plies"] if p["mine"]) for _, r in S],
                    "spm": [x for x in (_spm(g, r) for g, r in S) if x is not None],
                    "convert": [g["outcome"] == "W" for g, r in S if won3(r)],
                    "win": [g["outcome"] == "W" for g, r in S]}
        pa, pb = per(last), per(prev)
        def summary(S, P_):
            mine = [p for _, r in S for p in r["plies"] if p["mine"]]
            m = {k: r1(mean_se(P_[k])[0]) for k in ("acc", "blunders", "missed", "spm")}
            m["convert"] = round(100 * sum(P_["convert"]) / len(P_["convert"])) if len(P_["convert"]) >= 10 else None
            m["win"] = round(100 * sum(g["outcome"] == "W" for g, _ in S) / len(S))
            wc = C.Counter(p.get("why") for p in mine if p["tag"] == "blunder" and p.get("why"))
            rk = ranked_whys(wc)
            m["why"] = [(w, wc[w]) for w in rk][:3]
            m["why_top"] = bool(rk) and wc[rk[0]] >= max(wc[w] for w in rk)  # is the first one really the most common?
            return m
        a, b = summary(last, pa), summary(prev, pb)
        def change(key, label, better, unit=""):
            """One row of the table, now against before: direction, whether it is good, and how sure (sig: beyond two
            standard errors; lean: beyond one). None when either side has too few games or the page shows the same number."""
            xa, xb = pa[key], pb[key]
            if key in ("convert", "win"):
                if len(xa) < 10 or len(xb) < 10: return None
                qa, qb = sum(xa) / len(xa), sum(xb) / len(xb)
                dlt, se = 100 * (qa - qb), 100 * math.sqrt(qa * (1 - qa) / len(xa) + qb * (1 - qb) / len(xb))
                va, vb = f"{100 * qa:.0f}", f"{100 * qb:.0f}"
            else:
                (ma, sa), (mb, sb) = mean_se(xa), mean_se(xb)
                if ma is None or mb is None or sa is None or sb is None: return None
                dlt, se = ma - mb, math.sqrt(sa ** 2 + sb ** 2)
                va, vb = f"{ma:.1f}", f"{mb:.1f}"
            if va == vb: return None
            return {"key": key, "good": (dlt < 0) if better == "low" else (dlt > 0), "sig": abs(dlt) > 2 * se, "lean": abs(dlt) > se,
                    "long": f"{label} {'down' if dlt < 0 else 'up'} from {vb}{unit} to {va}{unit}",
                    "short": f"{lower1(label)} ({vb}{unit} to {va}{unit})"}
        # seconds a move stays in the table but is not judged: playing faster or slower is neither better nor worse
        ch = [c for c in (change("blunders", BLUNDERS_PG, "low"), change("acc", "Accuracy", "high", "%"),
                          change("missed", "Missed chances a game", "low"), change("convert", "Won when clearly winning", "high", "%"),
                          change("win", "Win rate", "high", "%")) if c]
        join = lambda xs_: "; ".join([xs_[0]] + [lower1(x) for x in xs_[1:]])
        listed = lambda xs_: xs_[0] if len(xs_) == 1 else ", ".join(xs_[:-1]) + " and " + xs_[-1]
        ups = [c for c in ch if c["sig"] and c["good"]]; downs = [c for c in ch if c["sig"] and not c["good"]]
        lines, verdict = [], "none"
        if ups and downs:  # clear changes in both directions
            verdict = "mixed"
            lines.append("Mixed: " + join([c["long"] for c in ups]) + "; but " + lower1(join([c["long"] for c in downs])) + ".")
        elif ups or downs:
            lead, good = (ups or downs), bool(ups)
            other = [c for c in ch if c["good"] != good]  # rows that moved the other way, none of them a clear change
            same = [c for c in ch if c["good"] == good]
            against = other if len(other) >= len(same) else [c for c in other if c["lean"]]
            if against:  # one clear change is not the headline when as many rows (or a row by a full standard error) say the opposite
                verdict = "mixed"
                lines.append("Mixed: " + join([c["long"] for c in lead]) + ", but " + listed([c["short"] for c in against])
                             + " went the other way.")
            else:
                verdict = "better" if good else "worse"
                lines.append(("Getting better: " if good else "Slipping: ") + join([c["long"] for c in lead]) + ".")
        else:
            lines.append("No clear change yet.")
        if a["why"]:
            top = why_name(a["why"][0][0]).lower()
            # ranked_whys puts positional slips last whatever their number: say so when they are in fact the most
            lines.append(f"Your most common recent blunder type{'' if a['why_top'] else ', apart from positional slips'}: {top} ({a['why'][0][1]} in the last {N} games).")
        def sure(key):
            """How sure the now/before difference is: real (holds at 99%), probably (95%) or close (too close to call)."""
            xa, xb = [1.0 * x for x in pa[key]], [1.0 * x for x in pb[key]]
            if min(len(xa), len(xb)) < 10: return None
            return dd_conf(dd_z2(xa, xb)[1])
        out[tc] = {"coach": coach, "games": N, "sure": {k: sure(k) for k in ("acc", "blunders", "missed", "convert", "spm", "win")}, "from": last[0][0]["end"], "to": last[-1][0]["end"], "now": {k: v for k, v in a.items() if k not in ("why", "why_top")},
                   "before": {k: v for k, v in b.items() if k not in ("why", "why_top")}, "lines": lines,
                   "verdict": verdict,  # better / worse / mixed / none: what lines[0] says
                   "focus": (focus or {}).get(tc, "")}  # the same focus as this format's monthly goals
    return out


# ---- automatic coach report (one focus -> recent evidence -> drill), used when there is no hand-written one ----
TAC_THEMES = {"fork": ("fork", "fork_shot"), "mate": ("mate", "mate_shot"), "backrank": ("mate", "mate_shot"), "free": ("hang",)}  # puzzle themes per tactic


def auto_report(tc, fplan):
    """What I see / what to do for one format, all from one focus (that format's plan: focus, week, months). 'What I see'
    uses the feedback table's window (the last 40 analysed games of the format), so it can't contradict the recent
    numbers; 'What to do' is the focus tip, the month's training goal and this week's step, nothing from another theme."""
    focus = fplan.get("focus")
    W = last_games(tc)
    if not W or not focus:
        return {"headline": "Play a few more games and your coach report will appear here.", "read": [], "plan": [], "plan_ids": []}
    N = len(W)
    scope = f"your last {N} analysed {fmt_name(tc)} games"
    th, T = focus.get("theme"), focus["title"].lower()
    mine = [p for _, r in W for p in r["plies"] if p["mine"]]
    bl = [p for p in mine if p["tag"] == "blunder"]
    by = C.Counter(theme_of(p) for p in bl if theme_of(p))
    ranked = [t for t, _ in by.most_common() if t != "other"] + (["other"] if "other" in by else [])
    top = ranked[0] if ranked else None
    read = []
    k = by.get(th, 0)
    if bl:
        line = f"In {scope}, {T} caused {k} of your {len(bl)} blunders ({k / N:.2f} a game)"
        if top == th:
            line += (", more than any other type." if by.get("other", 0) <= k else
                     f", the most common type apart from positional slips ({by['other']}).")
        elif top:
            line += (f". {THEMES[top][0]} came up more often ({by[top]}); this month’s focus stays until the month ends.")
        else:
            line += "."
        read.append(line)
    won = [(g, r) for g, r in W if won3(r)]
    if len(won) >= 10:
        w = sum(g["outcome"] == "W" for g, _ in won); rate = round(100 * w / len(won))
        if rate < 80:
            read.append(f"You were clearly winning in {len(won)} of them and won {w} ({rate}%).")
    level = [p for _, r in W for p in level_moves(r)]
    ph = {}
    for name in ("opening", "middlegame", "endgame"):  # roughly level positions only, 30 moves at least (as on Patterns)
        ms = [p for p in level if p["phase"] == name]
        if len(ms) >= 30:
            ph[name] = round(100 * sum(p["tag"] == "blunder" for p in ms) / len(ms), 1)
    if len(ph) >= 2:
        worst = max(ph, key=ph.get); best = min(ph, key=ph.get)
        if ph[worst] >= 1.5 * max(ph[best], 0.5):
            rest = " and ".join(f"{v:.1f}% in the {n}" for n, v in ph.items() if n != worst)
            read.append(f"Your {worst} is where it goes wrong most: in level positions, {ph[worst]:.1f}% of your moves there were blunders, against {rest}.")
    clock = clock_bins(mine, tc)
    if len(clock) >= 2:
        low, high = clock[0], clock[-1]
        if high[1] and low[1] >= 2 * high[1]:
            read.append(f"With {low[0]} left you blunder {low[1]:.1f}% of your moves; with {high[0]}, {high[1]:.1f}%.")
    plan, ids = [focus["tip"]], ["focus"]
    cur = next((m for m in fplan.get("months", []) if not m["closed"]), None)
    tr = next((it for it in (cur or {}).get("items", []) if it["id"] == "train"), None)
    if tr:
        plan.append(f"Solve {tr['target']} {THEMES[tr['theme']][0].lower()} puzzles from your own games this month (Train → Puzzles)."); ids.append("train")
    wk = fplan.get("week")
    if wk:
        plan.append(wk["tip"]); ids.append("week")
    # "most common lately" only when it is true in the window shown (more than every other type, positional slips included)
    is_top = bool(bl) and top == th and k > 0 and all(k >= n for n in by.values())
    headline = f"This month: {T}. Your most common blunder in your last {N} games." if is_top else f"This month’s focus: {T}."
    return {"headline": headline, "read": read, "read_scope": scope,
            "read_window": {"tc": tc, "games": N, "from": W[0][0]["end"], "to": W[-1][0]["end"]},
            "plan": plan, "plan_ids": ids}


# ---- exact time controls (3+0 vs 3+2 vs 10+0 ...) ----
def modes():
    out = []
    by = {}
    for g in G:
        if g["tc"] in TCS: by.setdefault(g["time_control"], []).append(g)
    for tcs, xs in by.items():
        if len(xs) < 10: continue
        rv = [(meta[g["url"]], R[g["url"]]) for g in xs if g["url"] in R]
        mine = [p for _, r in rv for p in r["plies"] if p["mine"]]
        recent = [g for g in xs if g["end"] >= d["generated"] - 90 * 86400]
        lost = [g for g in xs if g["outcome"] == "L"]
        win = [g for g, r in rv if won3(r)]
        out.append({"tc": tcs, "label": tc_label(tcs), "class": xs[0]["tc"], "games": len(xs), "recent": len(recent),
                    "scope": f"all {len(xs)} {tc_label(tcs)} games ({len(rv)} analysed)",
                    "win": round(100 * sum(g["outcome"] == "W" for g in xs) / len(xs)),
                    "rating": xs[-1]["rating"] if xs else None, "last": max(g["end"] for g in xs),
                    "reviewed": len(rv),
                    "acc": round(sum(r["accuracy"]["me"] for _, r in rv) / len(rv), 1) if rv else None,
                    "blunders": round(sum(p["tag"] == "blunder" for p in mine) / len(rv), 1) if rv else None,
                    "time_losses": round(100 * sum(g["how"] == "timeout" for g in lost) / len(lost)) if lost else 0,
                    "convert": round(100 * sum(g["outcome"] == "W" for g in win) / len(win)) if len(win) >= 10 else None})
    out.sort(key=lambda m: -m["games"])
    return out


# ---- tactics (motifs missed / allowed / found) and strategy (structures you create and how they go) ----
STRAT_WHY = {
    "isolated": "You played {san}, which left you with an isolated pawn they can target.",
    "doubled": "You played {san}, which doubled your pawns.",
    "bishops": "You played {san}, giving up your bishop pair.",
    "kingshield": "You played {san}, a pawn move that loosened the cover in front of your king.",
    "passed": "You played {san}, which let them get a passed pawn.",
    "openfile": "You played {san}, which opened a file for their rook.",
    "activity": "You played {san}, a passive move.",
}
TAC_GAVE = {"free": CAT["hang"].lower(), "defender": "a defender to remove", "check": "forcing checks"}


def tactics_strategy():
    tac = {k: {"missed": 0, "allowed": 0, "found": 0, "ex": {"missed": [], "allowed": [], "found": []}} for k in TH.TACTICS}
    strat = {k: {"n": 0, "swing": [], "ex": []} for k in TH.STRATEGY}
    all_costs = []  # what an ordinary move of yours costs, to compare each structure against
    imb = {"bishops_mine": [], "bishops_theirs": [], "iso_mine": [], "passed_mine": [], "passed_theirs": [], "opposite_castling": []}
    for u, r in R.items():
        g = meta[u]; gid = u.rsplit("/", 1)[-1]
        P = r["plies"]; me = chess.WHITE if g["color"] == "white" else chess.BLACK
        prev = chess.STARTING_FEN
        res = 1 if g["outcome"] == "W" else 0.5 if g["outcome"] == "D" else 0
        for i, p in enumerate(P):
            before = chess.Board(prev)
            ex = {"gid": gid, "ply": i, "end": g["end"], "tc": g["tc"], "opp": g["opp"]}
            if p["mine"]:
                # missed: there was a tactic and you played something else
                if p.get("tag") in ("miss", "mistake", "blunder") and p.get("best"):
                    try: m = TH.classify_tactic(before, before.parse_san(p["best"]))
                    except ValueError: m = None
                    if m: tac[m]["missed"] += 1; tac[m]["ex"]["missed"].append({**ex, "san": p["best"]})
                # allowed: your move let them play one
                if p.get("tag") in ("mistake", "blunder") and i + 1 < len(P):
                    after = chess.Board(p["fen"]); nx = P[i + 1]
                    try: m = TH.classify_tactic(after, after.parse_san(nx["best"] or nx["san"]))
                    except ValueError: m = None
                    if m: tac[m]["allowed"] += 1; tac[m]["ex"]["allowed"].append({**ex, "ply": i, "san": nx["best"] or nx["san"]})
                # found: they slipped and you punished it with the best move
                if i and P[i - 1].get("drop", 0) >= 15 and not P[i - 1]["mine"] and not p.get("best") and p.get("tag") in ("best", "great", "brilliant", "excellent"):
                    try: m = TH.classify_tactic(before, before.parse_san(p["san"]))
                    except ValueError: m = None
                    if m: tac[m]["found"] += 1; tac[m]["ex"]["found"].append({**ex, "san": p["san"]})
                # strategy: weaknesses your own move created, and what that very move cost
                if 10 <= i <= 70:
                    after = chess.Board(p["fen"])
                    base_ev = P[i - 1]["eval"]
                    cost_cp = max(-800, min(800, base_ev - p["eval"]))
                    all_costs.append(cost_cp)
                    def note(k):
                        strat[k]["n"] += 1; strat[k]["swing"].append(cost_cp)
                        now_cost = (base_ev - p["eval"]) / 100  # eval lost by this very move
                        if len(strat[k]["ex"]) < 60 and p.get("best") and p.get("drop", 0) >= 5 and 0.4 <= now_cost <= 6:
                            strat[k]["ex"].append({**ex, "san": p["san"], "uci": p["uci"], "fen": prev, "best": p.get("best"),
                                                   "cost": round(now_cost, 1), "color": g["color"], "why": STRAT_WHY[k].format(san=p["san"])})
                    if TH.isolated(after, me) > TH.isolated(before, me): note("isolated")
                    if TH.doubled(after, me) > TH.doubled(before, me): note("doubled")
                    if len(before.pieces(chess.BISHOP, me)) == 2 and len(after.pieces(chess.BISHOP, me)) < 2 and len(after.pieces(chess.BISHOP, not me)) == 2: note("bishops")
                    pawn_move = before.piece_type_at(chess.parse_square(p["uci"][:2])) == chess.PAWN  # only a pawn move loosens the shield
                    if pawn_move and before.has_castling_rights(me) is False and TH.shield(after, me) < TH.shield(before, me) and chess.square_file(after.king(me)) in (0, 1, 2, 5, 6, 7): note("kingshield")
                    if TH.passed(after, not me) > TH.passed(before, not me): note("passed")
                    if TH.rook_on_open(before, not me) is False and TH.rook_on_open(after, not me): note("openfile")
            prev = p["fen"]
        # imbalances right after your 20th move and the result, only in games level on material then (within a pawn)
        k = 38 if me == chess.WHITE else 39
        if len(P) > k and abs(A.balance(chess.Board(P[k]["fen"]), me)) <= 1:
            b = chess.Board(P[k]["fen"])
            mb, tb = len(b.pieces(chess.BISHOP, me)), len(b.pieces(chess.BISHOP, not me))
            if mb == 2 and tb < 2: imb["bishops_mine"].append(res)
            if tb == 2 and mb < 2: imb["bishops_theirs"].append(res)
            if TH.isolated(b, me): imb["iso_mine"].append(res)
            if TH.passed(b, me) > TH.passed(b, not me): imb["passed_mine"].append(res)
            if TH.passed(b, not me) > TH.passed(b, me): imb["passed_theirs"].append(res)
            km, kt = b.king(me), b.king(not me)
            if km is not None and kt is not None and abs(chess.square_file(km) - chess.square_file(kt)) >= 4: imb["opposite_castling"].append(res)
    T = []
    for k, (name, what, how) in TH.TACTICS.items():
        t = tac[k]
        if t["missed"] + t["allowed"] + t["found"] == 0: continue
        T.append({"id": k, "name": name, "what": what, "how": how, "missed": t["missed"], "allowed": t["allowed"], "found": t["found"],
                  "gave": TAC_GAVE.get(k, f"{name.lower()} chances"),  # "... most often gave them <gave>"
                  "scope": f"all {len(R)} analysed games; allowed = your mistakes and blunders after which their best reply was this",
                  "examples": {kk: sorted(v, key=lambda x: -x["end"])[:12] for kk, v in t["ex"].items()}})
    T.sort(key=lambda x: -(x["missed"] + x["allowed"]))
    S = []
    avg, avg_se = mean_se(all_costs)
    for k, (name, what, how) in TH.STRATEGY.items():
        st = strat[k]
        if st["n"] < 3: continue
        m, se = mean_se(st["swing"])
        extra = m - avg if m is not None and avg is not None else None  # cost beyond your average move, in centipawns
        gap_se = math.sqrt((se or 0) ** 2 + (avg_se or 0) ** 2)
        S.append({"id": k, "name": name, "what": what, "how": how, "created": st["n"],
                  "swing": None if extra is None else -round(extra),  # negative = costs you more than an average move
                  "extra_cost": None if extra is None else r1(extra / 100),
                  "significant": bool(extra is not None and st["n"] >= 100 and extra > 2 * gap_se),
                  "examples": sorted(st["ex"], key=lambda x: -x["end"])[:12]})
    S.sort(key=lambda x: (x["swing"] if x["swing"] is not None else 0))
    labels = {"bishops_mine": "You had the bishop pair", "bishops_theirs": "They had the bishop pair", "iso_mine": "You had an isolated pawn",
              "passed_mine": "You had more passed pawns", "passed_theirs": "They had more passed pawns", "opposite_castling": "Kings on opposite wings"}
    imbalances = [{"id": k, "label": labels[k], "games": len(v), "score": round(100 * sum(v) / len(v))} for k, v in imb.items() if len(v) >= 20]
    return T, {"themes": S, "imbalances": imbalances,
               "note": "Swing = how much more the move that created it cost than your average move, in pawns×100 (negative is worse). "
                       "Imbalances: games level on material after move 20."}


# ---- game list for viewer ----
KEEP = ("san", "uci", "fen", "mine", "eval", "drop", "best", "tag", "clock", "why", "explain", "better")

def split_explain(parts):
    if not parts:
        return {"explain": None}
    if isinstance(parts, str):  # great/brilliant: a single sentence
        return {"explain": parts}
    if isinstance(parts, dict):  # {"explain": ..., "better": ...}
        return {k: v for k, v in parts.items() if v or k == "explain"}
    return {"explain": " ".join(parts) or None}


def rook_sac(plies, i):
    """Easter egg: the player gives up a rook on purpose and it's a good move:
    a rook moves (or a rook is left) where the opponent's very next move captures it,
    the player didn't take anything worth a rook first, and the move cost little or nothing."""
    p = plies[i]
    if not p["mine"] or p["drop"] > 5 or i + 1 >= len(plies) or i < 10:
        return False
    if abs(plies[i - 1]["eval"]) >= 500 or p["eval"] < 0:  # only in balanced/slightly-better games, and it must keep you OK
        return False
    before = chess.Board(plies[i - 1]["fen"] if i else chess.STARTING_FEN)
    try:
        mv = before.parse_san(p["san"])
    except ValueError:
        return False
    took = before.piece_at(mv.to_square)
    if took and took.piece_type in (chess.ROOK, chess.QUEEN):
        return False
    after = chess.Board(p["fen"])
    try:
        reply = after.parse_san(plies[i + 1]["san"])
    except ValueError:
        return False
    victim = after.piece_at(reply.to_square)
    if not (victim and victim.color == before.turn and victim.piece_type == chess.ROOK):
        return False
    # a real sacrifice: two plies after their capture we're still down at least 3 points vs before our move
    me = before.turn
    bal = lambda b: sum(VAL[q.piece_type] * (1 if q.color == me else -1) for q in b.piece_map().values())
    later = chess.Board(plies[min(i + 2, len(plies) - 1)]["fen"])
    return bal(before) - bal(later) >= 3

# ---- plain-language comment for key moves (mistakes and great/brilliant moves) ----
PNAME = {chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop", chess.ROOK: "rook", chess.QUEEN: "queen", chess.KING: "king"}
def pawns(cp): return f"{abs(cp) / 100:.1f}"
VAL = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
def is_trade(before, played, after, reply):
    """Their capture just finishes an exchange we started (we took something at least as valuable)."""
    took = before.piece_at(played.to_square)
    lost = after.piece_at(reply.to_square)
    if not took or not lost:
        return False
    return reply.to_square == played.to_square and VAL[took.piece_type] >= VAL[lost.piece_type]
def _line_san(board, ucis, n):
    """The first n moves of a stored engine line, in SAN."""
    b = board.copy(stack=False); out = []
    for u in (ucis or [])[:n]:
        try: m = chess.Move.from_uci(u)
        except ValueError: break
        if m not in b.legal_moves: break
        out.append(b.san(m)); b.push(m)
    return out


def _was_capture(plies, k):
    """Did ply k capture something?"""
    if k < 0: return False
    b = chess.Board(plies[k - 1]["fen"] if k else chess.STARTING_FEN)
    try: m = chess.Move.from_uci(plies[k]["uci"])
    except ValueError: return False
    return m in b.legal_moves and b.is_capture(m)


def explain(plies, i):
    """Plain-language comment for key moves: {"explain": what happens, "better": the better move}."""
    p = plies[i]
    tag = p.get("tag")
    if tag not in ("blunder", "mistake", "miss", "inaccuracy", "great", "brilliant"):
        return None
    before = chess.Board(plies[i - 1]["fen"] if i else chess.STARTING_FEN)
    after = chess.Board(p["fen"])
    me = before.turn
    try:
        played = before.parse_san(p["san"])
    except ValueError:
        return None
    moved = before.piece_at(played.from_square)
    if tag in ("brilliant", "great"):
        wb = p.get("wp_before", 50)
        only = bool(p.get("only_move"))  # "the only move" is only said when the second-best move really is clearly worse
        if tag == "brilliant":
            line = A.uci_moves(p.get("pv"))
            if moved and A.is_sacrifice(before, played, after):  # the moved piece itself can be taken
                what = f"{p['san']} gives up your {PNAME[moved.piece_type]}"
            else:  # it leaves something else to be taken: name it from the engine line when there is one
                lost = after.piece_at(line[1].to_square) if len(line) > 1 and line[0] == played and line[1] in after.legal_moves else None
                what = (f"{p['san']} leaves your {PNAME[lost.piece_type]} to be taken" if lost and lost.color == me and lost.piece_type != chess.KING
                        else f"{p['san']} is a sacrifice")
            if not only:
                return f"{what}, and it works."
            if wb < 50:
                return f"{what}, and it works: it’s the only move that keeps you in the game."
            return f"{what}, and it works: it’s the only way to keep {'your winning edge' if wb > 70 else 'the advantage'}."
        if not only:
            return f"{p['san']} is the strongest move here."
        if wb < 50:
            return f"{p['san']} is the only move that keeps you in the game."
        if wb > 70:
            return f"{p['san']} keeps your winning edge. Anything else lets them back in."
        return f"{p['san']} is the only good move here. Anything else loses ground."
    # what does the opponent do now? (their best reply = next ply's best, or what they played if it was best)
    nxt = plies[i + 1] if i + 1 < len(plies) else None
    reply = None
    if nxt:
        rs = nxt["best"] or nxt["san"]
        try: reply = after.parse_san(rs)
        except ValueError: reply = None
    parts = []
    if tag == "miss" and i:
        parts.append(f"They had just slipped with {plies[i - 1]['san']}, and you didn’t punish it.")
    if after.is_stalemate():
        parts.append("This is stalemate, so the game ends in a draw.")
    elif reply is not None:
        rsan = after.san(reply)
        target = after.piece_at(reply.to_square)
        b2 = after.copy(); b2.push(reply)
        line = _line_san(after, nxt.get("pv"), 7) if nxt and nxt.get("pv") and nxt["pv"][0] == reply.uci() else []
        if b2.is_checkmate():
            parts.append(f"This allows mate: {rsan}.")
        elif p.get("why") == "allowed mate":
            parts.append(f"This allows mate: {' '.join(line) if line and line[-1].endswith('#') else rsan}.")
        elif p.get("why") == "let them attack":
            parts.append(f"This lets them attack your king, starting with {rsan}.")
        elif p.get("why") == "fork":
            hit = [b2.piece_at(sq) for sq in b2.attacks(reply.to_square)
                   if b2.piece_at(sq) and b2.piece_at(sq).color == me and b2.piece_at(sq).piece_type != chess.PAWN]
            names = sorted({PNAME[x.piece_type] for x in hit}, key=lambda n: ["king", "queen", "rook", "bishop", "knight"].index(n))[:2]
            parts.append(f"After this, {rsan} forks your {' and '.join(names)}." if len(names) == 2 else f"After this, {rsan} hits two of your pieces at once.")
        elif target is not None and target.color == me and target.piece_type != chess.PAWN and not is_trade(before, played, after, reply) \
                and (not b2.attackers(me, reply.to_square) or VAL[b2.piece_at(reply.to_square).piece_type] < VAL[target.piece_type]):
            parts.append(f"After this, {rsan} wins your {PNAME[target.piece_type]} on {chess.square_name(reply.to_square)}.")
        elif p.get("while_winning"):
            parts.append(f"You were clearly winning, and this lets them back in with {rsan}.")
        else:
            hits = [b2.piece_at(sq) for sq in b2.attacks(reply.to_square) if b2.piece_at(sq) and b2.piece_at(sq).color == me and b2.piece_at(sq).piece_type != chess.PAWN]
            if b2.is_check():
                parts.append(f"This lets them play {rsan} with check.")
            elif hits:
                top = max(hits, key=lambda x: VAL[x.piece_type])
                parts.append(f"This lets them play {rsan}, hitting your {PNAME[top.piece_type]}.")
            else:
                parts.append(f"This gives them {rsan}, a clearly better move.")
    better = None
    if p["best"]:
        try:
            bm = before.parse_san(p["best"])
            tgt = before.piece_at(bm.to_square)
            b3 = before.copy(); b3.push(bm)
            if b3.is_checkmate():
                better = f"{p['best']} was checkmate."
            elif tgt is not None and tgt.piece_type != chess.PAWN:
                mover = before.piece_at(bm.from_square)
                # "taking back" only when their previous move really captured on that square
                recapture = i > 0 and plies[i - 1]["uci"][2:4] == chess.square_name(bm.to_square) and _was_capture(plies, i - 1)
                safe = not b3.attackers(not me, bm.to_square) or VAL[mover.piece_type] < VAL[tgt.piece_type]
                verb = "taking back" if recapture else ("winning" if safe else "taking")
                better = f"{p['best']} was better, {verb} their {PNAME[tgt.piece_type]}."
            elif b3.is_check():
                better = f"{p['best']} was better, a strong check."
            else:
                better = f"{p['best']} was better."
        except ValueError:
            pass
    if not parts and not better:
        return None
    return {"explain": " ".join(parts) or None, "better": better}

# games index (small) + one file per game, fetched only when opened; unchanged files are left alone (stable ETags)
os.makedirs(f"{OUT}/g", exist_ok=True)
games, _gfiles = [], set()
try:
    with open("opp-avatars.json") as _f:
        _AV = json.load(_f)
except (OSError, ValueError):  # missing or half-written: no pictures this time
    _AV = {}
oav = lambda n: (_AV.get((n or "").lower()) or [None])[0]  # opponent's Chess.com picture, if they have one
for u, r in R.items():
    g = meta[u]
    gid = u.rsplit("/", 1)[-1]
    note = notes.get("games", {}).get(u)
    games.append({"id": gid, **{k: g[k] for k in ("url", "end", "tc", "time_control", "color", "outcome", "how", "rating", "opp", "opp_rating", "opening", "moves", "rating_diff")},
                  "acc": r["accuracy"]["me"], "noted": bool(note), "reviewed": True, "oav": oav(g["opp"])})
    dump_if_changed(f"{OUT}/g/{gid}.json",
                    {"acc": r["accuracy"], "counts": r["counts"], "note": note,
                     "plies": [{**{k: p.get(k) for k in KEEP if k not in ("explain", "better")}, **split_explain(explain(r["plies"], j) if p["mine"] else None),
                                **({"rooksac": True} if rook_sac(r["plies"], j) else {})}
                               for j, p in enumerate(r["plies"])]}, separators=(",", ":"))
    _gfiles.add(f"{gid}.json")
for _f in os.listdir(f"{OUT}/g"):  # games no longer in the window
    if _f.endswith(".json") and _f not in _gfiles:
        os.remove(f"{OUT}/g/{_f}")
# every other game too, so the list matches Chess.com; marked as not analysed yet
for g in G:
    if g["url"] not in R and g["tc"] in ("rapid", "blitz", "bullet", "daily"):
        games.append({"id": g["url"].rsplit("/", 1)[-1], **{k: g[k] for k in ("url", "end", "tc", "time_control", "color", "outcome", "how", "rating", "opp", "opp_rating", "opening", "moves", "rating_diff")},
                      "acc": None, "noted": False, "reviewed": False, "oav": oav(g["opp"])})
games.sort(key=lambda g: -g["end"])
_pz = C.Counter(x["gid"] for x in puzzles)  # "3 puzzles from this game"
for _x in games:
    if _pz[_x["id"]]: _x["pz"] = _pz[_x["id"]]


def strength():
    """Results against lower (75+ below you), similar (within 75) and higher (75+ above) rated opponents, per format.
    Percentages only from 10 games in a bucket (null below that) and marked few under 20; n is always there."""
    span = "since " + ts(START).strftime("%-d %b %Y") if USER == OWNER and LOCAL.get("owner_start") else "last 12 months"
    out = {}
    for tc in KEYS:
        xs = [g for g in G if in_fmt(g, tc) and g.get("rating") and g.get("opp_rating")]
        if len(xs) < 10: continue
        B = []
        for bid, label, ok in (("lower", "Lower rated (75+ below you)", lambda dlt: dlt <= -75),
                               ("similar", "Similar rating (within 75)", lambda dlt: -75 < dlt < 75),
                               ("higher", "Higher rated (75+ above you)", lambda dlt: dlt >= 75)):
            ys = [g for g in xs if ok(g["opp_rating"] - g["rating"])]
            n = len(ys)
            pc = lambda o: round(100 * sum(g["outcome"] == o for g in ys) / n) if n >= 10 else None
            B.append({"id": bid, "label": label, "n": n, "win": pc("W"), "draw": pc("D"), "loss": pc("L"),
                      "few": n < 20})  # under 20 games: shown, but shaky (null under 10)
        out[tc] = {"scope": f"all {len(xs)} {fmt_name(tc)} games, {span}", "buckets": B}
    return out


def hero():
    """Overview headline numbers per format. The last full analysed month (10+ games) when that is this month or the one
    before; otherwise (a low-volume profile) the last 20 analysed games, with their scope, never a month from long ago.
    first_analysed is the first analysed game of the format here: what "since you started" can honestly mean."""
    now = ts(d["generated"])
    prev_m = (now.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    mname = lambda m: dt.datetime.strptime(m, "%Y-%m").strftime("%B")
    def fig(S):
        return {"games": len(S), "acc": r1(sum(r["accuracy"]["me"] for _, r in S) / len(S)),
                "blunders": r1(sum(p["tag"] == "blunder" for _, r in S for p in r["plies"] if p["mine"]) / len(S)),
                "win": round(100 * sum(g["outcome"] == "W" for g, _ in S) / len(S)), "from": S[0][0]["end"], "to": S[-1][0]["end"]}
    month = lambda m: {"scope": "month", "month": m["m"], "label": mname(m["m"]), "games": m["n"], "acc": m["acc"],
                       "blunders": m["blunders"], "win": m["win"]}
    out = {}
    for tc in KEYS:
        if not eng.get(tc): continue
        xs = sorted(((meta[u], r) for u, r in R.items() if in_fmt(meta[u], tc)), key=lambda x: x[0]["end"])
        full = [m for m in dev[tc] if not m.get("too_few")]
        first = xs[0][0]["end"]
        h = {"first_analysed": first, "since": ts(first).strftime("%b %Y"), "analysed": len(xs)}
        if full and full[-1]["m"] >= prev_m:
            h.update(month(full[-1]))
            if len(full) > 1: h["prev"] = month(full[-2])
        else:
            S = xs[-20:]
            h.update(scope="last_games", label=f"last {len(S)} games", **fig(S))
            before = xs[-40:-20]
            if len(before) >= 10: h["prev"] = {"scope": "last_games", "label": f"the {len(before)} games before", **fig(before)}
            if full: h["stale_month"] = full[-1]["m"]  # the month the monthly table ends on: too old for a headline
        out[tc] = h
    return out


def coverage():
    """What the game counts are made of, so every page can use the same numbers: games = the list (games.json),
    analysed = games with a review; the rest are too short to analyse (under 6 moves), older than the analysis
    reaches, daily games, or left out by the sampling. partial: games older than the analysed span are listed
    unanalysed (a profile analysed with --days N), with a sentence the app can show."""
    un = [g for g in G if g["url"] not in R and g["tc"] in TCS]
    first = min((meta[u]["end"] for u in R), default=None)
    short = sum(1 for g in un if g["moves"] < 6)
    older = [g for g in un if g["moves"] >= 6 and first is not None and g["end"] < first]
    days = ((d.get("analysis") or {}).get("days") if isinstance(d.get("analysis"), dict) else None)
    if older and not days:  # not recorded by this analysis run: the longest usual span in which every game is analysed
        newest = max(g["end"] for g in un if g["moves"] >= 6)
        days = next((n for n in (365, 183, 90, 30) if newest < d["generated"] - n * 86400), None)
    out = {"games": len(games), "analysed": len(R), "not_analysed": len(games) - len(R), "too_short": short, "older": len(older),
           "daily": sum(1 for g in G if g["tc"] == "daily"), "first_analysed": first, "days": days if older else None,
           "partial": bool(older), "note": None}
    if older:
        mo = round(days / 30.44) if days else None
        span = (f"your last {mo} months" if mo and mo > 1 else "your last month" if mo else
                f"your games from {ts(first).strftime('%B %Y')} on")
        n = len(older)
        out["note"] = f"Analysis covers {span}: {n} older game{' is' if n == 1 else 's are'} listed but not analysed."
    return out


def repertoire():
    """What you actually play, grouped by your own first moves: '1.d4' as White, '1.e4 c6' as Black (last 6 months)."""
    c = C.Counter()
    for u, r in R.items():
        g = meta[u]
        if g["end"] < d["generated"] - 180 * 86400 or len(r["plies"]) < 2: continue
        c[(first_moves(r["plies"], 1 if g["color"] == "white" else 2), g["color"])] += 1
    return [{"name": f, "color": col, "games": n} for (f, col), n in c.most_common(3)]


# ---- Deep dive (Insights > Deep dive): what is real in this player's numbers, per format ----
# One pass over the analysed games builds a small record per game; every card is then counted from those records.
# Words: "real" = the gap holds at 99%, "probably" = at 95%, "close" = too close to call. Ranges are 95%.
# Plain Python, no resampling: ranges come from standard errors (per game, so moves of one game are not counted as independent).
DD_MIN = {"clock": 30, "finish": 40, "lose": 30, "tilt": 40, "trend": 30, "pressure": 150, "chain": 100, "last": 50, "h2h": 50}
DD_OPEN = 100  # "Deep dive opens at about 100 analysed games"
H2H = {OWNER: PARTNER, PARTNER: OWNER} if OWNER and PARTNER else {}  # head to head: the owner and the partner profile only
_SC = {"W": 1.0, "D": 0.5, "L": 0.0}
_ODD = ("inaccuracy", "mistake", "blunder", "miss")
_START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq"
_BANDS = ((25, 40), (40, 60.0001), (60.0001, 90.0001))  # win chances before the move: slightly worse, level, ahead


def dd_conf(z):
    return "real" if abs(z) >= 2.576 else "probably" if abs(z) >= 1.96 else "close"


def dd_share(k, n):
    """A share in % with its 95% range and the count behind it: [value, low, high, n]."""
    p = k / n
    se = math.sqrt(p * (1 - p) / (n - 1)) if n > 1 else 0
    return [round(100 * p, 1), round(100 * max(0, p - 1.96 * se), 1), round(100 * min(1, p + 1.96 * se), 1), n]


def dd_mean(xs, scale=1, nd=1):
    """A mean with its 95% range and the count behind it: [value, low, high, n]."""
    m, se = mean_se(xs)
    se = se or 0
    return [round(scale * m, nd), round(scale * (m - 1.96 * se), nd), round(scale * (m + 1.96 * se), nd), len(xs)]


def dd_z2(xa, xb):
    """Difference of two means (a minus b) and how many standard errors it is."""
    (ma, sa), (mb, sb) = mean_se(xa), mean_se(xb)
    if ma is None or mb is None or sa is None or sb is None: return None, 0.0
    se = math.sqrt(sa ** 2 + sb ** 2)
    return ma - mb, ((ma - mb) / se if se else 0.0)


def dd_rate(F, i):
    """Blunder rate (%) over the moves counted at f["c"][i] (moves) and [i + 1] (blunders), with a per-game standard error."""
    N = sum(f["c"][i] for f in F)
    if not N: return None, 0.0, 0
    r = sum(f["c"][i + 1] for f in F) / N
    n = len(F)
    var = sum((f["c"][i + 1] - r * f["c"][i]) ** 2 for f in F) / N ** 2 * (n / (n - 1) if n > 1 else 1)
    return 100 * r, 100 * math.sqrt(var), N


def dd_rate_gap(F, i, j):
    """Rate at i minus rate at j (in points) and its standard error, per game."""
    Ni, Nj = sum(f["c"][i] for f in F), sum(f["c"][j] for f in F)
    if not Ni or not Nj: return None, 0.0
    ri, rj = sum(f["c"][i + 1] for f in F) / Ni, sum(f["c"][j + 1] for f in F) / Nj
    n = len(F)
    var = sum(((f["c"][i + 1] - ri * f["c"][i]) / Ni - (f["c"][j + 1] - rj * f["c"][j]) / Nj) ** 2 for f in F) * (n / (n - 1) if n > 1 else 1)
    return 100 * (ri - rj), 100 * math.sqrt(var)


def dd_first(ev, thr):
    """Who first holds +thr (you: 1) or -thr (opponent: -1) on two moves in a row, and at which move index."""
    for i in range(1, len(ev)):
        if ev[i] >= thr and ev[i - 1] >= thr: return 1, i
        if ev[i] <= -thr and ev[i - 1] <= -thr: return -1, i
    return 0, None


def dd_games():
    """One record per analysed rapid/blitz/bullet game of 8+ moves, oldest first."""
    out, seen = [], C.Counter()
    revs = sorted(((meta[u], r) for u, r in R.items() if meta[u]["tc"] in TCS), key=lambda x: x[0]["end"])
    for gi, (g, r) in enumerate(revs):
        P = r["plies"]; n = len(P)
        b_, _, i_ = g["time_control"].partition("+")
        if not n or not b_.isdigit(): continue
        base, inc = int(b_), int(i_ or 0)
        # seconds spent on each of the first 40 moves; the clock both sides used in the whole game
        last = {True: base, False: base}; cnt = {True: 0, False: 0}; spent = []
        for i, p in enumerate(P):
            ck = p.get("clock"); m = p["mine"]
            if i < 40: spent.append(None if ck is None else last[m] - ck + inc)
            if ck is not None: last[m] = ck
            cnt[m] += 1
        dur = sum(base - last[k] + inc * cnt[k] for k in (True, False))
        # your own book: positions you have had on the board 3+ times before (first 20 moves)
        faced, outb, book, odd = [], False, 0, []
        for i in range(0, min(n, 40)):
            p = P[i]
            if not p["mine"]: continue
            key = " ".join(P[i - 1]["fen"].split(" ", 3)[:3]) if i else _START
            faced.append(key)
            if not outb and seen[key] >= 3: book += 1
            elif not outb: outb = True
            elif i >= 4 and P[i - 1]["tag"] in _ODD and spent[i] is not None:  # your reply to an odd move
                odd.append((spent[i], p["tag"] in ("blunder", "mistake", "miss")))
        for k in faced: seen[k] += 1
        if n < 16: continue
        ev = [p["eval"] for p in P]
        f = {"g": g, "s": _SC[g["outcome"]], "dur": dur, "base": base, "warm": gi >= 100, "n": n, "book": book, "odd": odd,
             "acc": r["accuracy"]["me"], "spm": _spm(g, r)}
        # the clock at move 20
        f["c20"] = None
        if n >= 40:
            a, b = (P[39], P[38]) if P[39]["mine"] else (P[38], P[39])
            if a.get("clock") is not None and b.get("clock") is not None:
                f["c20"] = (a["clock"] - b["clock"]) / base; f["def20"] = b["clock"] - a["clock"]
            # opponents' pace on quiet moves 6 to 10 (not a reply to an odd move, a capture or a check)
            f["pace"] = [spent[i] for i in range(10, 20) if not P[i]["mine"] and spent[i] is not None
                         and P[i - 1]["tag"] not in _ODD and not any(ch in P[i - 1]["san"] for ch in "x+#")]
        # first to a clearly winning position (+5, and +3 for the trend and the head to head)
        for thr in (500, 300):
            who, i = dd_first(ev, thr)
            f["w%d" % thr] = who
            if thr == 500 and who == 1:
                a = next((P[k].get("clock") for k in range(i, -1, -1) if P[k]["mine"]), None)
                b = next((P[k].get("clock") for k in range(i, -1, -1) if not P[k]["mine"]), None)
                dlt = (a - b) / base if a is not None and b is not None else 0
                f["wclk"] = 0 if dlt < -.1 else 2 if dlt > .1 else 1
        # the main reason of a lost game
        if g["outcome"] == "L":
            mx = max(ev); e12 = ev[23] if n > 23 else ev[-1]
            f["lose"] = ("time" if g["how"] == "timeout" and ev[-1] >= -150 else "thrown" if mx >= 300 else
                         "opening" if e12 <= -200 and mx < 150 else
                         "blunder" if any(p["mine"] and p["drop"] >= 20 and p["wp_before"] >= 35 for p in P) else "outplayed")
        # moves and blunders by situation: [side][slightly worse, level, ahead, right after own blunder, otherwise]
        c = [0] * 20
        bl_first = bl_last = None; nb = hung = 0
        for i, p in enumerate(P):
            isb = p["tag"] == "blunder"; wb = p["wp_before"]
            if p["mine"]:
                nb += isb; hung += p.get("why") == "hung piece"
            if isb and wb >= 30:
                if bl_first is None: bl_first = p["mine"]
                bl_last = p["mine"]
            if i < 8: continue
            o = 0 if p["mine"] else 10
            for k, (lo, hi) in enumerate(_BANDS):
                if lo <= wb < hi: c[o + 2 * k] += 1; c[o + 2 * k + 1] += isb
            if 25 <= wb <= 92:
                k = 3 if P[i - 2]["tag"] == "blunder" else 4
                c[o + 2 * k] += 1; c[o + 2 * k + 1] += isb
        f["c"] = c; f["blunders"] = nb; f["hung"] = hung
        f["bf"], f["bl"] = (bl_first, bl_last) if g["outcome"] != "D" else (None, None)
        f["ev10"] = max(-5, min(5, ev[19] / 100)) if n >= 20 else None
        out.append(f)
    return out


def dd_tilt_rows():
    """Every game whose start time is known (analysed games): how it went against what the ratings predict, the losing
    streak before it and the break since the previous game. 'Before' ratings are the previous game's (the data holds
    the rating after the game); the start is the end minus the time both sides used."""
    Gt = sorted((g for g in G if g["tc"] in TCS and g.get("rating") and g.get("opp_rating")), key=lambda g: g["end"])
    rows, last, prev, ls, ws = [], {}, None, 0, 0
    durs = {id(f["g"]): f["dur"] for f in DD}
    for g in Gt:
        s = _SC[g["outcome"]]; adj = 8 * (2 * s - 1)
        pre = last.get(g["tc"], g["rating"] - adj)
        if abs(pre - g["rating"]) > 40: pre = g["rating"] - adj
        last[g["tc"]] = g["rating"]
        res = s - 1 / (1 + 10 ** ((g["opp_rating"] + adj - pre) / 400))
        dur = durs.get(id(g))
        if prev is not None and dur is not None:
            rows.append({"g": g, "res": res, "s": s, "ls": ls, "ws": ws, "gap": g["end"] - dur - prev["end"]})
        ls = ls + 1 if g["outcome"] == "L" else 0
        ws = ws + 1 if g["outcome"] == "W" else 0
        prev = g
    return rows


DD = dd_games()
DD_T = dd_tilt_rows()
_pc = lambda x: f"{round(x)}%"
_one_in = lambda p: max(2, round(100 / p)) if p else 99
_need = lambda title, what, have: {"ok": False, "need": f"{title}: needs {what} (you have {have})."}


def dd_clock(F, tc):
    X = [f for f in F if f["c20"] is not None]
    B = [[f for f in X if f["c20"] < -.1], [f for f in X if -.1 <= f["c20"] < .1], [f for f in X if f["c20"] >= .1]]
    low = min(len(B[0]), len(B[2]))
    if low < DD_MIN["clock"]: return _need("The clock race", f"{DD_MIN['clock']} games per group", low)
    b = [dd_mean([f["s"] for f in x], 100) if x else [None, None, None, 0] for x in B]
    _, z = dd_z2([f["s"] for f in B[2]], [f["s"] for f in B[0]])
    apart = b[0][2] < b[2][1] or b[2][2] < b[0][1]  # the two ranges do not overlap
    conf = "real" if apart and abs(z) >= 2.576 else "probably" if abs(z) >= 1.96 else "close"
    lo, hi = _pc(b[0][0]), _pc(b[2][0])
    more = None
    if conf == "close":
        say = f"The clock at move 20 makes little difference for you in {fmt_name(tc)}. Use your time."
    elif z < 0:
        say = f"Behind on the clock at move 20 you score {lo}, ahead only {hi}. Your thinking time pays off: keep using it."
    elif conf == "real":
        say = f"Behind on the clock at move 20 you score {lo}. Ahead: {hi}. Reach move 20 with more than half your clock."
        more = dd_book(X, tc)
    else:
        say = f"Behind on the clock at move 20 you score {lo}, ahead {hi}. Probably a real gap: keep an eye on your clock early."
    out = {"ok": True, "conf": conf, "z": round(abs(z), 1) if z > 0 else 0, "n": len(X), "unit": "games", "say": say, "b": b,
           "share": round(100 * len(B[0]) / len(X))}
    if more: out["more"] = more
    return out


def dd_book(X, tc):
    """The clock race's second line: are you further behind when the opponent takes you out of your own opening early?
    Seconds only compare inside one time control, so: an exact format, or a class played (almost) only at one."""
    top, k = C.Counter(f["g"]["time_control"] for f in X).most_common(1)[0]
    if k < .9 * len(X): return None
    Y = [f for f in X if f["warm"] and f["g"]["time_control"] == top]
    early, late = [f["def20"] for f in Y if f["book"] < 3], [f["def20"] for f in Y if f["book"] >= 5]
    if len(early) < 30 or len(late) < 30: return None
    a, b = dd_mean(early), dd_mean(late)
    pace = [s for f in Y for s in f.get("pace", ())]
    if a[1] <= b[2] or not pace: return None  # ranges overlap: say nothing extra
    sec = max(1, math.floor(sum(pace) / len(pace)))
    return (f"It starts when they leave your opening early: {round(a[0])} s behind by move 20 instead of {round(b[0])}. "
            f"Until move 10, just develop: about {sec} second{'s' if sec != 1 else ''} a move.")


def dd_finish(F, tc):
    me = [f for f in F if f["w500"] == 1]; op = [f for f in F if f["w500"] == -1]
    low = min(len(me), len(op))
    if low < DD_MIN["finish"]: return _need("Finishing the job", f"{DD_MIN['finish']} winning positions on each side", low)
    wm = [1.0 if f["g"]["outcome"] == "W" else 0.0 for f in me]; wo = [1.0 if f["g"]["outcome"] == "L" else 0.0 for f in op]
    gap, z = dd_z2(wo, wm)
    conf = dd_conf(z)
    clk = []
    for k in range(3):
        x = [w for f, w in zip(me, wm) if f.get("wclk") == k]
        clk.append([round(100 * sum(x) / len(x)) if x else None, len(x)])
    a, b = _pc(100 * sum(wm) / len(wm)), _pc(100 * sum(wo) / len(wo))
    if conf == "close":
        say = f"You finish won games as well as your opponents ({a} vs {b}). Nothing to fix here."
    elif gap < 0:
        say = f"You finish won games better than your opponents ({a} vs {b}). Keep doing what you do."
    else:
        say = f"You win {a} of your winning positions. Opponents win {b} of theirs."
        if min(clk[0][1], clk[2][1]) >= 40 and clk[2][0] - clk[0][0] >= 10:
            say += f" Behind on the clock you win {clk[0][0]}%, ahead {clk[2][0]}%: the leak is the clock."
        else:
            say += " Once you are winning, check their threats before every move."
    return {"ok": True, "conf": conf, "z": round(z, 1) if gap > 0 else 0, "n": len(me) + len(op), "unit": "winning positions", "say": say,
            "me": [round(100 * sum(wm) / len(wm)), len(wm)], "opp": [round(100 * sum(wo) / len(wo)), len(wo)], "clk": clk}


_LOSE = ("thrown", "blunder", "time", "opening", "outplayed")
_LOSE_SHORT = {"thrown": "games you were winning", "blunder": "one big blunder", "time": "the clock", "opening": "the opening",
               "outplayed": "being slowly outplayed"}


def dd_lose(F, tc):
    L = C.Counter(f["lose"] for f in F if "lose" in f); n = sum(L.values())
    if n < DD_MIN["lose"]: return _need("How you lose", f"{DD_MIN['lose']} lost games", n)
    parts = [[k, round(100 * L[k] / n), L[k]] for k in _LOSE]
    rk = sorted(parts, key=lambda x: -x[2]); top, nxt = rk[0], rk[1]
    p1, p2 = top[2] / n, nxt[2] / n
    se = math.sqrt(max(p1 + p2 - (p1 - p2) ** 2, 0) / n)
    conf = dd_conf((p1 - p2) / se if se else 0)
    share = "Half of" if 45 <= top[1] <= 55 else f"{top[1]}% of"
    op = next(x[1] for x in parts if x[0] == "opening")
    if conf == "close":
        say = f"Your two main ways to lose: {_LOSE_SHORT[top[0]]} ({top[1]}%) and {_LOSE_SHORT[nxt[0]]} ({nxt[1]}%). Work on both."
    elif top[0] == "thrown":
        say = (f"{share} your losses were games you were winning. "
               + (f"Only 1 in {round(100 / op)} was lost in the opening. " if 0 < op <= 20 else "") + "Train finishing, not openings.")
    elif top[0] == "blunder":
        say = f"{share} your losses came from one big blunder in a fine position. Before you move, check what the piece stops guarding."
    elif top[0] == "time":
        say = f"{share} your losses were on time in positions you were not losing. Move faster early and keep a reserve."
    elif top[0] == "opening":
        say = f"{share} your losses were decided by move 12. Fix your openings first."
    else:
        say = f"{share} your losses had no single big mistake: you were slowly outplayed. Review those games move by move."
    return {"ok": True, "conf": conf, "z": 0, "n": n, "unit": "lost games", "say": say, "parts": parts}


_TILT = (("After a win", lambda t: t["ls"] == 0 and t["ws"] >= 1), ("1 loss", lambda t: t["ls"] == 1),
         ("2 losses", lambda t: t["ls"] == 2), ("3+ losses", lambda t: t["ls"] >= 3))
_BREAK = ((60, "a minute"), (600, "10 minutes"), (3600, "an hour"), (6 * 3600, "a night"))


def dd_tilt(tc):
    T = [t for t in DD_T if in_fmt(t["g"], tc)]
    grp = [[t for t in T if f(t)] for _, f in _TILT]
    low = min(len(grp[0]), len(grp[1]))
    if low < DD_MIN["tilt"]: return _need("Do you tilt?", f"{DD_MIN['tilt']} games after a win and after a loss", low)
    rows = [[lab, *(dd_mean([t["res"] for t in x], 100) if len(x) >= 2 else [None, None, None, len(x)])] for (lab, _), x in zip(_TILT, grp)]
    lost = [t for t in T if t["ls"] >= 1]
    norm = round(100 * sum(t["s"] for t in T) / len(T))
    hit = next((k for k in (1, 2, 3) if rows[k][4] >= DD_MIN["tilt"] and rows[k][3] < 0), None)
    z = 0
    if hit:
        x = grp[hit]; m, se = mean_se([t["res"] for t in x]); z = abs(m / se) if se else 0
        say = (f"Stop after {hit} loss{'es' if hit > 1 else ''} in a row: your next game scores {round(100 * sum(t['s'] for t in x) / len(x))}% "
               f"(normally {norm}%).")
        cuts = [0] + [c for c, _ in _BREAK] + [1e12]
        for k in range(1, 5):  # the shortest break after which the next game is back in its normal range
            y = [t["res"] for t in lost if cuts[k] <= t["gap"] < cuts[k + 1]]
            if len(y) >= 20 and dd_mean(y)[2] >= 0:
                say += " Come back the next day." if k == 4 else f" A break of {_BREAK[k - 1][1]} resets it."
                break
        conf = dd_conf(z)
    else:
        ok = [lab for lab, x in zip(("1", "2", "3+"), grp[1:]) if len(x) >= DD_MIN["tilt"]]
        after = "a loss" if ok == ["1"] else (", ".join(ok[:-1]) + " or " + ok[-1] + " losses")
        say = f"No tilt: after {after} you play at your normal level."
        quick = [t["res"] for t in lost if t["gap"] < 60]
        if len(quick) >= 10 and dd_mean(quick)[2] < 0:
            say += " One rule: wait a minute before the rematch" + (f" (small sample: {len(quick)} games)." if len(quick) < 40 else ".")
        else:
            say += " No need to stop after a bad run."
        lo = dd_mean([t["res"] for t in lost], 100)[1]  # how big a slump the games after a loss still allow
        conf = "real" if lo > -5 else "probably" if lo > -8 else "close"
    return {"ok": True, "conf": conf, "z": round(z, 1), "n": len(T), "unit": "games", "say": say, "rows": rows, "found": bool(hit)}


# label, in a sentence, record -> value, better (1 higher, -1 lower, 0 neither), decimals, unit, needs one time control
_TREND = (("Accuracy", "accuracy", lambda f: f["acc"], 1, 1, "%", False),
          ("Blunders a game", "blunders a game", lambda f: f["blunders"], -1, 2, "", False),
          ("Hung pieces a game", "hung pieces a game", lambda f: f["hung"], -1, 2, "", False),
          ("Position after move 10", "your position after move 10", lambda f: f["ev10"], 1, 2, "", False),
          ("Won when clearly winning", "games won when clearly winning", lambda f: None if f["w300"] != 1 else 100.0 * (f["g"]["outcome"] == "W"), 1, 0, "%", False),
          ("Clock lead at move 20", "your clock lead at move 20", lambda f: None if f["c20"] is None else 100 * f["c20"], 1, 1, "%", True),
          ("Games lost on time", "games lost on time", lambda f: 100.0 * (f["g"]["outcome"] == "L" and f["g"]["how"] == "timeout"), -1, 0, "%", True),
          ("Seconds a move", "seconds a move", lambda f: f["spm"], 0, 1, "s", True))
_DD_NOW = max((g["end"] for g in G), default=0)


def dd_trend(F, tc):
    A = [f for f in F if f["g"]["end"] > _DD_NOW - 90 * 86400]
    B = [f for f in F if _DD_NOW - 180 * 86400 < f["g"]["end"] <= _DD_NOW - 90 * 86400]
    if min(len(A), len(B)) < DD_MIN["trend"]:
        return {"ok": False, "need": f"What really changed: needs {DD_MIN['trend']} games in each 90 days (you have {len(B)} and {len(A)})."}
    one = len({f["g"]["time_control"] for f in A + B}) == 1  # clock numbers only compare inside one time control
    rows = []
    for lab, word, fn, good, nd, unit, clocky in _TREND:
        if clocky and not one: continue
        a, b = [x for x in map(fn, A) if x is not None], [x for x in map(fn, B) if x is not None]
        if min(len(a), len(b)) < 10: continue
        dlt, z = dd_z2(a, b)
        if dlt is None: continue
        rows.append([lab, round(sum(b) / len(b), nd), round(sum(a) / len(a), nd), round(max(-9.9, min(9.9, z)), 1), dd_conf(z), good, nd, unit, word])
    real = sorted([r for r in rows if r[4] == "real" and r[1] != r[2]], key=lambda r: -abs(r[3]))
    fv = lambda r, v: f"{v:.{r[6]}f}{'%' if r[7] == '%' else ' s' if r[7] == 's' else ''}"
    def moved(r):
        if r[0] == "Clock lead at move 20" and r[1] <= 0 and r[2] <= 0:  # behind both times: say it as a deficit
            return f"your clock deficit at move 20 {'up' if r[2] < r[1] else 'down'} from {fv(r, -r[1])} to {fv(r, -r[2])} of the start time"
        return f"{r[8]} {'up' if r[2] > r[1] else 'down'} from {fv(r, r[1])} to {fv(r, r[2])}"
    if real:
        say = ("Real changes: " + ", ".join(moved(r) for r in real[:3])
               + (". Everything else is normal swing." if len(real) < len(rows) else "."))
    else:
        say = "Nothing has clearly changed in 90 days. Small moves are normal swing: do not read into them."
    return {"ok": True, "conf": "real" if real else "close", "z": 0, "n": len(A) + len(B), "unit": "games", "say": say,
            "rows": [r[:8] for r in rows], "games": [len(B), len(A)]}


def dd_pressure(F, tc):
    nm, no = sum(f["c"][0] for f in F), sum(f["c"][10] for f in F)
    if min(nm, no) < DD_MIN["pressure"]:
        return _need("Under pressure", f"{DD_MIN['pressure']} moves played when slightly worse", min(nm, no))
    rows = []
    for k, lab in enumerate(("Slightly worse", "Level", "Ahead")):
        (a, sa, n1), (b, sb, _) = dd_rate(F, 2 * k), dd_rate(F, 10 + 2 * k)
        if a is None or b is None: return _need("Under pressure", f"{DD_MIN['pressure']} moves played when slightly worse", 0)
        rows.append([lab, r1(a), r1(max(0, a - 1.96 * sa)), r1(a + 1.96 * sa), r1(b), r1(max(0, b - 1.96 * sb)), r1(b + 1.96 * sb), n1])
    gap, se = dd_rate_gap(F, 0, 10)
    z = gap / se if se else 0
    conf = dd_conf(z)
    a, b = rows[0][1], rows[0][4]
    if conf == "close":
        say = "You hold up under pressure as well as your opponents. Nothing to fix here."
    elif gap < 0:
        say = f"Slightly worse, you blunder less than your opponents ({a:.0f}% of moves vs {b:.0f}%). Keep defending like that."
    elif _one_in(a) != _one_in(b):
        say = f"Slightly worse, you blunder 1 move in {_one_in(a)}. Opponents in the same spot: 1 in {_one_in(b)}. When behind, defend first."
    else:
        say = f"Slightly worse, you blunder {a:.0f}% of your moves. Opponents in the same spot: {b:.0f}%. When behind, defend first."
    return {"ok": True, "conf": conf, "z": round(z, 1) if gap > 0 else 0, "n": nm, "unit": "moves when slightly worse", "say": say, "rows": rows}


def dd_chain(F, tc):
    (a, sa, na), (b, sb, nb) = dd_rate(F, 6), dd_rate(F, 8)
    if na < DD_MIN["chain"] or not nb or not b:
        return _need("The second blunder", f"{DD_MIN['chain']} moves played right after a blunder", na)
    gap, se = dd_rate_gap(F, 6, 8)
    z = gap / se if se else 0
    conf = dd_conf(z)
    if conf != "close" and gap > 0:
        say = f"Right after a blunder, your next move is a blunder 1 time in {_one_in(a)} (normally 1 in {_one_in(b)}). Take five extra seconds on it."
    else:
        say = "A blunder does not shake you: your next move is as safe as any other. Keep that calm."
    return {"ok": True, "conf": conf, "z": 0, "n": na, "unit": "moves right after a blunder", "say": say,
            "after": [r1(a), r1(max(0, a - 1.96 * sa)), r1(a + 1.96 * sa), na], "norm": [r1(b), r1(max(0, b - 1.96 * sb)), r1(b + 1.96 * sb), nb],
            "x": round(a / b, 1)}


def dd_last(F, tc):
    X = [f for f in F if f["bf"] is not None]
    if len(X) < DD_MIN["last"]: return _need("The last blunder decides", f"{DD_MIN['last']} decided games with a blunder", len(X))
    lost = lambda f, mine: (f["g"]["outcome"] == "L") == mine  # did the side that blundered lose?
    fl, ll = [1.0 * lost(f, f["bf"]) for f in X], [1.0 * lost(f, f["bl"]) for f in X]
    mine = [f for f in X if f["bf"]]
    win = round(100 * sum(f["g"]["outcome"] == "W" for f in mine) / len(mine)) if mine else None
    gap, z = dd_z2(ll, fl)
    conf = dd_conf(z)
    a, b = dd_share(sum(fl), len(fl)), dd_share(sum(ll), len(ll))
    if conf != "close" and gap > 0 and win is not None and win >= 25 and len(mine) >= 20:
        say = f"Blundering first costs little: you still win {win}%. Blundering last loses {_pc(b[0])}. Never resign early, never relax."
    else:
        say = f"Whoever blunders last loses {_pc(b[0])} of the time. Stay alert until the final move."
    return {"ok": True, "conf": conf, "z": 0, "n": len(X), "unit": "games", "say": say, "first": a, "last": b, "win": win}


def dd_think(F, tc):
    """Mistakes page line: does a long think on the reply to an odd move end in a mistake more often than a quick reply?
    Quick and long are the fastest and the slowest third of those replies. None unless it is clearly true."""
    xs = [x for f in F if f["warm"] and f["n"] >= 40 for x in f["odd"]]
    if len(xs) < 300: return None
    ss = sorted(s for s, _ in xs); q1, q2 = ss[len(ss) // 3], ss[2 * len(ss) // 3]
    a, b = [1.0 * bad for s, bad in xs if s < q1], [1.0 * bad for s, bad in xs if s >= q2]
    if min(len(a), len(b)) < 100: return None
    gap, z = dd_z2(b, a)
    ra, rb = sum(a) / len(a), sum(b) / len(b)
    if z < 2.576 or not ra or rb / ra < 1.5: return None
    x = rb / ra
    often = "twice as often" if 1.75 <= x < 2.3 else "three times as often" if 2.7 <= x < 3.4 else f"{x:.1f} times as often"
    sec = max(2, round(q2))
    return {"say": f"A long think after an odd move ends in a mistake {often} as a quick reply. If you see nothing in {sec} seconds, play the solid move.",
            "quick": round(100 * ra), "long": round(100 * rb), "sec": sec, "n": len(a) + len(b)}


# label, record -> value, decimals, unit, the word for it in the sentence (in the order the sentence names gaps)
_H2H = (("Accuracy", lambda f: f["acc"], 1, "%", "accuracy"), ("Blunders a game", lambda f: f["blunders"], 2, "", "blunders a game"),
        ("Hung pieces a game", lambda f: f["hung"], 2, "", "hung pieces"),
        ("Won when clearly winning", lambda f: None if f["w300"] != 1 else 100.0 * (f["g"]["outcome"] == "W"), 0, "%", "finishing"),
        ("Losses on time", lambda f: None if f["g"]["outcome"] != "L" else 100.0 * (f["g"]["how"] == "timeout"), 0, "%", "time losses"),
        ("Clock lead at move 20", lambda f: None if f["c20"] is None else 100 * f["c20"], 1, "%", "the clock at move 20"),
        ("Seconds a move", lambda f: f["spm"], 1, "s", "speed"))
_H2H_SAY = ("time losses", "the clock at move 20", "finishing", "accuracy", "hung pieces", "blunders a game", "speed")


def dd_h2h_self(F, tc):
    """This player's side of the head to head for one format: each number with its 95% range."""
    rows = {}
    for lab, fn, nd, unit, _ in _H2H:
        xs = [x for x in map(fn, F) if x is not None]
        if len(xs) >= 20: rows[lab] = dd_mean(xs, 1, nd)
    top, k = C.Counter(f["g"]["time_control"] for f in F).most_common(1)[0]
    return {"n": len(F), "rating": F[-1]["g"]["rating"], "rows": rows, "tc": top if k >= .95 * len(F) else None}


_DD_COACH = ("clock", "finish", "lose", "tilt", "pressure")  # the Coach line: the first of these that is likely real and something to act on
DD_SELF = {}


def deep(tc):
    F = [f for f in DD if in_fmt(f["g"], tc)]
    out = {"n": len(F), "open": DD_OPEN}
    if not F: return out
    cards = {"clock": dd_clock(F, tc), "finish": dd_finish(F, tc), "lose": dd_lose(F, tc), "tilt": dd_tilt(tc), "trend": dd_trend(F, tc),
             "pressure": dd_pressure(F, tc), "chain": dd_chain(F, tc), "last": dd_last(F, tc)}
    out["cards"] = cards
    act = lambda k: bool(cards[k].get("ok") and cards[k]["conf"] == "real"
                         and (cards[k]["z"] > 0 if k in ("clock", "finish", "pressure") else cards[k]["found"] if k == "tilt" else True))
    out["top"] = next((k for k in _DD_COACH if act(k)), None)
    th = dd_think(F, tc)
    if th: out["think"] = th
    if USER in H2H and len(F) >= DD_MIN["h2h"]: DD_SELF[tc] = dd_h2h_self(F, tc)
    return out


def write_compare(display):
    """Head to head (owner and brother only): each build saves its own side next to its summary, then writes the same
    small compare.json into both folders when the other side is there. Whichever profile is built last refreshes both;
    a missing or unreadable other side never stops a build."""
    if USER not in H2H: return False
    try:
        me = {"name": USER, "display": display, "formats": DD_SELF}
        dump_if_changed(f"{OUT}/h2h-self.json", me, separators=(",", ":"))
        other = H2H[USER]
        nf = f"notes{'' if other == OWNER else '-' + other}.json"
        odir = SITE + ("/" + json.load(open(nf)).get("slug", "") if os.path.exists(nf) else "")
        odir = odir.rstrip("/")
        if os.path.abspath(odir) == os.path.abspath(OUT) or not os.path.exists(f"{odir}/h2h-self.json"): return False
        them = json.load(open(f"{odir}/h2h-self.json"))
        if them.get("name") != other: return False
        a, b = sorted((me, them), key=lambda x: x["name"] != OWNER)  # the owner first, so both folders get the same bytes
        fm = {}
        both = [k for k in a["formats"] if k in b["formats"] and min(a["formats"][k]["n"], b["formats"][k]["n"]) >= DD_MIN["h2h"]]
        for k in both:
            A, B = a["formats"][k], b["formats"][k]
            if ":" not in k and not (A.get("tc") and A.get("tc") == B.get("tc")):
                # a class the two play at different time controls: compare inside the exact one both play most
                sub = max((x for x in both if x.startswith(k + ":")), key=lambda x: min(a["formats"][x]["n"], b["formats"][x]["n"]), default=None)
                if sub: fm[k] = {"use": sub}
                continue
            rows = []
            for lab, _, nd, unit, word in _H2H:
                x, y = A["rows"].get(lab), B["rows"].get(lab)
                if x and y: rows.append([lab, x[:3], y[:3], bool(x[1] > y[2] or x[2] < y[1]), nd, unit, word])
            if not rows: continue
            rank = lambda w: _H2H_SAY.index(w)
            gaps = sorted((r[6] for r in rows if r[3]), key=rank)
            same = sorted((r[6] for r in rows if not r[3]), key=lambda w: (w != "blunders a game", rank(w)))
            say = f"{abs(A['rating'] - B['rating'])} rating points apart" + (f", same {same[0]}" if same else "") + ". "
            say += ("The gap is " + (" and ".join(gaps) if len(gaps) <= 2 else ", ".join(gaps[:2]) + " and " + gaps[2]) + "."
                    if gaps else "No clear gap in any of these numbers.")
            fm[k] = {"n": [A["n"], B["n"]], "rating": [A["rating"], B["rating"]], "rows": [r[:6] for r in rows], "say": say}
        cmp_ = {"players": [{"name": a["name"], "display": a["display"]}, {"name": b["name"], "display": b["display"]}], "formats": fm}
        for dst in (OUT, odir):
            dump_if_changed(f"{dst}/compare.json", cmp_, separators=(",", ":"))
        return True
    except Exception as e:  # never fail a build over the comparison
        print("head to head skipped:", e)
        return False


payload = {"generated": d["generated"], "stats": {k: v for k, v in d["stats"].items() if k in ("chess_rapid", "chess_blitz", "chess_bullet", "tactics")},
           "series": series, "monthly": monthly, "dev": dev, "recent": recent, "engine": eng, "games": games, "notes": notes}
payload["notes"] = {k: v for k, v in notes.items() if k != "games"}
payload["rules"] = rules()
payload["formats"] = [k for tc in TCS if eng.get(tc) for k in (tc, *[x for x in TCX if cls_of(x) == tc and eng.get(x)])]
payload["format_labels"] = {k: tc_label(k.split(":", 1)[1]) for k in TCX}  # "blitz:180+2" -> "3+2"
if USER.lower() == LOCAL.get("owner", "").lower() and LOCAL.get("format_order"):
    payload["format_order"] = LOCAL["format_order"]  # the owner's preferred order (rapid first)
payload["player"] = {"name": USER, "display": notes.get("display", LOCAL.get("owner_display", USER) if USER == OWNER else USER)}
payload["learn"] = learn_summary
# Deep dive: per format, with the other per-format aggregates (formats.json on big profiles)
payload["deep"] = {k: deep(k) for k in payload["formats"]}
if USER in H2H:  # the app asks for compare.json only when this is set; the card stays hidden without a shared format
    payload["h2h"] = {"file": "compare.json", "ok": write_compare(payload["player"]["display"])}
# coach characters, rules heading and easter egg come from a private coaches.json (not in the public repo)
_cc = json.load(open("coaches.json")) if os.path.exists("coaches.json") else {}
payload["coaches"] = _cc.get("coaches", [{"id": "coach", "name": "Coach", "avatar": None, "role": "coach"}])
payload["rules_title"] = _cc.get("rules_title", "Book rules")
payload["easter"] = _cc.get("easter")
payload["credits_extra"] = _cc.get("credits_extra", "")
_vp = os.environ.get("TEMPO_VAPID") or os.path.expanduser("~/.tempo.noindex/vapid.json")
_push_profiles = (OWNER, PARTNER)  # notify.py only sends to these; others get no notification settings
payload["push_key"] = json.load(open(_vp))["public"] if os.path.exists(_vp) and USER in _push_profiles else None  # Web Push public key
payload["coach"] = notes.get("coach", payload["coaches"][0]["id"])
# profiles that were handed the shared starter code: the app nudges them (gently) to pick their own in Settings
payload["code_nudge"] = USER in [u.lower() for u in LOCAL.get("starter_code_profiles", ())]
_fam = C.Counter((g["family"], g["color"]) for g in G if g["end"] >= d["generated"] - 180 * 86400)
payload["coverage"] = coverage()
payload["hero"] = hero()
# every name a mistake category, blunder cause, tactic or goal metric goes by, for the app's own sentences
payload["labels"] = {"themes": CAT, "why": {**{w: why_name(w) for w in WHY_CAT}, "stalemate": why_name("stalemate")},
                     "tactics": {k: v[0] for k, v in TH.TACTICS.items()}, "metrics": {k: v[0] for k, v in GOAL_DEFS.items()}}
payload["profile"] = {**d.get("profile", {}), "analysed": len(R), "games": len(games),  # games: the list, as games_total
                      "openings": repertoire() or [{"name": f, "color": c, "games": n} for (f, c), n in _fam.most_common(3)],
                      "peaks": {tc[6:]: {"now": v.get("last", {}).get("rating"), "best": v.get("best", {}).get("rating")}
                                for tc, v in d["stats"].items() if tc in ("chess_rapid", "chess_blitz", "chess_bullet")},
                      "puzzle_peak": d["stats"].get("tactics", {}).get("highest", {}).get("rating")}  # avatar shown next to coach notes
payload["highlights"] = highlights()
payload["openings"] = openings()
payload["openings_reason"] = OPEN_REASON  # per format, only where the list is empty or a fallback
payload["opening_drill"] = opening_drill(payload["openings"])
FORMATS = payload["formats"]  # every format the app has a switch for gets its own plan
payload["goals"] = goals()
payload["coach_format"] = payload["goals"]["main"]  # the format the Today card and the notifications are about
payload["modes"] = modes()
payload["strength"] = strength()
payload["feedback"] = feedback({f: p["focus"]["title"] for f, p in payload["goals"]["formats"].items() if p.get("focus")})
payload["tactics"], payload["strategy"] = tactics_strategy()
payload["tactics_scope"] = payload["strategy"]["scope"] = f"all analysed games, all formats ({len(R)} games)"
# the format the app opens on: the owner's own choice (the first of format_order, rapid), else the plan's format
_df = (LOCAL["format_order"][0] if USER == OWNER and LOCAL.get("format_order") else payload["goals"]["main"])
payload["default_format"] = _df if _df in payload["formats"] else (payload["formats"] or [None])[0]
RULE_THEMES = {"cca": ("cca", "punish"), "hang": ("hang", "fork", "mate"), "endgame": ("endgame",), "convert": ("convert",),
               "activity": ("other",)}  # rules with no puzzle theme of their own (castle, develop, defend, time) get no link


def train_links(P):
    """'Train this' targets: tactic motifs, rules and opening rows -> puzzle theme ids with at least 5 puzzles for this
    player (a tactic with no theme of its own, like pins, links to the puzzles carrying that motif, from 5 too);
    opening rows -> their opening_drill ids."""
    ok = lambda ths: [t for t in ths if by_theme[t] >= 5]
    motifs = C.Counter(x["motif"] for x in puzzles if x["motif"])
    tac = {}
    for t in P["tactics"]:
        ths = ok(TAC_THEMES.get(t["id"], ()) + (("cca",) if t["id"] == "check" else ()))
        m = t["id"] if motifs[t["id"]] >= 5 else None
        if ths or m: tac[t["id"]] = {"themes": ths, "motif": m, "n": motifs[t["id"]]}
    rules_ = {it["id"]: {"themes": ok(RULE_THEMES[it["id"]])} for it in P["rules"]["items"] if ok(RULE_THEMES.get(it["id"], ()))}
    ops = {}
    for x in P["opening_drill"]:
        ops.setdefault(f"{x['color']}|{x['opening']}", {"drill": []})["drill"].append(x["id"])
    th = (P["goals"].get("focus") or {}).get("theme")
    return {"min_puzzles": 5, "tactics": tac, "rules": rules_, "openings": ops,
            "focus": {"themes": ok(FOCUS_FAMILY.get(th, (th,)))} if th else None}
payload["train_links"] = train_links(payload)
if not notes.get("headline"):  # no hand-written report: write one from this player's own numbers
    payload["notes"].pop("next", None)
    _G = payload["goals"]
    payload["notes"].update(auto_report(_G["main"], _G))
    for _f, _p in _G["formats"].items():  # the Coach page shows the report of the format picked there
        if _p.get("focus"): _p["report"] = auto_report(_f, _p)
# per-time-control aggregates: in summary.json while they're small, else in formats.json, loaded when one is picked
_LAZY = ("series", "recent", "engine", "dev", "openings", "strength", "deep")
def _split_tcx(P):
    base = {k: ({x: y for x, y in v.items() if x not in TCX} if k in _LAZY else v) for k, v in P.items()}
    base["monthly"] = [{x: y for x, y in m.items() if x not in TCX} for m in P["monthly"]]
    extra = {k: {x: P[k][x] for x in TCX if x in P[k]} for k in _LAZY}
    extra["monthly"] = {m["m"]: {x: m[x] for x in TCX if x in m} for m in P["monthly"]}
    return base, extra
if TCX:
    _sz = lambda o: len(json.dumps(o, separators=(",", ":")))
    _full = _sz({**payload, "games": payload["games"][:40]})
    _small = _sz(_split_tcx({**payload, "games": payload["games"][:40]})[0])
    if _full > 1.4 * _small:
        payload, _extra = _split_tcx(payload)
        payload["formats_file"] = "formats.json"
        dump_if_changed(f"{OUT}/formats.json", _extra, separators=(",", ":"))
    print(f"time controls {', '.join(TCX)}: summary {round(_small / 1e3)} KB without them, {round(_full / 1e3)} KB with"
          + (" (moved to formats.json)" if payload.get("formats_file") else ""))
# the full game list is big and only needed on the Games tab: ship it separately, keep a recent slice in summary
dump_if_changed(f"{OUT}/games.json", payload["games"], separators=(",", ":"))
payload["games_total"] = len(payload["games"])
if "games.json" in open("template.html").read():  # only once the app knows how to load the full list lazily
    payload["games"] = payload["games"][:40]
dump_if_changed(f"{OUT}/summary.json", payload, separators=(",", ":"))
dump_if_changed(f"{OUT}/puzzles.json", puzzles, separators=(",", ":"))
copy_if_changed("template.html", f"{OUT}/index.html")
if os.path.exists("login.html"):
    copy_if_changed("login.html", f"{OUT}/login.html")


def _shell_hash():
    """Content hash of the app shell (page + static files, not sw.js itself) for the service worker's cache name."""
    h = hashlib.sha256()
    for f in ("template.html", "login.html"):
        if os.path.exists(f): h.update(open(f, "rb").read())
    for root, dirs, files in os.walk("static"):
        dirs.sort()
        for f in sorted(files):
            if f != "sw.js":
                h.update(os.path.relpath(os.path.join(root, f), "static").encode()); h.update(open(os.path.join(root, f), "rb").read())
    return h.hexdigest()[:12]


def _copy_static(src, dst):
    if os.path.basename(src) == "sw.js":  # works with and without the __BUILD__ placeholder
        txt = open(src).read()
        if "__BUILD__" in txt:
            write_if_changed(dst, txt.replace("__BUILD__", _shell_hash()))
            return dst
    copy_if_changed(src, dst)
    return dst


if USER == OWNER and os.path.exists("start.html"):  # public start page + kit download
    os.makedirs(f"{SITE}/start", exist_ok=True)
    # contact address for the public legal pages lives in contact.txt (one line); placeholder until it exists
    contact = open("contact.txt").read().strip() if os.path.exists("contact.txt") else ""
    def fill(src, dst):
        html = open(src).read()
        rep = f'<a href="mailto:{contact}">{contact}</a>' if contact else "the person who invited you to Tempo"
        # the start page is public: use its own copy of the pieces instead of the logged-in /pieces/
        write_if_changed(dst, html.replace("CONTACT_EMAIL", rep).replace("../pieces/", "pieces/"))
    fill("start.html", f"{SITE}/start/index.html")
    shutil.copytree("static/pieces/staunty", f"{SITE}/start/pieces/staunty", dirs_exist_ok=True, copy_function=_copy_static)
    for page in ("privacy", "terms", "about"):
        if os.path.exists(f"{page}.html"):
            fill(f"{page}.html", f"{SITE}/start/{page}.html")
    if os.path.exists("dist/tempo-kit.zip"):
        copy_if_changed("dist/tempo-kit.zip", f"{SITE}/start/tempo-kit.zip")
if os.path.isdir("static"):  # PWA manifest/icons + piece sets
    shutil.copytree("static", OUT, dirs_exist_ok=True, copy_function=_copy_static)
print(f"{OUT}/summary.json", round(os.path.getsize(f"{OUT}/summary.json") / 1e3), "KB,", len(games), "games,", len(puzzles), "puzzles")
