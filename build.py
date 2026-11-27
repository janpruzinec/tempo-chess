"""Turn data[-user].json + notes[-user].json into the static site (site/ for the owner, site/<slug>/ for others).
  .venv/bin/python build.py [--user USERNAME]"""
import json, sys, datetime as dt, collections as C
import os, shutil
import chess

LOCAL = json.load(open("tempo.local.json")) if os.path.exists("tempo.local.json") else {}  # private owner settings
OWNER = LOCAL.get("owner", "")
USER = (sys.argv[sys.argv.index("--user") + 1] if "--user" in sys.argv else OWNER).lower()
if not USER: sys.exit("Usage: build.py --user YOUR_CHESSCOM_USERNAME")
SUFFIX = "" if USER == OWNER else f"-{USER}"
d = json.load(open(f"data{SUFFIX}.json"))
notes = json.load(open(f"notes{SUFFIX}.json")) if os.path.exists(f"notes{SUFFIX}.json") else {}
OUT = "site" + ("/" + notes["slug"] if notes.get("slug") else "")
os.makedirs(OUT, exist_ok=True)
TCS = ("rapid", "blitz", "bullet")
# owner: from owner_start in tempo.local.json; other players: last 12 months
START = (dt.datetime.fromisoformat(LOCAL["owner_start"]).timestamp() if USER == OWNER and LOCAL.get("owner_start")
         else d["generated"] - 365 * 86400)
G = [g for g in d["games"] if g["end"] >= START]
for _g in G:  # owner's call: an abandoned game counts as a resignation
    if _g["how"] == "abandoned":
        _g["how"] = "resigned"
R = {u: r for u, r in d["reviews"].items() if u in {g["url"] for g in G}}
# ---- split the vague "other" blunder type into something a player can act on ----
_V = {1: 1, 2: 3, 3: 3, 4: 5, 5: 9, 6: 0}
def _refine(g, r):
    P = r["plies"]; me = chess.WHITE if g["color"] == "white" else chess.BLACK
    bal = lambda b: sum(_V[q.piece_type] * (1 if q.color == me else -1) for q in b.piece_map().values())
    for i, p in enumerate(P):
        if p.get("why") == "threw a winning position":
            p["why"] = "let a won game slip"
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
            p["why"] = "let them attack"
        elif rep and after.is_capture(rep) and after.piece_at(rep.to_square) and after.piece_at(rep.to_square).piece_type == chess.PAWN or 1 <= lost < 3:
            p["why"] = "dropped a pawn"
        elif ("x" in best or "+" in best):
            p["why"] = "missed a capture or check"
        elif p.get("wp_before", 0) >= 70:
            p["why"] = "let a won game slip"
        elif p.get("phase") == "endgame":
            p["why"] = "endgame technique"
        else:
            p["why"] = "positional slip"
for _u, _r in R.items():
    _g = next((g for g in G if g["url"] == _u), None)
    if _g: _refine(_g, _r)

ts = lambda s: dt.datetime.fromtimestamp(s)
wr = lambda xs: (round(100 * sum(x["outcome"] == "W" for x in xs) / len(xs)) if xs else None, len(xs))

# ---- rating series & monthly ----
series = {tc: [[g["end"], g["rating"]] for g in G if g["tc"] == tc] for tc in TCS}
monthly = C.OrderedDict()
for g in G:
    if g["tc"] not in TCS: continue
    m = ts(g["end"]).strftime("%Y-%m")
    monthly.setdefault(m, {tc: [] for tc in TCS})[g["tc"]].append(g)
monthly = [{"m": m, **{tc: wr(v[tc]) for tc in TCS}} for m, v in monthly.items() if m >= ts(START).strftime("%Y-%m")]

# ---- recent window splits (last 90 days) ----
cut = d["generated"] - 90 * 86400
def splits(tc):
    X = [g for g in G if g["tc"] == tc and g["end"] >= cut]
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
    return {"all": wr(X),
            "color": {c: wr([g for g in X if g["color"] == c]) for c in ("white", "black")},
            "family": sorted([[f"{f} ({c})", *wr([g for g in X if g['family'] == f and g['color'] == c])]
                              for f in {g["family"] for g in X} for c in ("white", "black")
                              if len([g for g in X if g['family'] == f and g['color'] == c]) >= 5], key=lambda r: -r[2]),
            "how": C.Counter(g["how"] for g in lost).most_common(),
            "tilt": {"after_win": wr(after["W"]), "after_loss": wr(after["L"]), "after_2_losses": wr(streak_after_2L)},
            "castle": {"by10": wr([g for g in X if g["castled"] and g["castled"] <= 10 and g["moves"] > 15]),
                       "late": wr([g for g in X if (not g["castled"] or g["castled"] > 10) and g["moves"] > 15])}}
recent = {tc: splits(tc) for tc in TCS}

# ---- engine aggregates ----
meta = {g["url"]: g for g in G}
BINS = {"rapid": [(0, 60, "<1 min"), (60, 180, "1–3 min"), (180, 360, "3–6 min"), (360, 1e9, "6+ min")],
        "blitz": [(0, 15, "<15s"), (15, 45, "15–45s"), (45, 90, "45–90s"), (90, 1e9, "90s+")],
        "bullet": [(0, 5, "<5s"), (5, 15, "5–15s"), (15, 30, "15–30s"), (30, 1e9, "30s+")]}
