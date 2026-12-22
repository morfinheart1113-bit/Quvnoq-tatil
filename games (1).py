"""
O'yin mantiqlari: shaxmat (python-chess) va rus shashkasi (8x8).
O'yinchi doim oq donalar bilan boshlaydi, kompyuter qora donalar bilan o'ynaydi.
Har bir o'yin holati (state) oddiy JSON-ga mos lug'at.
"""
import random

import chess

FILES = "abcdefgh"
MATE = 100000


def sq_name(f: int, r: int) -> str:
    return FILES[f] + str(r + 1)


def sq_parse(s: str):
    return FILES.index(s[0]), int(s[1]) - 1


# =============================================================== SHAXMAT
PIECE_VAL = {chess.PAWN: 100, chess.KNIGHT: 320, chess.BISHOP: 330,
             chess.ROOK: 500, chess.QUEEN: 900, chess.KING: 0}


def chess_eval(board: chess.Board) -> int:
    """Baho yurish navbati egasi nuqtai nazaridan."""
    score = 0
    for sq, p in board.piece_map().items():
        v = PIECE_VAL[p.piece_type]
        f, r = chess.square_file(sq), chess.square_rank(sq)
        center = 3.5 - max(abs(f - 3.5), abs(r - 3.5))
        if p.piece_type in (chess.KNIGHT, chess.BISHOP):
            v += int(center * 8)
        elif p.piece_type == chess.PAWN:
            adv = r if p.color == chess.WHITE else 7 - r
            v += adv * 6 + int(center * 3)
        score += v if p.color == chess.WHITE else -v
    return score if board.turn == chess.WHITE else -score


def chess_search(board: chess.Board, depth: int, alpha: int, beta: int) -> int:
    if board.is_checkmate():
        return -MATE - depth
    if board.is_stalemate() or board.is_insufficient_material():
        return 0
    if depth <= 0:
        return chess_eval(board)
    best = -10 ** 9
    for m in sorted(board.legal_moves, key=lambda x: not board.is_capture(x)):
        board.push(m)
        sc = -chess_search(board, depth - 1, -beta, -alpha)
        board.pop()
        if sc > best:
            best = sc
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break
    return best


# daraja -> (qidiruv chuqurligi, tasodifiy xato kattaligi)
CHESS_LEVELS = {1: (1, 140), 2: (2, 25), 3: (3, 0)}


class ChessGame:
    @staticmethod
    def new_state():
        return {"moves": [], "last": []}

    @staticmethod
    def _board(state) -> chess.Board:
        b = chess.Board()
        for u in state["moves"]:
            b.push_uci(u)
        return b

    @staticmethod
    def turn(state) -> str:
        return "w" if ChessGame._board(state).turn == chess.WHITE else "b"

    @staticmethod
    def legal_paths_color(state, color):
        b = ChessGame._board(state)
        want = chess.WHITE if color == "w" else chess.BLACK
        if b.turn != want or b.outcome(claim_draw=True):
            return []
        paths = []
        for m in b.legal_moves:
            if m.promotion and m.promotion != chess.QUEEN:
                continue
            paths.append([chess.square_name(m.from_square), chess.square_name(m.to_square)])
        return paths

    @staticmethod
    def legal_paths(state):
        return ChessGame.legal_paths_color(state, "w")

    @staticmethod
    def view(state):
        b = ChessGame._board(state)
        return {
            "board": {chess.square_name(sq): p.symbol() for sq, p in b.piece_map().items()},
            "check": b.is_check(),
            "last": state.get("last", []),
        }

    @staticmethod
    def apply_move(state, path, color) -> bool:
        if path not in ChessGame.legal_paths_color(state, color):
            return False
        b = ChessGame._board(state)
        move = chess.Move.from_uci(path[0] + path[1])
        piece = b.piece_at(move.from_square)
        if (piece and piece.piece_type == chess.PAWN
                and chess.square_rank(move.to_square) in (0, 7)):
            move = chess.Move.from_uci(path[0] + path[1] + "q")
        if move not in b.legal_moves:
            return False
        state["moves"].append(move.uci())
        state["last"] = list(path)
        return True

    @staticmethod
    def apply_player(state, path) -> bool:
        return ChessGame.apply_move(state, path, "w")

    @staticmethod
    def computer_move(state, level: int):
        b = ChessGame._board(state)
        if b.outcome(claim_draw=True):
            return
        depth, noise = CHESS_LEVELS.get(level, CHESS_LEVELS[2])
        best, best_sc = None, -10 ** 9
        for m in b.legal_moves:
            b.push(m)
            sc = -chess_search(b, depth - 1, -10 ** 9, 10 ** 9)
            b.pop()
            if noise:
                sc += random.randint(-noise, noise)
            if sc > best_sc:
                best, best_sc = m, sc
        state["moves"].append(best.uci())
        state["last"] = [chess.square_name(best.from_square), chess.square_name(best.to_square)]

    @staticmethod
    def result_abs(state):
        """'w' / 'b' / 'draw' / None (mutlaq: kim yutdi)."""
        o = ChessGame._board(state).outcome(claim_draw=True)
        if not o:
            return None
        if o.winner is None:
            return "draw"
        return "w" if o.winner == chess.WHITE else "b"

    @staticmethod
    def outcome(state):
        """Kompyuterga qarshi o'yin: o'yinchi (oq) nuqtai nazaridan."""
        r = ChessGame.result_abs(state)
        return None if r is None else {"draw": "draw", "w": "win", "b": "loss"}[r]


