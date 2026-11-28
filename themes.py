"""Tactic motifs and strategic features found in a player’s own games (used by build.py)."""
import chess

VAL = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 100}
NAME = {chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop", chess.ROOK: "rook", chess.QUEEN: "queen", chess.KING: "king"}

# ---------------- tactics ----------------
TACTICS = {
    "mate": ("Mating attack", "A forced checkmate or mating net.",
             "Look at every check first, especially with queen and rook near the enemy king."),
    "backrank": ("Back-rank mate", "The king is trapped on its first rank by its own pawns.",
                 "Give your king an escape square (h3/h6) once the rooks start moving; look for back-rank checks against theirs."),
    "fork": ("Fork", "One piece attacks two targets at once.",
             "Knights and queens fork best. Before every move, check which squares their knight can reach next."),
    "pin": ("Pin", "A piece can’t move without exposing something more valuable behind it.",
            "Pile up on the pinned piece; when you are pinned, break it early with a pawn push (h3/h6) or by moving the king."),
    "skewer": ("Skewer", "A big piece is attacked and has to move, exposing the piece behind it.",
               "Watch your king and queen on the same line as a rook or bishop of theirs."),
    "discovered": ("Discovered attack", "Moving one piece unmasks an attack by another.",
                   "When your pieces line up behind each other, ask what moving the front one would reveal."),
    "defender": ("Removing the defender", "Capture or chase away the piece that guards something.",
                 "List what each enemy piece is defending; that piece is often the real target."),
    "free": ("Hanging pieces", "A piece or pawn is simply left unprotected.",
             "Before you move: what did their last move leave unprotected, and is my move leaving anything loose?"),
    "promotion": ("Promotion", "A pawn running through to queen.",
                  "Passed pawns must be pushed (yours) or blockaded (theirs); count the race before trading pieces."),
    "check": ("Forcing check", "A check that gains time or wins something after the king moves.",
              "Checks come first in your scan: every check, every capture, every threat."),
}

def _lines(b, frm, me):
    """(front, behind) pairs for the slider on `frm`: an enemy piece it attacks directly, and the first piece
    beyond it in the same direction (empty squares in between) when that one is an enemy piece too."""
    out = []
    for t in b.attacks(frm):
        tp = b.piece_at(t)
        if not tp or tp.color == me:
            continue
        beyond = [s for s in chess.SquareSet(chess.ray(frm, t)) if t in chess.SquareSet(chess.between(frm, s))]
        for s in sorted(beyond, key=lambda s: chess.square_distance(t, s)):
            q = b.piece_at(s)
            if q is None:
                continue
            if q.color != me and not (chess.SquareSet(chess.between(t, s)) & b.occupied):
                out.append((t, s))
            break
    return out

def _pins(b, me):
    """Every (front, behind) line our sliders already had before the move."""
    out = set()
    for sq in b.pieces(chess.BISHOP, me) | b.pieces(chess.ROOK, me) | b.pieces(chess.QUEEN, me):
        out.update(_lines(b, sq, me))
    return out

def _safe(after, sq, me):
    """The piece that just moved to `sq` can stay there: they have no legal capture of it (pins and checks
    respected), or it is defended and every piece that could take it is worth more than it is."""
    takers = [m for m in after.legal_moves if m.to_square == sq]
    if not takers:
        return True
    if not after.attackers(me, sq):
        return False
    v = VAL[after.piece_at(sq).piece_type]
    return all(VAL[after.piece_at(m.from_square).piece_type] > v for m in takers)

def _winnable(after, sq, me, attacker_val, ignore=None):
    """An attacked enemy piece that really is a target: the king, something worth more than the attacker,
    or a piece nothing of theirs defends (`ignore`: a defender that is about to move away)."""
    tp = after.piece_at(sq)
    if tp.piece_type == chess.KING or VAL[tp.piece_type] > attacker_val:
        return True
    return not [d for d in after.attackers(not me, sq) if d != ignore]

def classify_tactic(board, move):
    """Name the motif of `move` played in `board` (the side to move is the attacker). In order: mate, promotion,
    fork, free piece, discovered attack, pin, skewer, removing the defender, forcing check."""
    if move is None or move not in board.legal_moves:
        return None
    me = board.turn
    piece = board.piece_at(move.from_square)
    captured = board.piece_at(move.to_square)
    after = board.copy(); after.push(move)
    if after.is_checkmate():
        k = after.king(not me)
        if k is not None and chess.square_rank(k) in (0, 7) and piece.piece_type in (chess.ROOK, chess.QUEEN):
            return "backrank"
        return "mate"
    if move.promotion or (piece.piece_type == chess.PAWN and chess.square_rank(move.to_square) in (1, 6)):
        return "promotion"
    mv_val = VAL[after.piece_at(move.to_square).piece_type]
    safe = _safe(after, move.to_square, me)
    # fork: the moved piece can stay where it is and hits two real targets (king, a bigger piece, or an undefended
    # piece). Two defended knights attacked by a queen are not a fork.
    if safe:
        hit = [t for t in after.attacks(move.to_square)
               if after.piece_at(t) and after.piece_at(t).color != me and after.piece_at(t).piece_type != chess.PAWN]
        if len([t for t in hit if _winnable(after, t, me, mv_val)]) >= 2:
            return "fork"
    # free piece: what is taken was not defended at all (before any cleverer name for the same capture)
    if captured and not board.attackers(not me, move.to_square):
        return "free"
    # discovered: another of our sliders now attacks something it didn't before
    for sq in after.pieces(chess.BISHOP, me) | after.pieces(chess.ROOK, me) | after.pieces(chess.QUEEN, me):
        if sq == move.to_square:
            continue
        new = set(after.attacks(sq)) - set(board.attacks(sq))
        for t in new:
            tp = after.piece_at(t)
            if tp and tp.color != me and (tp.piece_type == chess.KING or VAL[tp.piece_type] >= 5):
                return "discovered"
    # pin / skewer: the moved slider (safe on its square) hits an enemy piece with another enemy piece right behind it
    if piece.piece_type in (chess.BISHOP, chess.ROOK, chess.QUEEN) and safe:
        old_pins = _pins(board, me)
        for t, behind in _lines(after, move.to_square, me):
            tp, bp = after.piece_at(t), after.piece_at(behind)
            # pin: a PIECE (not a pawn) that can't move without exposing the king, the queen or a bigger piece; must be new
            if tp.piece_type not in (chess.KING, chess.PAWN) and (bp.piece_type == chess.KING or VAL[bp.piece_type] > VAL[tp.piece_type]) \
                    and (t, behind) not in old_pins and not (bp.piece_type == chess.KING and board.is_pinned(not me, t)):
                return "pin"
            # skewer: the big piece in front must move and gives up the one behind, which must really be winnable
            # (undefended once the front piece has gone, or worth more than our slider)
            if (tp.piece_type == chess.KING or (VAL[tp.piece_type] >= 5 and VAL[tp.piece_type] > VAL[piece.piece_type])) \
                    and VAL[bp.piece_type] < VAL[tp.piece_type] \
                    and _winnable(after, behind, me, 99 if bp.piece_type == chess.PAWN else mv_val, None if tp.piece_type == chess.KING else t):
                return "skewer"
    if captured:
        # removing the defender: something of theirs becomes undefended after this capture
        for sq in chess.SQUARES:
            tp = after.piece_at(sq)
            if tp and tp.color != me and tp.piece_type != chess.KING and VAL[tp.piece_type] >= 3:
                if board.attackers(not me, sq) and not after.attackers(not me, sq) and after.attackers(me, sq):
                    return "defender"
        if VAL[captured.piece_type] > VAL[piece.piece_type]:
            return "free"
    if after.is_check():
        return "check"
    return None

# ---------------- strategy ----------------
STRATEGY = {
    "isolated": ("Isolated pawn", "A pawn with no friendly pawns on the files next to it.",
                 "Owning one: keep pieces on, use the open files and attack. Facing one: blockade the square in front, trade pieces, win it in the endgame."),
    "doubled": ("Doubled pawns", "Two of your pawns on the same file.",
                "Fine if they open a file for your rook; bad in endgames. Don’t take back towards the edge without a reason."),
    "bishops": ("Bishop pair", "Keeping both bishops while the opponent has traded one.",
                "Open the position (pawn breaks) and avoid trading one of them for a knight early."),
    "kingshield": ("King safety", "Pawn moves in front of your castled king.",
                   "Every pawn push in front of your king is a weakness; only do it with a concrete reason."),
    "passed": ("Passed pawns", "A pawn with no enemy pawns ahead of it on its own or neighbouring files.",
               "Yours: push it with pieces behind. Theirs: blockade it with a knight, then trade down only if you can stop it."),
    "activity": ("Piece activity", "How many moves your pieces have compared with theirs.",
                 "When your pieces are passive, improve the worst one first instead of starting an attack."),
    "openfile": ("Open files", "Files with no pawns, where rooks become strong.",
                 "Put a rook on the open file before your opponent does; double rooks when you can."),
}

def pawn_files(b, color):
    return [chess.square_file(s) for s in b.pieces(chess.PAWN, color)]

def isolated(b, color):
    fs = pawn_files(b, color)
    return sum(1 for f in fs if (f - 1) not in fs and (f + 1) not in fs)

def doubled(b, color):
    fs = pawn_files(b, color)
    return sum(fs.count(f) - 1 for f in set(fs))

def passed(b, color):
    n = 0
    for s in b.pieces(chess.PAWN, color):
        f, r = chess.square_file(s), chess.square_rank(s)
        ahead = range(r + 1, 8) if color == chess.WHITE else range(0, r)
        if not any(b.piece_at(chess.square(ff, rr)) == chess.Piece(chess.PAWN, not color)
                   for ff in (f - 1, f, f + 1) if 0 <= ff < 8 for rr in ahead):
            n += 1
    return n

def shield(b, color):
    k = b.king(color)
    if k is None: return 0
    kf, kr = chess.square_file(k), chess.square_rank(k)
    step = 1 if color == chess.WHITE else -1
    return sum(1 for f in (kf - 1, kf, kf + 1) if 0 <= f < 8 for d in (1, 2)
               if 0 <= kr + step * d < 8 and b.piece_at(chess.square(f, kr + step * d)) == chess.Piece(chess.PAWN, color))

def mobility(b, color):
    bb = b.copy(); bb.turn = color
    try: return bb.legal_moves.count()
    except Exception: return 0

def rook_on_open(b, color):
    occ = [chess.square_file(s) for s in b.pieces(chess.PAWN, chess.WHITE) | b.pieces(chess.PAWN, chess.BLACK)]
    return any(chess.square_file(s) not in occ for s in b.pieces(chess.ROOK, color))