def engine(tc):
    revs = [(meta[u], r) for u, r in R.items() if meta[u]["tc"] == tc]
    revs.sort(key=lambda x: x[0]["end"])
    if not revs: return None
    mine = [p for _, r in revs for p in r["plies"] if p["mine"]]
    phase = {}
    for ph in ("opening", "middlegame", "endgame"):
        ms = [p for p in mine if p["phase"] == ph]
        phase[ph] = [round(100 * sum(p["tag"] == "blunder" for p in ms) / max(1, len(ms)), 1), len(ms)]
    clock = []
    for lo, hi, lab in BINS[tc]:
        ms = [p for p in mine if p.get("clock") is not None and lo <= p["clock"] < hi]
        clock.append([lab, round(100 * sum(p["tag"] == "blunder" for p in ms) / max(1, len(ms)), 1), len(ms)])
    why = C.Counter(p.get("why", "other") for p in mine if p["tag"] == "blunder").most_common()
    winning = [(g, r) for g, r in revs if r["max_wp"] >= 85]
    labels = C.Counter(p["tag"] for p in mine)
    return {"n": len(revs), "from": revs[0][0]["end"], "to": revs[-1][0]["end"],
            "acc_series": [[g["end"], r["accuracy"]["me"], g["outcome"], g["url"].rsplit("/", 1)[-1]] for g, r in revs],
            "acc_avg": round(sum(r["accuracy"]["me"] for _, r in revs) / len(revs), 1),
            "opp_acc_avg": round(sum(r["accuracy"]["opp"] for _, r in revs) / len(revs), 1),
            "blunders_pg": round(labels["blunder"] / len(revs), 2),
            "misses_pg": round(labels["miss"] / len(revs), 2),
            "phase": phase, "clock": clock, "why": why,
            "convert": [sum(g["outcome"] == "W" for g, _ in winning), len(winning),
                        sum(g["outcome"] == "L" for g, _ in winning)],
            "winning_lost_how": C.Counter(g["how"] for g, _ in winning if g["outcome"] == "L").most_common(),
            "labels": labels}
eng = {tc: engine(tc) for tc in TCS}


# ---- development over time (rapid, month by month, engine-reviewed games) ----
def development(tc):
    by = C.OrderedDict()
    for u, r in sorted(R.items(), key=lambda x: meta[x[0]]["end"]):
        g = meta[u]
        if g["tc"] != tc: continue
        by.setdefault(ts(g["end"]).strftime("%Y-%m"), []).append((g, r))
    out = []
    for m, xs in by.items():
        if len(xs) < 5: continue
        mine = [p for _, r in xs for p in r["plies"] if p["mine"]]
        lab = C.Counter(p["tag"] for p in mine)
        def phase_rate(ph):
            ms = [p for p in mine if p["phase"] == ph]
            return round(100 * sum(p["tag"] == "blunder" for p in ms) / len(ms), 1) if len(ms) >= 20 else None
        spm = []
        for g, r in xs:
            base, _, inc = g["time_control"].partition("+")
            cl = [p["clock"] for p in r["plies"] if p["mine"] and p.get("clock") is not None]
            if cl and base.isdigit():
                spm.append((int(base) + int(inc or 0) * len(cl) - cl[-1]) / len(cl))
        winning = [g for g, r in xs if r["max_wp"] >= 85]
        out.append({"m": m, "n": len(xs), "win": round(100 * sum(g["outcome"] == "W" for g, _ in xs) / len(xs)),
                    "rating": round(sum(g["rating"] for g, _ in xs) / len(xs)),
                    "acc": round(sum(r["accuracy"]["me"] for _, r in xs) / len(xs), 1),
                    "blunders": round(lab["blunder"] / len(xs), 2), "mistakes": round(lab["mistake"] / len(xs), 2),
                    "misses": round(lab["miss"] / len(xs), 2),
                    "best_share": round(100 * (lab["best"] + lab["great"] + lab["brilliant"]) / max(1, len(mine))),
                    "ph": {ph: phase_rate(ph) for ph in ("opening", "middlegame", "endgame")},
                    "convert": round(100 * sum(g["outcome"] == "W" for g in winning) / len(winning)) if winning else None,
                    "sec_per_move": round(sum(spm) / len(spm), 1) if spm else None,
                    "len": round(sum(g["moves"] for g, _ in xs) / len(xs)),
                    "endgame_share": round(100 * sum(any(p["phase"] == "endgame" for p in r["plies"]) for _, r in xs) / len(xs)),
                    "castle": (lambda c: round(sum(c) / len(c), 1) if c else None)([g["castled"] for g, _ in xs if g["castled"]]),
                    "openings": C.Counter(f"{g['family']} ({g['color'][0].upper()})" for g, _ in xs).most_common(3)})
    return out
dev = {tc: development(tc) for tc in TCS}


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
    ply10 = r["plies"][19 if white else 20] if len(r["plies"]) > 21 else None
    base, _, inc = g["time_control"].partition("+")
    spent, prev = [], int(base) if base.isdigit() else None
    for p in mine:
        if p.get("clock") is None or prev is None: spent.append(None); continue
        spent.append(prev - p["clock"] + int(inc or 0)); prev = p["clock"]
    blunders = [(p, s) for p, s in zip(mine, spent) if p["tag"] == "blunder"]
    eg_win = any(p["phase"] == "endgame" and p["eval"] >= 300 for p in mine)
    return {
        "castled10": bool(g["castled"] and g["castled"] <= 10) if g["moves"] > 12 else None,
        "undeveloped": (undeveloped_minors(ply10["fen"], white) >= 2) if ply10 else None,
        "missed_cca": sum(1 for p in mine if p["best"] and ("x" in p["best"] or "+" in p["best"]) and p["drop"] >= 10),
        "allowed_tactic": sum(1 for p in mine if p["tag"] == "blunder" and p.get("why") in ("fork", "hung piece", "allowed mate")),
        "fast_blunders": [s is not None and s < 5 for _, s in blunders],
        "eg_win": eg_win, "eg_won": eg_win and g["outcome"] == "W",
        # advanced ("Next Level") checks
        "worse": any(p["eval"] <= -200 for p in mine), "saved": any(p["eval"] <= -200 for p in mine) and g["outcome"] in ("W", "D"),
        "won3": any(all(q["eval"] >= 300 for q in mine[k:k + 3]) for k in range(max(0, len(mine) - 2))),
        "eg_moves": sum(1 for p in mine if p["phase"] == "endgame"), "eg_blunders": sum(1 for p in mine if p["phase"] == "endgame" and p["tag"] == "blunder"),
        "low_moves": sum(1 for p in mine if p.get("clock") is not None and base.isdigit() and p["clock"] < 0.1 * int(base)),
        "low_blunders": sum(1 for p in mine if p.get("clock") is not None and base.isdigit() and p["clock"] < 0.1 * int(base) and p["tag"] == "blunder"),
        "passive15": (undeveloped_minors(r["plies"][29 if white else 30]["fen"], white) >= 1) if len(r["plies"]) > 31 else None,
        "outcome": g["outcome"],
    }