# ================================================================ SHASHKA
DIRS = ((1, 1), (1, -1), (-1, 1), (-1, -1))


def inb(f, r):
    return 0 <= f < 8 and 0 <= r < 8


def ck_initial():
    b = {}
    for r in range(8):
        for f in range(8):
            if (f + r) % 2 == 0:
                if r <= 2:
                    b[(f, r)] = "w"
                elif r >= 5:
                    b[(f, r)] = "b"
    return b


def ck_captures(board, start, color):
    """start dagi dona uchun barcha to'liq urish ketma-ketliklari: [(yo'l, urilganlar)]."""
    b = dict(board)
    piece = b.pop(start)

    def ext(pos, king, caps, path):
        res = []
        f, r = pos
        for df, dr in DIRS:
            if not king:
                mf, mr, lf, lr = f + df, r + dr, f + 2 * df, r + 2 * dr
                if (inb(lf, lr) and (mf, mr) in b and (mf, mr) not in caps
                        and b[(mf, mr)].lower() != color and (lf, lr) not in b):
                    nk = (lr == 7) if color == "w" else (lr == 0)
                    npath = path + [(lf, lr)]
                    ncaps = caps + [(mf, mr)]
                    sub = ext((lf, lr), nk, ncaps, npath)
                    res.extend(sub if sub else [(npath, ncaps)])
            else:
                cf, cr = f + df, r + dr
                while inb(cf, cr) and (cf, cr) not in b:
                    cf += df
                    cr += dr
                if not inb(cf, cr) or (cf, cr) in caps or b[(cf, cr)].lower() == color:
                    continue
                lands = []
                lf, lr = cf + df, cr + dr
                while inb(lf, lr) and (lf, lr) not in b:
                    lands.append((lf, lr))
                    lf += df
                    lr += dr
                if not lands:
                    continue
                ncaps = caps + [(cf, cr)]
                subs = [(l, ext(l, True, ncaps, path + [l])) for l in lands]
                cont = [s for _, s in subs if s]
                if cont:
                    for s in cont:
                        res.extend(s)
                else:
                    for l, _ in subs:
                        res.append((path + [l], ncaps))
        return res

    return ext(start, piece.isupper(), [], [start])


def ck_simple(board, start, color):
    piece = board[start]
    f, r = start
    res = []
    if piece.isupper():
        for df, dr in DIRS:
            nf, nr = f + df, r + dr
            while inb(nf, nr) and (nf, nr) not in board:
                res.append(([start, (nf, nr)], []))
                nf += df
                nr += dr
    else:
        dr = 1 if color == "w" else -1
        for df in (1, -1):
            nf, nr = f + df, r + dr
            if inb(nf, nr) and (nf, nr) not in board:
                res.append(([start, (nf, nr)], []))
    return res


def ck_legal(board, color):
    caps = []
    for pos, p in board.items():
        if p.lower() == color:
            caps.extend(ck_captures(board, pos, color))
    if caps:
        return caps
    moves = []
    for pos, p in board.items():
        if p.lower() == color:
            moves.extend(ck_simple(board, pos, color))
    return moves


def ck_apply(board, move):
    path, caps = move
    nb = dict(board)
    piece = nb.pop(path[0])
    for c in caps:
        nb.pop(c, None)
    color = piece.lower()
    last_rank = 7 if color == "w" else 0
    if piece.islower() and any(p[1] == last_rank for p in path):
        piece = piece.upper()
    nb[path[-1]] = piece
    return nb


def ck_eval(board, color):
    s = 0
    for (f, r), p in board.items():
        if p.isupper():
            v = 280
        else:
            adv = r if p == "w" else 7 - r
            v = 100 + adv * 6
            if f in (0, 7):
                v += 3
        s += v if p.lower() == "w" else -v
    return s if color == "w" else -s


def ck_search(board, color, depth, alpha, beta):
    moves = ck_legal(board, color)
    if not moves:
        return -50000 - depth
    if depth <= 0 and (not moves[0][1] or depth < -3):
        return ck_eval(board, color)
    opp = "b" if color == "w" else "w"
    best = -10 ** 9
    for mv in moves:
        sc = -ck_search(ck_apply(board, mv), opp, depth - 1, -beta, -alpha)
        if sc > best:
            best = sc
        if best > alpha:
            alpha = best
        if alpha >= beta:
            break
    return best


CK_LEVELS = {1: (1, 70), 2: (3, 8), 3: (4, 0)}


def ck_pack(board, turn, quiet, last):
    return {"b": {sq_name(f, r): p for (f, r), p in board.items()},
            "turn": turn, "quiet": quiet, "last": last}


def ck_unpack(state):
    return {sq_parse(s): p for s, p in state["b"].items()}


class CheckersGame:
    @staticmethod
    def new_state():
        return ck_pack(ck_initial(), "w", 0, [])

    @staticmethod
    def turn(state) -> str:
        return state["turn"]

    @staticmethod
    def _moves_for(state, color):
        return ck_legal(ck_unpack(state), color)

    @staticmethod
    def legal_paths_color(state, color):
        if state["turn"] != color or CheckersGame.result_abs(state):
            return []
        return [[sq_name(*p) for p in path] for path, _ in CheckersGame._moves_for(state, color)]

    @staticmethod
    def legal_paths(state):
        return CheckersGame.legal_paths_color(state, "w")

    @staticmethod
    def view(state):
        return {"board": dict(state["b"]), "check": False, "last": state.get("last", [])}

    @staticmethod
    def _play(state, move):
        board = ck_unpack(state)
        mover = state["turn"]
        piece = board[move[0][0]]
        quiet = 0 if (move[1] or piece.islower()) else state["quiet"] + 1
        nb = ck_apply(board, move)
        state.update(ck_pack(nb, "b" if mover == "w" else "w", quiet,
                             [sq_name(*p) for p in move[0]]))

    @staticmethod
    def apply_move(state, path, color) -> bool:
        if state["turn"] != color or CheckersGame.result_abs(state):
            return False
        want = [sq_parse(s) for s in path]
        for mv in CheckersGame._moves_for(state, color):
            if mv[0] == want:
                CheckersGame._play(state, mv)
                return True
        return False

    @staticmethod
    def apply_player(state, path) -> bool:
        return CheckersGame.apply_move(state, path, "w")

    @staticmethod
    def computer_move(state, level: int):
        if state["turn"] != "b" or CheckersGame.result_abs(state):
            return
        depth, noise = CK_LEVELS.get(level, CK_LEVELS[2])
        board = ck_unpack(state)
        moves = ck_legal(board, "b")
        best, best_sc = None, -10 ** 9
        for mv in moves:
            sc = -ck_search(ck_apply(board, mv), "w", depth - 1, -10 ** 9, 10 ** 9)
            if noise:
                sc += random.randint(-noise, noise)
            if sc > best_sc:
                best, best_sc = mv, sc
        CheckersGame._play(state, best)

    @staticmethod
    def result_abs(state):
        if state["quiet"] >= 40:
            return "draw"
        if not ck_legal(ck_unpack(state), state["turn"]):
            return "b" if state["turn"] == "w" else "w"
        return None

    @staticmethod
    def outcome(state):
        r = CheckersGame.result_abs(state)
        return None if r is None else {"draw": "draw", "w": "win", "b": "loss"}[r]


GAMES = {"chess": ChessGame, "checkers": CheckersGame}