RULES = [
    ("cca", "Checks, captures, attacks: look at them every move",
     "His core thinking routine (book ch. 14): before you move, scan every check, capture and attack for both sides.",
     "Times per game the engine's move was a check or capture you missed (cost ≥10% win chance)",
     "low", lambda S: sum(s["missed_cca"] for s in S) / len(S), "{:.1f} / game"),
    ("hang", "Don't hang pieces; ask what their move attacks",
     "Most games under 1200 are decided by a piece left en prise or a simple fork, not by strategy.",
     "Blunders per game that let them win a piece, fork you or mate you",
     "low", lambda S: sum(s["allowed_tactic"] for s in S) / len(S), "{:.2f} / game"),
    ("slow", "Slow down on the critical move",
     "Assume your opponent has a point; look one move deeper before you commit.",
     "Share of your blunders played in under 5 seconds",
     "low", lambda S: (lambda b: 100 * sum(b) / len(b) if b else None)([x for s in S for x in s["fast_blunders"]]), "{:.0f}%"),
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
     "Won the game when you reached a winning endgame (+3)",
     "high", lambda S: (lambda v: 100 * sum(s["eg_won"] for s in v) / len(v) if v else None)([s for s in S if s["eg_win"]]), "{:.0f}%"),
]


pct = lambda v: 100 * sum(v) / len(v) if v else None
RULES_NEXT = [
    ("cca", "Checks, captures and attacks, for both sides",
     "Tactics are still where most games turn. Scan forcing moves for you and your opponent every move.",
     "Missed checks or captures that cost ≥10% win chance, per game",
     "low", lambda S: sum(s["missed_cca"] for s in S) / len(S), "{:.1f} / game"),
    ("convert", "Convert winning positions",
     "Once you're clearly winning, simplify and take away counterplay.",
     "Won the game after being +3 for three moves in a row",
     "high", lambda S: (lambda v: 100 * sum(s["outcome"] == "W" for s in v) / len(v) if v else None)([s for s in S if s["won3"]]), "{:.0f}%"),
    ("defend", "Defend worse positions",
     "Make it hard for them when you're worse; plenty of games are saved, not won.",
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
    items = []
    advanced = USER != OWNER
    for rid, rule, why, check, good, fn, fmt in (RULES_NEXT if advanced else RULES):
        item = {"id": rid, "rule": rule, "why": why, "check": check}
        for tc in TCS:
            xs = sorted(stats.get(tc, []), key=lambda x: x[0]["end"])
            if not xs: continue
            recent = [s for g, s in xs if g["end"] >= d["generated"] - 60 * 86400] or [s for _, s in xs[-30:]]
            val = fn(recent)
            by = C.OrderedDict()
            for g, s in xs: by.setdefault(ts(g["end"]).strftime("%Y-%m"), []).append(s)
            trend = [[m, round(fn(v), 2)] for m, v in by.items() if len(v) >= 5 and fn(v) is not None]
            item[tc] = {"value": None if val is None else round(val, 2), "label": None if val is None else fmt.format(val),
                        "trend": trend, "good": good, "n": len(recent)}
        items.append(item)
    return {"source": ("Topics from How to Win at Chess, Next Level (Ten Speed Press, 2026); checks are our own"
                       if advanced else "How to Win at Chess (Ten Speed Press, 2023); paraphrased"),
            "window": "last 60 days", "items": items}

# ---- learning: puzzles from the player's own mistakes ----
THEMES = {
    "hang": ("Hanging pieces", "You left a piece where it could be taken."),
    "fork": ("Forks", "One enemy piece attacked two of yours."),
    "mate": ("King safety", "Your move let them attack your king."),
    "punish": ("Punish their mistakes", "They erred, and there was a winning reply."),
    "cca": ("Checks and captures", "The best move was a check or a capture you didn't look at."),
    "convert": ("Finishing won games", "You were winning and let it slip."),
    "pawns": ("Loose pawns", "A pawn was left hanging or traded away for nothing."),
    "endgame": ("Endgame technique", "King and pawn moves in the endgame."),
    "other": ("Positional slips", "A calm move that quietly hands them a better position."),
}
def theme(p):
    if p["tag"] == "miss": return "punish"
    w = p.get("why")
    if w == "hung piece": return "hang"
    if w == "fork": return "fork"
    if w == "allowed mate": return "mate"
    if p["best"] and ("x" in p["best"] or "+" in p["best"]): return "cca"
    if w in ("threw a winning position", "let a won game slip"): return "convert"
    if w == "missed a capture or check": return "cca"
    if w == "let them attack": return "mate"
    if w == "dropped a pawn": return "pawns"
    if w == "endgame technique": return "endgame"
    return "other"

puzzles = []
for u, r in R.items():
    g = meta[u]
    gid = u.rsplit("/", 1)[-1]
    prev_fen = chess.STARTING_FEN
    for i, p in enumerate(r["plies"]):
        if p["mine"] and p["tag"] in ("blunder", "mistake", "miss") and p["best"] and p["drop"] >= 15:
            try:
                b = chess.Board(prev_fen); mv = b.parse_san(p["best"])
            except ValueError:
                prev_fen = p["fen"]; continue
            try:
                import themes as _TH
                _motif = _TH.classify_tactic(b, mv)
            except Exception:
                _motif = None
            puzzles.append({"motif": _motif, "id": f"{gid}-{i}", "gid": gid, "ply": i, "end": g["end"], "tc": g["tc"], "fen": prev_fen,
                            "played": p["san"], "best": p["best"], "best_uci": mv.uci(), "theme": theme(p),
                            "drop": p["drop"], "phase": p.get("phase"), "opp": g["opp"], "color": g["color"]})
        prev_fen = p["fen"]
puzzles.sort(key=lambda x: -x["end"])
by_theme = C.Counter(x["theme"] for x in puzzles)
recent_cut = d["generated"] - 60 * 86400
learn_summary = {"themes": [{"id": k, "name": THEMES[k][0], "about": THEMES[k][1], "count": n,
                             "recent": sum(1 for x in puzzles if x["theme"] == k and x["end"] >= recent_cut)}
                            for k, n in by_theme.most_common()],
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
def opening_group(name):
    # drop move tokens that Chess.com appends to opening names ("2.Nf3", "d5", "O-O")
    san = _re.compile(r"^(\d.*|[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8].*|O-O.*)$")
    words = [w for w in name.split() if not san.match(w)]
    cut = []
    for w in words:
        if w.lower() in ("variation", "line", "attack", "gambit") and len(cut) >= 3:
            cut.append(w); break
        cut.append(w)
        if len(cut) >= 5: break
    return " ".join(cut).replace("Caro Kann", "Caro-Kann").replace("Queens Pawn", "Queen's Pawn").replace("Defense", "Defence")

def openings():
    res = {}
    for tc in TCS:
        groups = {}
        for u, r in R.items():
            g = meta[u]
            if g["tc"] != tc: continue
            groups.setdefault((g["color"], opening_group(g["opening"])), []).append((g, r))
        rows = []
        for (color, name), xs in groups.items():
            if len(xs) < 5: continue
            def ev_at(r, move):
                k = 2 * move - (1 if color == "white" else 0)
                return r["plies"][k]["eval"] if len(r["plies"]) > k else None
            e10 = [v for v in (ev_at(r, 10) for _, r in xs) if v is not None]
            errs = C.Counter(); best_alt = {}; examples = {}
            ob = 0
            for g, r in xs:
                for i, p in enumerate(r["plies"][:24]):
                    if p["mine"] and (p.get("tag") in ("mistake", "blunder", "miss") or (p.get("tag") == "inaccuracy" and p["drop"] >= 8)):
                        key = f"{i // 2 + 1}{'.' if i % 2 == 0 else '...'} {p['san']}"
                        errs[key] += 1; best_alt.setdefault(key, C.Counter())[p.get("best") or "?"] += 1
                        examples.setdefault(key, (g["url"].rsplit("/", 1)[-1], i))
                        if p["tag"] == "blunder": ob += 1
            recurring = [{"move": k, "times": n, "better": best_alt[k].most_common(1)[0][0], "gid": examples[k][0], "ply": examples[k][1]}
                         for k, n in errs.most_common(4) if n >= 2]
            n = len(xs)
            rows.append({"name": name, "color": color, "games": n,
                         "win": round(100 * sum(g["outcome"] == "W" for g, _ in xs) / n),
                         "draw": round(100 * sum(g["outcome"] == "D" for g, _ in xs) / n),
                         "acc": round(sum(r["accuracy"]["me"] for _, r in xs) / n, 1),
                         "eval10": round(sum(e10) / len(e10)) if e10 else None,
                         "worse10": round(100 * sum(v <= -100 for v in e10) / len(e10)) if e10 else None,
                         "opening_blunders": round(ob / n, 2),
                         "recurring": recurring,
                         "last": max(g["end"] for g, _ in xs)})
        rows.sort(key=lambda x: -x["games"])
        res[tc] = rows
    return res


# ---- monthly goals with weekly check-ins (frozen per month in goals<-user>.json) ----
def _metrics(games_reviewed, games_all, tc):
    S = [(meta[u], r) for u, r in games_reviewed]
    mine = [p for _, r in S for p in r["plies"] if p["mine"]]
    out = {"n": len(S)}
    if S:
        out["blunders"] = round(sum(p["tag"] == "blunder" for p in mine) / len(S), 2)
        out["cca"] = round(sum(1 for p in mine if p.get("best") and ("x" in p["best"] or "+" in p["best"]) and p["drop"] >= 10) / len(S), 2)
        win = [g for g, r in S if r["max_wp"] >= 85]
        out["convert"] = round(100 * sum(g["outcome"] == "W" for g in win) / len(win)) if len(win) >= 3 else None
        spm = []
        for g, r in S:
            base, _, inc = g["time_control"].partition("+")
            cl = [p["clock"] for p in r["plies"] if p["mine"] and p.get("clock") is not None]
            if cl and base.isdigit(): spm.append((int(base) + int(inc or 0) * len(cl) - cl[-1]) / len(cl))
        out["spm"] = round(sum(spm) / len(spm), 1) if spm else None
    out["abandons"] = sum(1 for g in games_all if g["outcome"] == "L" and g["how"] == "abandoned")
    out["played"] = len(games_all)
    return out

GOAL_DEFS = {
    "blunders": ("Blunders per game", "low"),
    "cca": ("Missed checks and captures per game", "low"),
    "convert": ("Won when clearly winning", "high"),
    "spm": ("Seconds per move", "high"),
    "abandons": ("Abandoned games", "low"),
    "rapid_share": ("Share of games played as rapid", "high"),
}

def goals():
    gfile = f"goals{SUFFIX}.json"
    store = json.load(open(gfile)) if os.path.exists(gfile) else {}
    main = max(TCS, key=lambda tc: sum(1 for g in G if g["tc"] == tc and g["end"] >= d["generated"] - 60 * 86400))
    def window(t0, t1, tc):
        rv = [(u, r) for u, r in R.items() if meta[u]["tc"] == tc and t0 <= meta[u]["end"] < t1]
        al = [g for g in G if g["tc"] == tc and t0 <= g["end"] < t1]
        m = _metrics(rv, al, tc)
        allf = [g for g in G if t0 <= g["end"] < t1 and g["tc"] in TCS]
        m["rapid_share"] = round(100 * sum(g["tc"] == "rapid" for g in allf) / len(allf)) if allf else None
        return m
    def month_bounds(y, mo):
        a = dt.datetime(y, mo, 1); b = dt.datetime(y + (mo == 12), mo % 12 + 1, 1)
        return a.timestamp(), b.timestamp()
    now = ts(d["generated"])
    def make_targets(baseline, tc):
        items = []
        for gid in ("blunders", "cca", "convert", "spm", "rapid_share"):
            label, better = GOAL_DEFS[gid]
            b = baseline.get(gid)
            if gid == "spm" and tc != "rapid": continue
            if gid == "rapid_share" and not (USER == OWNER and LOCAL.get("goal_rapid_share")): continue
            if gid == "abandons": t = 0
            elif gid == "rapid_share": t = min(100, max(50, (b or 0) + 20))
            elif b is None: continue
            elif better == "low": t = round(b * 0.85, 2)
            else: t = round(min(100 if gid == "convert" else 1e9, b * 1.15 if gid == "spm" else b + 8), 1)
            items.append({"id": gid, "label": label, "better": better, "tc": tc, "baseline": b, "target": t})
        return items
    months = []
    for back in (1, 0):  # last month (review) and this month (in progress)
        y, mo = now.year, now.month - back
        if mo == 0: y, mo = y - 1, 12
        key = f"{y}-{mo:02d}"
        if key not in store:
        # freeze targets for this month from the previous month's numbers
            py, pm = (y, mo - 1) if mo > 1 else (y - 1, 12)
            base = window(*month_bounds(py, pm), main)
            # few analysed games last month: fall back to the player's overall numbers in this format
            overall = window(0, d["generated"] + 1, main)
            base = {k: (base.get(k) if base.get(k) is not None and base.get("n", 0) >= 10 else overall.get(k)) for k in set(base) | set(overall)}
            store[key] = {"set": d["generated"], "format": main, "items": make_targets(base, main)}
        entry = store[key]
        t0, t1 = month_bounds(y, mo)
        cur = window(t0, min(t1, d["generated"] + 1), entry["format"])
        wk = window(d["generated"] - 7 * 86400, d["generated"] + 1, entry["format"])
        items = []
        for it in entry["items"]:
            v, w = cur.get(it["id"]), wk.get(it["id"])
            ok = None if v is None else (v <= it["target"] if it["better"] == "low" else v >= it["target"])
            enough = cur["n"] >= 10 or it["id"] in ("abandons", "rapid_share")
            done = (back == 1)
            status = "too early" if v is None or not enough else ("achieved" if ok and done else "missed" if done else "on track" if ok else "off track")
            items.append({**it, "value": v, "week": w, "status": status})
        months.append({"month": key, "closed": back == 1, "format": entry["format"], "games": cur["n"], "played": cur["played"], "items": items})
    json.dump(store, open(gfile, "w"), indent=1)
    return {"main": main, "months": months}


# ---- coach feedback: last 15 analysed games vs the 15 before, per format ----
WHY_LABEL = {"hung piece": "hanging pieces", "fork": "forks", "allowed mate": "mating attacks", "let a won game slip": "letting won games slip",
             "positional slip": "positional slips", "dropped a pawn": "dropping pawns", "let them attack": "letting them attack your king",
             "missed a capture or check": "missing captures and checks", "endgame technique": "endgame technique"}
def feedback():
    out = {}
    _ids = {c["id"]: c["name"] for c in (json.load(open("coaches.json")).get("coaches", []) if os.path.exists("coaches.json") else [])}
    coach = _ids.get(notes.get("coach", ""), "Coach")
    for tc in TCS:
        xs = sorted([(meta[u], r) for u, r in R.items() if meta[u]["tc"] == tc], key=lambda x: x[0]["end"])
        if len(xs) < 20: continue
        last, prev = xs[-15:], xs[-30:-15]
        def m(S):
            mine = [p for _, r in S for p in r["plies"] if p["mine"]]
            win = [g for g, r in S if r["max_wp"] >= 85]
            spm = []
            for g, r in S:
                base, _, inc = g["time_control"].partition("+")
                cl = [p["clock"] for p in r["plies"] if p["mine"] and p.get("clock") is not None]
                if cl and base.isdigit(): spm.append((int(base) + int(inc or 0) * len(cl) - cl[-1]) / len(cl))
            return {"acc": round(sum(r["accuracy"]["me"] for _, r in S) / len(S), 1),
                    "blunders": round(sum(p["tag"] == "blunder" for p in mine) / len(S), 2),
                    "missed": round(sum(p["tag"] == "miss" for p in mine) / len(S), 2),
                    "convert": round(100 * sum(g["outcome"] == "W" for g in win) / len(win)) if len(win) >= 3 else None,
                    "spm": round(sum(spm) / len(spm), 1) if spm else None,
                    "win": round(100 * sum(g["outcome"] == "W" for g, _ in S) / len(S)),
                    "why": C.Counter(p.get("why") for p in mine if p["tag"] == "blunder" and p.get("why")).most_common(3)}
        a, b = m(last), m(prev)
        lines = []
        def trend(key, label, better, unit=""):
            if a.get(key) is None or b.get(key) is None: return None
            dlt = a[key] - b[key]
            if abs(dlt) < (0.15 if key in ("blunders", "missed") else 1.5): return None
            good = (dlt < 0) if better == "low" else (dlt > 0)
            return (good, f"{label} {'down' if dlt < 0 else 'up'} from {b[key]}{unit} to {a[key]}{unit}")
        tr = [t for t in (trend("blunders", "Blunders per game", "low"), trend("acc", "Accuracy", "high", "%"),
                          trend("missed", "Missed chances per game", "low"), trend("convert", "Winning positions converted", "high", "%"),
                          trend("spm", "Seconds per move", "high", "s")) if t]
        ups = [t[1] for t in tr if t[0]]; downs = [t[1] for t in tr if not t[0]]
        if ups: lines.append("Getting better: " + "; ".join(ups) + ".")
        if downs: lines.append("Slipping: " + "; ".join(downs) + ".")
        if a["why"]:
            top = WHY_LABEL.get(a["why"][0][0], a["why"][0][0])
            lines.append(f"Most of your recent blunders come from {top} ({a['why'][0][1]} of them in these 15 games).")
        focus = WHY_LABEL.get(a["why"][0][0], "") if a["why"] else ""
        out[tc] = {"coach": coach, "games": len(last), "from": last[0][0]["end"], "to": last[-1][0]["end"], "now": {k: v for k, v in a.items() if k != "why"},
                   "before": {k: v for k, v in b.items() if k != "why"}, "lines": lines, "focus": focus}
    return out


# ---- exact time controls (3+0 vs 3+2 vs 10+0 ...) ----
def tc_label(tcs):
    base, _, inc = tcs.partition("+")
    if "/" in base: return "Daily"
    m = int(base) // 60 if base.isdigit() else 0
    sec = int(base) % 60 if base.isdigit() else 0
    return (f"{m}" if not sec else f"{int(base)}s") + f"+{inc or 0}"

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
        win = [g for g, r in rv if r["max_wp"] >= 85]
        out.append({"tc": tcs, "label": tc_label(tcs), "class": xs[0]["tc"], "games": len(xs), "recent": len(recent),
                    "win": round(100 * sum(g["outcome"] == "W" for g in xs) / len(xs)),
                    "rating": xs[-1]["rating"] if xs else None, "last": max(g["end"] for g in xs),
                    "reviewed": len(rv),
                    "acc": round(sum(r["accuracy"]["me"] for _, r in rv) / len(rv), 1) if rv else None,
                    "blunders": round(sum(p["tag"] == "blunder" for p in mine) / len(rv), 2) if rv else None,
                    "time_losses": round(100 * sum(g["how"] == "timeout" for g in lost) / len(lost)) if lost else 0,
                    "convert": round(100 * sum(g["outcome"] == "W" for g in win) / len(win)) if len(win) >= 5 else None})
    out.sort(key=lambda m: -m["games"])
    return out


# ---- tactics (motifs missed / allowed / found) and strategy (structures you create and how they go) ----
import themes as TH
STRAT_WHY = {
    "isolated": "You played {san}, which left you with an isolated pawn they can target.",
    "doubled": "You played {san}, which doubled your pawns.",
    "bishops": "You played {san}, giving up your bishop pair.",
    "kingshield": "You played {san}, a pawn move that loosened the cover in front of your king.",
    "passed": "You played {san}, which let them get a passed pawn.",
    "openfile": "You played {san}, which opened a file for their rook.",
    "activity": "You played {san}, a passive move.",
}
def tactics_strategy():
    tac = {k: {"missed": 0, "allowed": 0, "found": 0, "ex": {"missed": [], "allowed": [], "found": []}} for k in TH.TACTICS}
    strat = {k: {"n": 0, "swing": [], "ex": []} for k in TH.STRATEGY}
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
                # strategy: weaknesses your own move created, and how the eval moved over the next 6 plies
                if 10 <= i <= 70:
                    after = chess.Board(p["fen"])
                    later = P[min(i + 6, len(P) - 1)]["eval"]; base_ev = P[i - 1]["eval"]
                    sw = later - base_ev
                    def note(k):
                        strat[k]["n"] += 1; strat[k]["swing"].append(max(-800, min(800, sw)))
                        now_cost = (base_ev - p["eval"]) / 100  # eval lost by this very move
                        if len(strat[k]["ex"]) < 60 and p.get("best") and p.get("drop", 0) >= 5 and 0.4 <= now_cost <= 6:
                            strat[k]["ex"].append({**ex, "san": p["san"], "uci": p["uci"], "fen": prev, "best": p.get("best"),
                                                   "cost": round(now_cost, 1), "color": g["color"], "why": STRAT_WHY[k].format(san=p["san"])})
                    if TH.isolated(after, me) > TH.isolated(before, me): note("isolated")
                    if TH.doubled(after, me) > TH.doubled(before, me): note("doubled")
                    if len(before.pieces(chess.BISHOP, me)) == 2 and len(after.pieces(chess.BISHOP, me)) < 2 and len(after.pieces(chess.BISHOP, not me)) == 2: note("bishops")
                    if before.has_castling_rights(me) is False and TH.shield(after, me) < TH.shield(before, me) and chess.square_file(after.king(me)) in (0, 1, 2, 5, 6, 7): note("kingshield")
                    if TH.passed(after, not me) > TH.passed(before, not me): note("passed")
                    if TH.rook_on_open(before, not me) is False and TH.rook_on_open(after, not me): note("openfile")
            prev = p["fen"]
        # imbalances at move 20 and the result
        k = 39 if me == chess.WHITE else 40
        if len(P) > k:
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
                  "examples": {kk: sorted(v, key=lambda x: -x["end"])[:12] for kk, v in t["ex"].items()}})
    T.sort(key=lambda x: -(x["missed"] + x["allowed"]))
    S = []
    for k, (name, what, how) in TH.STRATEGY.items():
        st = strat[k]
        if st["n"] < 3: continue
        S.append({"id": k, "name": name, "what": what, "how": how, "created": st["n"],
                  "swing": round(sum(st["swing"]) / len(st["swing"])) if st["swing"] else None,
                  "examples": sorted(st["ex"], key=lambda x: -x["end"])[:12]})
    S.sort(key=lambda x: (x["swing"] if x["swing"] is not None else 0))
    labels = {"bishops_mine": "You had the bishop pair", "bishops_theirs": "They had the bishop pair", "iso_mine": "You had an isolated pawn",
              "passed_mine": "You had more passed pawns", "passed_theirs": "They had more passed pawns", "opposite_castling": "Kings on opposite wings"}
    imbalances = [{"id": k, "label": labels[k], "games": len(v), "score": round(100 * sum(v) / len(v))} for k, v in imb.items() if len(v) >= 5]
    return T, {"themes": S, "imbalances": imbalances, "note": "Swing = average change in evaluation over the next three moves, from your side, in pawns×100."}


# ---- game list for viewer ----
KEEP = ("san", "uci", "fen", "mine", "eval", "drop", "best", "tag", "clock", "why", "explain", "better")

def split_explain(parts):
    if not parts:
        return {"explain": None}
    if isinstance(parts, str):  # great/brilliant: a single sentence
        return {"explain": parts}
    better = [x for x in parts if x.startswith("Better was")]
    rest = [x for x in parts if not x.startswith("Better was")]
    out = {"explain": " ".join(rest) or None}
    if better:
        out["better"] = better[0]
    return out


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
def explain(plies, i):
    p = plies[i]
    tag = p.get("tag")
    if tag not in ("blunder", "mistake", "miss", "inaccuracy", "great", "brilliant"):
        return None
    before = chess.Board(plies[i - 1]["fen"] if i else chess.STARTING_FEN)
    after = chess.Board(p["fen"])
    me = before.turn
    who = "you" if p["mine"] else "they"
    try:
        played = before.parse_san(p["san"])
    except ValueError:
        return None
    moved = before.piece_at(played.from_square)
    if tag in ("brilliant", "great"):
        cap = before.piece_at(played.to_square)
        att = after.attackers(not me, played.to_square)
        if tag == "brilliant" and moved and att and not (cap and cap.piece_type >= moved.piece_type):
            return f"{p['san']} offers your {PNAME[moved.piece_type]}, and it still works. It's the only way to keep the advantage."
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
        parts.append(f"They had just slipped with {plies[i - 1]['san']}, and you didn't punish it.")
    if reply is not None:
        rsan = after.san(reply)
        target = after.piece_at(reply.to_square)
        b2 = after.copy(); b2.push(reply)
        if b2.is_checkmate():
            parts.append(f"This allows {rsan}, checkmate.")
        elif p.get("why") == "allowed mate":
            parts.append(f"This walks into a mating attack, starting with {rsan}.")
        elif p.get("why") == "fork":
            hit = [b2.piece_at(sq) for sq in b2.attacks(reply.to_square)
                   if b2.piece_at(sq) and b2.piece_at(sq).color == me and b2.piece_at(sq).piece_type != chess.PAWN]
            names = sorted({PNAME[x.piece_type] for x in hit}, key=lambda n: ["king", "queen", "rook", "bishop", "knight"].index(n))[:2]
            parts.append(f"After this, {rsan} forks your {' and '.join(names)}." if len(names) == 2 else f"After this, {rsan} hits two of your pieces at once.")
        elif target is not None and target.color == me and target.piece_type != chess.PAWN and not is_trade(before, played, after, reply) \
                and (not b2.attackers(me, reply.to_square) or VAL[b2.piece_at(reply.to_square).piece_type] < VAL[target.piece_type]):
            parts.append(f"After this, {rsan} wins your {PNAME[target.piece_type]} on {chess.square_name(reply.to_square)}.")
        elif p.get("why") in ("threw a winning position", "let a won game slip"):
            parts.append(f"You were clearly winning here, and this lets them back in with {rsan}.")
        else:
            tgt2 = after.piece_at(reply.to_square)
            hits = [b2.piece_at(sq) for sq in b2.attacks(reply.to_square) if b2.piece_at(sq) and b2.piece_at(sq).color == me and b2.piece_at(sq).piece_type != chess.PAWN]
            if b2.is_check():
                parts.append(f"This lets them play {rsan} with check.")
            elif hits:
                top = max(hits, key=lambda x: VAL[x.piece_type])
                parts.append(f"This lets them play {rsan}, hitting your {PNAME[top.piece_type]}.")
            else:
                parts.append(f"This lets them improve with {rsan}.")
    if p["best"]:
        try:
            bm = before.parse_san(p["best"])
            tgt = before.piece_at(bm.to_square)
            b3 = before.copy(); b3.push(bm)
            if b3.is_checkmate():
                parts.append(f"{p['best']} was checkmate.")
            elif tgt is not None and tgt.piece_type != chess.PAWN:
                mover = before.piece_at(bm.from_square)
                recapture = i > 0 and plies[i - 1]["uci"][2:4] == chess.square_name(bm.to_square)
                safe = not b3.attackers(not me, bm.to_square) or VAL[mover.piece_type] < VAL[tgt.piece_type]
                verb = "taking back" if recapture else ("winning" if safe else "taking")
                parts.append(f"Better was {p['best']}, {verb} their {PNAME[tgt.piece_type]}.")
            elif b3.is_check():
                parts.append(f"Better was {p['best']}, a strong check.")
            else:
                parts.append(f"Better was {p['best']}.")
        except ValueError:
            pass
    return parts or None

# games index (small) + one file per game, fetched only when opened
shutil.rmtree(f"{OUT}/g", ignore_errors=True)
os.makedirs(f"{OUT}/g", exist_ok=True)
games = []
for u, r in R.items():
    g = meta[u]
    gid = u.rsplit("/", 1)[-1]
    note = notes.get("games", {}).get(u)
    games.append({"id": gid, **{k: g[k] for k in ("url", "end", "tc", "time_control", "color", "outcome", "how", "rating", "opp", "opp_rating", "opening", "moves")},
                  "acc": r["accuracy"]["me"], "noted": bool(note), "reviewed": True})
    json.dump({"acc": r["accuracy"], "counts": r["counts"], "note": note,
               "plies": [{**{k: p.get(k) for k in KEEP if k not in ("explain", "better")}, **split_explain(explain(r["plies"], j) if p["mine"] else None),
                          **({"rooksac": True} if rook_sac(r["plies"], j) else {})}
                         for j, p in enumerate(r["plies"])]},
              open(f"{OUT}/g/{gid}.json", "w"), separators=(",", ":"))
# every other game too, so the list matches Chess.com; marked as not analysed yet
for g in G:
    if g["url"] not in R and g["tc"] in ("rapid", "blitz", "bullet", "daily"):
        games.append({"id": g["url"].rsplit("/", 1)[-1], **{k: g[k] for k in ("url", "end", "tc", "time_control", "color", "outcome", "how", "rating", "opp", "opp_rating", "opening", "moves")},
                      "acc": None, "noted": False, "reviewed": False})
games.sort(key=lambda g: -g["end"])

payload = {"generated": d["generated"], "stats": {k: v for k, v in d["stats"].items() if k in ("chess_rapid", "chess_blitz", "chess_bullet", "tactics")},
           "series": series, "monthly": monthly, "dev": dev, "recent": recent, "engine": eng, "games": games, "notes": notes}
payload["notes"] = {k: v for k, v in notes.items() if k != "games"}
payload["rules"] = rules()
payload["formats"] = [tc for tc in TCS if eng.get(tc)]
payload["player"] = {"name": USER, "display": notes.get("display", LOCAL.get("owner_display", USER) if USER == OWNER else USER)}
payload["learn"] = learn_summary
# coach characters, rules heading and easter egg come from a private coaches.json (not in the public repo)
_cc = json.load(open("coaches.json")) if os.path.exists("coaches.json") else {}
payload["coaches"] = _cc.get("coaches", [{"id": "coach", "name": "Coach", "avatar": None, "role": "coach"}])
payload["rules_title"] = _cc.get("rules_title", "Book rules")
payload["easter"] = _cc.get("easter")
payload["credits_extra"] = _cc.get("credits_extra", "")
payload["coach"] = notes.get("coach", payload["coaches"][0]["id"])
_fam = C.Counter((g["family"], g["color"]) for g in G if g["end"] >= d["generated"] - 180 * 86400)
payload["profile"] = {**d.get("profile", {}), "analysed": len(R), "games": len(G),
                      "openings": [{"name": f, "color": c, "games": n} for (f, c), n in _fam.most_common(3)],
                      "peaks": {tc[6:]: {"now": v.get("last", {}).get("rating"), "best": v.get("best", {}).get("rating")}
                                for tc, v in d["stats"].items() if tc in ("chess_rapid", "chess_blitz", "chess_bullet")},
                      "puzzle_peak": d["stats"].get("tactics", {}).get("highest", {}).get("rating")}  # avatar shown next to coach notes
payload["highlights"] = highlights()
payload["openings"] = openings()
payload["goals"] = goals()
payload["modes"] = modes()
payload["feedback"] = feedback()
payload["tactics"], payload["strategy"] = tactics_strategy()
json.dump(payload, open(f"{OUT}/summary.json", "w"), separators=(",", ":"))
json.dump(puzzles, open(f"{OUT}/puzzles.json", "w"), separators=(",", ":"))
shutil.copy("template.html", f"{OUT}/index.html")
if os.path.exists("login.html"):
    shutil.copy("login.html", f"{OUT}/login.html")
if USER == OWNER and os.path.exists("start.html"):  # public start page + kit download
    os.makedirs("site/start", exist_ok=True)
    # contact address for the public legal pages lives in contact.txt (one line); placeholder until it exists
    contact = open("contact.txt").read().strip() if os.path.exists("contact.txt") else ""
    def fill(src, dst):
        html = open(src).read()
        rep = f'<a href="mailto:{contact}">{contact}</a>' if contact else "the person who invited you to Tempo"
        # the start page is public: use its own copy of the pieces instead of the logged-in /pieces/
        open(dst, "w").write(html.replace("CONTACT_EMAIL", rep).replace("../pieces/", "pieces/"))
    fill("start.html", "site/start/index.html")
    shutil.copytree("static/pieces/staunty", "site/start/pieces/staunty", dirs_exist_ok=True)
    for page in ("privacy", "terms", "about"):
        if os.path.exists(f"{page}.html"):
            fill(f"{page}.html", f"site/start/{page}.html")
    if os.path.exists("dist/tempo-kit.zip"):
        shutil.copy("dist/tempo-kit.zip", "site/start/tempo-kit.zip")
if os.path.isdir("static"):  # PWA manifest/icons + piece sets
    shutil.copytree("static", OUT, dirs_exist_ok=True)
print(f"{OUT}/summary.json", round(os.path.getsize(f"{OUT}/summary.json") / 1e3), "KB,", len(games), "games,", len(puzzles), "puzzles")
