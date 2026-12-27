"""
Zakovat: Telegram Mini App + bot (aiogram 3 + aiohttp).
Bitta jarayonda ikkalasi ishlaydi: veb-ilova (index.html + /api) va Telegram bot.
"""
import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import random
import re
import sqlite3
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, Router
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command, CommandObject, CommandStart
import games as game_logic
import geo
import oyin
from aiogram.types import (
    BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    MenuButtonWebApp, Message, WebAppInfo,
)

load_dotenv()

# ----------------------------------------------------------------- SOZLAMALAR
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
START_DATE = date.fromisoformat(os.environ["START_DATE"])   # 1-kun sanasi
CSV_PATH = os.getenv("CSV_PATH", "zakovat_savollar_10kun.csv")
DB_PATH = os.getenv("DB_PATH", "zakovat.db")
PORT = int(os.getenv("PORT", "8080"))
WEBAPP_URL = os.getenv("WEBAPP_URL") or (
    f"https://{os.environ['RAILWAY_PUBLIC_DOMAIN']}" if os.getenv("RAILWAY_PUBLIC_DOMAIN") else "")
TZ = ZoneInfo("Asia/Tashkent")

COIN_CORRECT = 1      # har bir to'g'ri javob
COIN_STREAK = 2       # ketma-ket kunlar uchun kunlik bonus (2-kundan boshlab)
COIN_REFERRAL = 5     # do'st taklif qilgani uchun
COIN_GAME_WIN = 1     # shaxmat/shashkada har bir g'alaba uchun
COIN_CROSSWORD = 1    # yechilgan krossvord uchun
CW_MAX_HINTS = 3      # har bir krossvordda harf ochish soni
COIN_MANTIQ = 2       # mantiqiy savolga har bir to'g'ri javob uchun
MQ_PER_DAY = 10       # kuniga nechta mantiqiy savol
MQ_PATH = Path(os.getenv("MQ_PATH") or Path(__file__).with_name("mantiq.json"))
CW_PATH = Path(os.getenv("CW_PATH") or Path(__file__).with_name("crosswords.json"))
COIN_GEO = 1          # poytaxtni to'g'ri topgani uchun
GEO_DAILY_LIMIT = 10  # bir kunda shu o'yindan ko'pi bilan shuncha tanga
TOP_PAGE = 20
INDEX_HTML = Path(__file__).with_name("index.html")
WORLD_JSON = Path(__file__).with_name("world.json")   # globus xaritasi

logging.basicConfig(level=logging.INFO)
router = Router()
BOT_USERNAME = ""


# ------------------------------------------------------------------ SAVOLLAR
def load_questions():
    qs = {}
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            qs[int(r["raqam"])] = {
                "day": int(r["kun"]),
                "text": r["savol"].strip(),
                "answer": r["javob"].strip(),
                "key": r["kalit"].strip(),
                "note": (r.get("izoh") or "").strip(),
            }
    return qs


QUESTIONS = load_questions()
DAYS: dict[int, list[int]] = {}
for _qid, _q in sorted(QUESTIONS.items()):
    DAYS.setdefault(_q["day"], []).append(_qid)
TOTAL_DAYS = max(DAYS)


# --------------------------------------------------------- JAVOBNI TEKSHIRISH
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    for ch in "ʻʼ‘’`´'ʹ′":
        s = s.replace(ch, "")
    s = re.sub(r"[-–—_]", " ", s)
    s = re.sub(r"[^\w\s+]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def lev1(a: str, b: str) -> int:
    if abs(len(a) - len(b)) > 1:
        return 2
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def part_ok(part: str, ans: str, words: list[str]) -> bool:
    exact = part.startswith("=")
    p = norm(part.lstrip("="))
    if not p:
        return False
    if exact:
        return f" {p} " in f" {ans} "
    if re.search(r"(?<!\w)" + re.escape(p), ans):
        return True
    if " " not in p and len(p) >= 5:
        for w in words:
            if lev1(w, p) <= 1 or lev1(w[: len(p)], p) <= 1:
                return True
    return False


def is_correct(user_answer: str, key: str) -> bool:
    if len(user_answer) > 300:
        return False
    a = norm(user_answer)
    if not a:
        return False
    words = a.split()
    for alt in key.split("|"):
        parts = [x.strip() for x in alt.split("&") if x.strip()]
        if parts and all(part_ok(p, a, words) for p in parts):
            return True
    return False


# ---------------------------------------------------------------- BAZA
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
    user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, school INTEGER,
    grade TEXT, referrer_id INTEGER, active_qid INTEGER,
    registered INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS answers(
    user_id INTEGER, qid INTEGER, day INTEGER, correct INTEGER, answer TEXT, ts TEXT,
    PRIMARY KEY(user_id, qid));
CREATE TABLE IF NOT EXISTS ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER,
    reason TEXT, day INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS referrals(invitee_id INTEGER PRIMARY KEY, inviter_id INTEGER);
CREATE TABLE IF NOT EXISTS daily_done(user_id INTEGER, day INTEGER, PRIMARY KEY(user_id, day));
CREATE TABLE IF NOT EXISTS games(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, kind TEXT, level INTEGER,
    state TEXT, status TEXT, coin_awarded INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS idx_games_user ON games(user_id, kind, status);
CREATE TABLE IF NOT EXISTS pvp_games(
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, white_id INTEGER, black_id INTEGER,
    state TEXT, status TEXT, winner TEXT, reason TEXT, plies INTEGER DEFAULT 0,
    coin_awarded INTEGER DEFAULT 0, created_ts REAL, last_move_ts REAL,
    created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS idx_pvp_status ON pvp_games(status, white_id, black_id);
CREATE TABLE IF NOT EXISTS geo_answers(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, code TEXT, correct INTEGER, ts TEXT);
CREATE INDEX IF NOT EXISTS idx_geo_user ON geo_answers(user_id, ts);
CREATE TABLE IF NOT EXISTS geo_current(user_id INTEGER PRIMARY KEY, code TEXT, options TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS gift_opens(
    user_id INTEGER, day TEXT, box INTEGER, prize INTEGER, layout TEXT, ts TEXT,
    PRIMARY KEY(user_id, day));
CREATE TABLE IF NOT EXISTS mq_answers(
    user_id INTEGER, qid INTEGER, day INTEGER, choice INTEGER, correct INTEGER, ts TEXT,
    PRIMARY KEY(user_id, qid));
CREATE TABLE IF NOT EXISTS cw_progress(
    user_id INTEGER, cw_id INTEGER, letters TEXT DEFAULT '{}', hints INTEGER DEFAULT 0,
    solved INTEGER DEFAULT 0, coin_awarded INTEGER DEFAULT 0, updated_at TEXT,
    PRIMARY KEY(user_id, cw_id));
""")
db.commit()


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def today_day() -> int:
    return (datetime.now(TZ).date() - START_DATE).days + 1


def get_user(uid):
    return db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()


def ensure_user(uid, username=None, ref=None):
    if not get_user(uid):
        if ref and (ref == uid or not get_user(ref)):
            ref = None
        db.execute(
            "INSERT INTO users(user_id, username, referrer_id, created_at) VALUES(?,?,?,?)",
            (uid, username, ref, now_iso()))
        db.commit()


def add_coins(uid, amount, reason, day=None):
    db.execute("INSERT INTO ledger(user_id, amount, reason, day, ts) VALUES(?,?,?,?,?)",
               (uid, amount, reason, day, now_iso()))
    db.commit()


def total_coins(uid) -> int:
    return db.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=?",
                      (uid,)).fetchone()[0]


def leaderboard():
    # Ochkolar teng bo'lsa, ularni oldinroq to'plagan o'quvchi yuqoriroq turadi
    return db.execute("""
        SELECT u.user_id, u.full_name, u.school, u.grade, u.username,
               COALESCE(SUM(l.amount),0) AS coins, COALESCE(MAX(l.ts),'9999') AS last
        FROM users u LEFT JOIN ledger l ON l.user_id = u.user_id
        WHERE u.registered = 1
        GROUP BY u.user_id ORDER BY coins DESC, last ASC""").fetchall()


oyin.sozla(db, add_coins)


def streak_len(uid: int, day: int) -> int:
    n = 0
    while day >= 1 and db.execute(
            "SELECT 1 FROM daily_done WHERE user_id=? AND day=?", (uid, day)).fetchone():
        n += 1
        day -= 1
    return n


# ------------------------------------------------------------ O'YIN MANTIQI
def pending_questions(uid: int, day: int):
    qids = DAYS.get(day, [])
    answered = {r["qid"] for r in db.execute(
        "SELECT qid FROM answers WHERE user_id=? AND day=?", (uid, day))}
    return [q for q in qids if q not in answered], len(answered)


def process_answer(uid: int, qid: int, text: str) -> dict:
    day = today_day()
    if not (1 <= day <= TOTAL_DAYS) or qid not in QUESTIONS:
        return {"ok": False, "error": "stale"}
    pending, _ = pending_questions(uid, day)
    if not pending or pending[0] != qid or QUESTIONS[qid]["day"] != day:
        return {"ok": False, "error": "stale"}
    q = QUESTIONS[qid]
    ok = is_correct(text, q["key"])
    cur = db.execute(
        "INSERT OR IGNORE INTO answers(user_id, qid, day, correct, answer, ts) VALUES(?,?,?,?,?,?)",
        (uid, qid, day, int(ok), text[:300], now_iso()))
    db.commit()
    if cur.rowcount == 0:
        return {"ok": False, "error": "stale"}
    gained = 0
    if ok:
        add_coins(uid, COIN_CORRECT, "correct", day)
        gained = COIN_CORRECT
    res = {"ok": True, "correct": ok, "gained": gained,
           "right_answer": q["answer"], "note": q["note"], "day_complete": False}
    done = db.execute("SELECT COUNT(*), COALESCE(SUM(correct),0) FROM answers "
                      "WHERE user_id=? AND day=?", (uid, day)).fetchone()
    if done[0] >= len(DAYS[day]):
        db.execute("INSERT OR IGNORE INTO daily_done(user_id, day) VALUES(?,?)", (uid, day))
        db.commit()
        bonus = 0
        if db.execute("SELECT 1 FROM daily_done WHERE user_id=? AND day=?",
                      (uid, day - 1)).fetchone():
            add_coins(uid, COIN_STREAK, "streak", day)
            bonus = COIN_STREAK
        res["day_complete"] = True
        res["summary"] = {"day": day, "correct": int(done[1]), "total": len(DAYS[day]),
                          "streak_bonus": bonus, "streak": streak_len(uid, day),
                          "coins": total_coins(uid)}
    return res


def build_state(uid: int, tu: dict) -> dict:
    u = get_user(uid)
    day = today_day()
    in_game = 1 <= day <= TOTAL_DAYS
    rows = leaderboard()
    rank = next((i for i, r in enumerate(rows, 1) if r["user_id"] == uid), None)
    t_total = len(DAYS[day]) if in_game else 0
    t_ans = 0
    done_today = False
    if in_game:
        t_ans = db.execute("SELECT COUNT(*) FROM answers WHERE user_id=? AND day=?",
                           (uid, day)).fetchone()[0]
        done_today = bool(db.execute("SELECT 1 FROM daily_done WHERE user_id=? AND day=?",
                                     (uid, day)).fetchone())
    if in_game:
        streak = streak_len(uid, day if done_today else day - 1)
    elif day > TOTAL_DAYS:
        streak = streak_len(uid, TOTAL_DAYS)
    else:
        streak = 0
    invited = db.execute("SELECT COUNT(*) FROM referrals WHERE inviter_id=?", (uid,)).fetchone()[0]
    mq = mq_progress(uid)
    return {
        "ok": True, "uid": uid, "bot_username": BOT_USERNAME,
        "registered": bool(u and u["registered"]),
        "name": (u["full_name"] if u and u["full_name"] else tu.get("first_name", "")),
        "school": u["school"] if u else None, "grade": u["grade"] if u else None,
        "coins": total_coins(uid), "rank": rank, "participants": len(rows),
        "day": day, "total_days": TOTAL_DAYS, "started": day >= 1, "finished": day > TOTAL_DAYS,
        "start_date": START_DATE.strftime("%d.%m.%Y"),
        "today_total": t_total, "today_answered": t_ans, "done_today": done_today,
        "streak": streak, "invited": invited,
        "mq_total": mq["total"], "mq_answered": mq["answered"], "mq_state": mq_status(mq["day"]),
        "mq_coin": COIN_MANTIQ, "mq_start": MQ_START.strftime("%d.%m.%Y"),
        "gift_opened": bool(gift_row(uid)),
        "game_wins": db.execute("SELECT COUNT(*) FROM games WHERE user_id=? AND status='win'",
                                (uid,)).fetchone()[0]
        + db.execute("SELECT COUNT(*) FROM pvp_games WHERE coin_awarded=1 AND status='finished' AND "
                     "((winner='w' AND white_id=?) OR (winner='b' AND black_id=?))",
                     (uid, uid)).fetchone()[0],
        "coin_correct": COIN_CORRECT, "coin_streak": COIN_STREAK, "coin_referral": COIN_REFERRAL,
    }


# --------------------------------------------------------------- AUTORIZATSIYA
def verify_init_data(init_data: str):
    """Telegram Mini App initData imzosini tekshiradi."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        recv_hash = pairs.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, recv_hash):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 3 * 86400:
            return None
        return {"user": json.loads(pairs["user"]), "start_param": pairs.get("start_param") or ""}
    except Exception:
        return None


async def read_ctx(request: web.Request):
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest()
    auth = verify_init_data(str(body.get("initData", "")))
    if not auth:
        raise web.HTTPUnauthorized(text='{"error":"auth"}', content_type="application/json")
    tu = auth["user"]
    uid = int(tu["id"])
    ref = None
    sp = auth["start_param"]
    if sp.startswith("ref_"):
        try:
            ref = int(sp[4:])
        except ValueError:
            ref = None
    ensure_user(uid, tu.get("username"), ref)
    return body, uid, tu


async def access_error(request: web.Request, uid: int, cached: bool = False):
    u = get_user(uid)
    if not u or not u["registered"]:
        return {"ok": False, "error": "not_registered"}
    return None


# ------------------------------------------------------------------- API
async def handle_index(request: web.Request):
    return web.FileResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})


async def handle_logo(request: web.Request):
    """Logotip: repozitoriyga logo.png (yoki .svg/.jpg/.webp) qo'yilsa, shu ko'rsatiladi."""
    for name in ("logo.png", "logo.svg", "logo.jpg", "logo.jpeg", "logo.webp"):
        path = INDEX_HTML.with_name(name)
        if path.exists():
            return web.FileResponse(path, headers={"Cache-Control": "public, max-age=600"})
    raise web.HTTPNotFound()


async def handle_health(request: web.Request):
    return web.Response(text="ok")


async def api_me(request: web.Request):
    body, uid, tu = await read_ctx(request)
    state = build_state(uid, tu)
    return web.json_response(state)


async def api_register(request: web.Request):
    body, uid, tu = await read_ctx(request)
    name = re.sub(r"\s+", " ", str(body.get("name", "")).strip())
    school = str(body.get("school", "")).strip()
    grade = str(body.get("grade", "")).strip().upper()
    if len(name.split()) < 2 or len(name) > 60:
        return web.json_response({"ok": False, "error": "bad_name",
                                  "message": "Ism va familiyani to'liq yozing (masalan: Aliyev Vali)."})
    if not school.isdigit() or not (1 <= int(school) <= 999):
        return web.json_response({"ok": False, "error": "bad_school",
                                  "message": "Maktab raqamini faqat raqamda yozing (masalan: 36)."})
    if not (1 <= len(grade) <= 8):
        return web.json_response({"ok": False, "error": "bad_grade",
                                  "message": "Sinfni qisqa yozing (masalan: 9-A)."})
    u = get_user(uid)
    first_time = not u["registered"]
    db.execute("UPDATE users SET full_name=?, school=?, grade=?, username=?, registered=1 "
               "WHERE user_id=?", (name, int(school), grade, tu.get("username"), uid))
    db.commit()
    inviter = u["referrer_id"]
    if first_time and inviter and not db.execute(
            "SELECT 1 FROM referrals WHERE invitee_id=?", (uid,)).fetchone():
        db.execute("INSERT INTO referrals(invitee_id, inviter_id) VALUES(?,?)", (uid, inviter))
        db.commit()
        add_coins(inviter, COIN_REFERRAL, "referral")
        try:
            await request.app["bot"].send_message(
                inviter, f"🎉 Do'stingiz {name} qo'shildi! Sizga +{COIN_REFERRAL} 🪙 berildi.")
        except Exception:
            pass
    return web.json_response({"ok": True})


async def api_question(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid)
    if err:
        return web.json_response(err)
    day = today_day()
    if day < 1:
        return web.json_response({"ok": False, "error": "not_started"})
    if day > TOTAL_DAYS:
        return web.json_response({"ok": False, "error": "finished"})
    pending, n_answered = pending_questions(uid, day)
    if not pending:
        return web.json_response({"ok": True, "done": True})
    qid = pending[0]
    return web.json_response({"ok": True, "qid": qid, "idx": n_answered + 1,
                              "total": len(DAYS[day]), "day": day,
                              "text": QUESTIONS[qid]["text"]})


async def api_answer(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid)
    if err:
        return web.json_response(err)
    try:
        qid = int(body.get("qid"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "stale"})
    return web.json_response(process_answer(uid, qid, str(body.get("answer", ""))))


async def api_test(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid)
    return web.json_response(err or oyin.holat(uid, body.get("guruh")))


async def api_test_answer(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid)
    if err:
        return web.json_response(err)
    return web.json_response(oyin.javob(uid, body.get("kun"), body.get("idx"), str(body.get("answer", ""))))


async def api_top(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid)
    if err:
        return web.json_response(err)
    try:
        off = max(0, int(body.get("offset", 0)))
    except (TypeError, ValueError):
        off = 0
    rows = leaderboard()
    out = [{"rank": i, "name": r["full_name"], "school": r["school"], "grade": r["grade"],
            "coins": r["coins"], "me": r["user_id"] == uid}
           for i, r in enumerate(rows[off:off + TOP_PAGE], start=off + 1)]
    me = next(({"rank": i, "coins": r["coins"]} for i, r in enumerate(rows, 1)
               if r["user_id"] == uid), None)
    return web.json_response({"ok": True, "rows": out, "total": len(rows), "me": me,
                              "has_more": off + TOP_PAGE < len(rows)})


# ------------------------------------------------------------ SHAXMAT / SHASHKA
GAME_LOCKS: dict[int, asyncio.Lock] = {}


def game_lock(uid: int) -> asyncio.Lock:
    return GAME_LOCKS.setdefault(uid, asyncio.Lock())


def active_game(uid: int, kind: str):
    return db.execute("SELECT * FROM games WHERE user_id=? AND kind=? AND status='active' "
                      "ORDER BY id DESC LIMIT 1", (uid, kind)).fetchone()


def game_json(row, gained: int = 0):
    G = game_logic.GAMES[row["kind"]]
    state = json.loads(row["state"])
    v = G.view(state)
    active = row["status"] == "active"
    return {"id": row["id"], "mode": "cpu", "color": "w", "my_turn": active,
            "kind": row["kind"], "level": row["level"], "status": row["status"],
            "board": v["board"], "check": v["check"], "last": v["last"],
            "legal": G.legal_paths(state) if active else [], "gained": gained}


def save_game(row, state, status):
    db.execute("UPDATE games SET state=?, status=?, updated_at=? WHERE id=?",
               (json.dumps(state), status, now_iso(), row["id"]))
    db.commit()


async def api_game_state(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    if err:
        return web.json_response(err)
    kind = body.get("kind")
    if kind not in game_logic.GAMES:
        return web.json_response({"ok": False, "error": "bad_kind"})
    row = active_game(uid, kind)
    return web.json_response({"ok": True, "game": game_json(row) if row else None})


async def api_game_new(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    if err:
        return web.json_response(err)
    kind = body.get("kind")
    if kind not in game_logic.GAMES:
        return web.json_response({"ok": False, "error": "bad_kind"})
    try:
        level = min(3, max(1, int(body.get("level", 2))))
    except (TypeError, ValueError):
        level = 2
    async with game_lock(uid):
        # yarim qolgan eski o'yin mag'lubiyat hisoblanadi
        db.execute("UPDATE games SET status='loss', updated_at=? "
                   "WHERE user_id=? AND kind=? AND status='active'", (now_iso(), uid, kind))
        state = game_logic.GAMES[kind].new_state()
        cur = db.execute("INSERT INTO games(user_id, kind, level, state, status, created_at, updated_at) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (uid, kind, level, json.dumps(state), "active", now_iso(), now_iso()))
        db.commit()
        row = db.execute("SELECT * FROM games WHERE id=?", (cur.lastrowid,)).fetchone()
    return web.json_response({"ok": True, "game": game_json(row)})


async def api_game_move(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    if err:
        return web.json_response(err)
    kind = body.get("kind")
    path = body.get("path")
    if kind not in game_logic.GAMES or not isinstance(path, list) or not all(
            isinstance(x, str) for x in path):
        return web.json_response({"ok": False, "error": "bad_request"})
    G = game_logic.GAMES[kind]
    async with game_lock(uid):
        row = active_game(uid, kind)
        if not row:
            return web.json_response({"ok": False, "error": "no_game"})
        state = json.loads(row["state"])
        if not G.apply_player(state, path):
            return web.json_response({"ok": False, "error": "illegal",
                                      "game": game_json(row)})
        result = G.outcome(state)
        if not result:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, G.computer_move, state, row["level"])
            result = G.outcome(state)
        gained = 0
        status = result or "active"
        if result == "win" and not row["coin_awarded"]:
            add_coins(uid, COIN_GAME_WIN, "game_win")
            db.execute("UPDATE games SET coin_awarded=1 WHERE id=?", (row["id"],))
            gained = COIN_GAME_WIN
        save_game(row, state, status)
        row = db.execute("SELECT * FROM games WHERE id=?", (row["id"],)).fetchone()
    return web.json_response({"ok": True, "game": game_json(row, gained)})


async def api_game_resign(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    if err:
        return web.json_response(err)
    kind = body.get("kind")
    if kind not in game_logic.GAMES:
        return web.json_response({"ok": False, "error": "bad_kind"})
    async with game_lock(uid):
        row = active_game(uid, kind)
        if row:
            db.execute("UPDATE games SET status='loss', updated_at=? WHERE id=?",
                       (now_iso(), row["id"]))
            db.commit()
            row = db.execute("SELECT * FROM games WHERE id=?", (row["id"],)).fetchone()
    return web.json_response({"ok": True, "game": game_json(row) if row else None})


# ----------------------------------------------------- ODAMLAR BILAN ONLAYN O'YIN
PVP_TURN_SECONDS = 180      # bitta yurish uchun vaqt
PVP_MIN_PLIES = 8           # tanga berilishi uchun o'yin kamida shuncha yurish davom etishi kerak
PVP_INVITE_TTL = 1800       # taklif havolasi 30 daqiqa amal qiladi
PVP_QUEUE: dict[str, dict[int, float]] = {"chess": {}, "checkers": {}}
_PVP_LOCK = None


def pvp_lock() -> asyncio.Lock:
    global _PVP_LOCK
    if _PVP_LOCK is None:
        _PVP_LOCK = asyncio.Lock()
    return _PVP_LOCK


def pvp_row(gid):
    return db.execute("SELECT * FROM pvp_games WHERE id=?", (gid,)).fetchone()


def pvp_active_for(uid):
    return db.execute("SELECT * FROM pvp_games WHERE status='active' AND (white_id=? OR black_id=?) "
                      "ORDER BY id DESC LIMIT 1", (uid, uid)).fetchone()


def pvp_waiting_for(uid):
    return db.execute("SELECT * FROM pvp_games WHERE status='waiting' AND white_id=? AND created_ts>? "
                      "ORDER BY id DESC LIMIT 1", (uid, time.time() - PVP_INVITE_TTL)).fetchone()


def pvp_finish(row, winner, reason):
    """winner: 'w' | 'b' | 'draw' | None (bekor qilingan)."""
    awarded = 0
    if winner in ("w", "b") and row["plies"] >= PVP_MIN_PLIES and not row["coin_awarded"]:
        wid = row["white_id"] if winner == "w" else row["black_id"]
        add_coins(wid, COIN_GAME_WIN, "pvp_win")
        awarded = 1
    db.execute("UPDATE pvp_games SET status='finished', winner=?, reason=?, coin_awarded=?, "
               "updated_at=? WHERE id=?", (winner, reason, awarded, now_iso(), row["id"]))
    db.commit()


def pvp_refresh(row):
    """Yurish vaqti tugagan bo'lsa, o'yinni yakunlaydi."""
    if row and row["status"] == "active" and time.time() - row["last_move_ts"] > PVP_TURN_SECONDS:
        state = json.loads(row["state"])
        turn = game_logic.GAMES[row["kind"]].turn(state)
        pvp_finish(row, "b" if turn == "w" else "w", "timeout")
        row = pvp_row(row["id"])
    return row


def pvp_view(row, uid):
    G = game_logic.GAMES[row["kind"]]
    state = json.loads(row["state"])
    color = "w" if row["white_id"] == uid else "b"
    v = G.view(state)
    status = row["status"]
    my_turn = False
    legal = []
    seconds_left = None
    if status == "active":
        my_turn = G.turn(state) == color
        legal = G.legal_paths_color(state, color) if my_turn else []
        seconds_left = max(0, int(PVP_TURN_SECONDS - (time.time() - row["last_move_ts"])))
    elif status == "finished":
        status = ("draw" if row["winner"] == "draw" else
                  "win" if row["winner"] == color else
                  "loss" if row["winner"] in ("w", "b") else "cancelled")
    opp_id = row["black_id"] if color == "w" else row["white_id"]
    opp = get_user(opp_id) if opp_id else None
    return {"id": row["id"], "mode": "pvp", "kind": row["kind"], "color": color, "status": status,
            "reason": row["reason"], "board": v["board"], "check": v["check"], "last": v["last"],
            "legal": legal, "my_turn": my_turn, "plies": row["plies"], "seconds_left": seconds_left,
            "gained": COIN_GAME_WIN if (status == "win" and row["coin_awarded"]) else 0,
            "opp": ({"name": opp["full_name"], "school": opp["school"], "grade": opp["grade"]}
                    if opp else None)}


def pvp_create(kind, white_id, black_id, status):
    state = game_logic.GAMES[kind].new_state()
    cur = db.execute(
        "INSERT INTO pvp_games(kind, white_id, black_id, state, status, plies, created_ts, last_move_ts, "
        "created_at, updated_at) VALUES(?,?,?,?,?,0,?,?,?,?)",
        (kind, white_id, black_id, json.dumps(state), status, time.time(), time.time(),
         now_iso(), now_iso()))
    db.commit()
    return pvp_row(cur.lastrowid)


async def pvp_ctx(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    return body, uid, err


async def api_pvp_active(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    async with pvp_lock():
        row = pvp_refresh(pvp_active_for(uid)) or pvp_waiting_for(uid)
        if row and row["status"] == "finished":
            row = None
    return web.json_response({"ok": True, "game": pvp_view(row, uid) if row else None})


async def api_pvp_find(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    kind = body.get("kind")
    if kind not in PVP_QUEUE:
        return web.json_response({"ok": False, "error": "bad_kind"})
    async with pvp_lock():
        row = pvp_refresh(pvp_active_for(uid))
        if row and row["status"] == "active":
            return web.json_response({"ok": True, "game": pvp_view(row, uid)})
        now = time.time()
        q = PVP_QUEUE[kind]
        for u, t in list(q.items()):
            if now - t > 10:
                del q[u]
        others = [u for u in q if u != uid]
        if others:
            opp = min(others, key=lambda u: q[u])
            del q[opp]
            q.pop(uid, None)
            for other_kind in PVP_QUEUE:
                PVP_QUEUE[other_kind].pop(uid, None)
                PVP_QUEUE[other_kind].pop(opp, None)
            white, black = (uid, opp) if random.random() < 0.5 else (opp, uid)
            row = pvp_create(kind, white, black, "active")
            return web.json_response({"ok": True, "game": pvp_view(row, uid)})
        for other_kind in PVP_QUEUE:
            PVP_QUEUE[other_kind].pop(uid, None)
        q[uid] = now
    return web.json_response({"ok": True, "game": None, "waiting": True})


async def api_pvp_cancel(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    async with pvp_lock():
        for k in PVP_QUEUE:
            PVP_QUEUE[k].pop(uid, None)
        row = pvp_waiting_for(uid)
        if row:
            pvp_finish(row, None, "cancelled")
    return web.json_response({"ok": True})


async def api_pvp_invite(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    kind = body.get("kind")
    if kind not in PVP_QUEUE:
        return web.json_response({"ok": False, "error": "bad_kind"})
    async with pvp_lock():
        row = pvp_refresh(pvp_active_for(uid))
        if row and row["status"] == "active":
            return web.json_response({"ok": True, "game": pvp_view(row, uid), "link": None})
        old = pvp_waiting_for(uid)
        if old:
            pvp_finish(old, None, "cancelled")
        for k in PVP_QUEUE:
            PVP_QUEUE[k].pop(uid, None)
        row = pvp_create(kind, uid, None, "waiting")
    link = f"https://t.me/{BOT_USERNAME}?start=g_{row['id']}"
    return web.json_response({"ok": True, "game": pvp_view(row, uid), "link": link})


async def api_pvp_join(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    try:
        gid = int(body.get("id"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "not_found", "message": "O'yin topilmadi."})
    async with pvp_lock():
        row = pvp_refresh(pvp_row(gid))
        if not row:
            return web.json_response({"ok": False, "error": "not_found", "message": "O'yin topilmadi."})
        if uid in (row["white_id"], row["black_id"]) and row["status"] in ("active", "finished"):
            return web.json_response({"ok": True, "game": pvp_view(row, uid)})
        if row["white_id"] == uid:
            return web.json_response({"ok": True, "game": pvp_view(row, uid)})
        if row["status"] != "waiting" or time.time() - row["created_ts"] > PVP_INVITE_TTL:
            return web.json_response({"ok": False, "error": "taken",
                                      "message": "Bu taklif eskirgan yoki o'yin boshlangan."})
        mine = pvp_refresh(pvp_active_for(uid))
        if mine and mine["status"] == "active":
            return web.json_response({"ok": False, "error": "busy",
                                      "message": "Sizda tugallanmagan o'yin bor."})
        creator = row["white_id"]
        white, black = (creator, uid) if random.random() < 0.5 else (uid, creator)
        for k in PVP_QUEUE:
            PVP_QUEUE[k].pop(uid, None)
        db.execute("UPDATE pvp_games SET white_id=?, black_id=?, status='active', last_move_ts=?, "
                   "updated_at=? WHERE id=?", (white, black, time.time(), now_iso(), gid))
        db.commit()
        row = pvp_row(gid)
    try:
        u = get_user(uid)
        await request.app["bot"].send_message(
            creator, f"⚔️ {u['full_name']} taklifingizni qabul qildi! O'yinni ochib, boshlang 👇",
            reply_markup=open_kb())
    except Exception:
        pass
    return web.json_response({"ok": True, "game": pvp_view(row, uid)})


async def api_pvp_state(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    try:
        gid = int(body.get("id"))
    except (TypeError, ValueError):
        return web.json_response({"ok": True, "game": None})
    async with pvp_lock():
        row = pvp_refresh(pvp_row(gid))
        if not row or uid not in (row["white_id"], row["black_id"]):
            return web.json_response({"ok": True, "game": None})
        return web.json_response({"ok": True, "game": pvp_view(row, uid)})


async def api_pvp_move(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    path = body.get("path")
    try:
        gid = int(body.get("id"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "bad_request"})
    if not isinstance(path, list) or not all(isinstance(x, str) for x in path):
        return web.json_response({"ok": False, "error": "bad_request"})
    async with pvp_lock():
        row = pvp_refresh(pvp_row(gid))
        if not row or uid not in (row["white_id"], row["black_id"]):
            return web.json_response({"ok": False, "error": "no_game"})
        if row["status"] != "active":
            return web.json_response({"ok": False, "error": "illegal", "game": pvp_view(row, uid)})
        G = game_logic.GAMES[row["kind"]]
        color = "w" if row["white_id"] == uid else "b"
        state = json.loads(row["state"])
        if not G.apply_move(state, path, color):
            return web.json_response({"ok": False, "error": "illegal", "game": pvp_view(row, uid)})
        db.execute("UPDATE pvp_games SET state=?, plies=plies+1, last_move_ts=?, updated_at=? WHERE id=?",
                   (json.dumps(state), time.time(), now_iso(), gid))
        db.commit()
        row = pvp_row(gid)
        res = G.result_abs(state)
        if res:
            pvp_finish(row, res, "draw" if res == "draw" else "finish")
            row = pvp_row(gid)
        return web.json_response({"ok": True, "game": pvp_view(row, uid)})


async def api_pvp_resign(request: web.Request):
    body, uid, err = await pvp_ctx(request)
    if err:
        return web.json_response(err)
    try:
        gid = int(body.get("id"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "bad_request"})
    async with pvp_lock():
        row = pvp_refresh(pvp_row(gid))
        if not row or uid not in (row["white_id"], row["black_id"]):
            return web.json_response({"ok": False, "error": "no_game"})
        if row["status"] == "active":
            pvp_finish(row, "b" if row["white_id"] == uid else "w", "resign")
            row = pvp_row(gid)
        return web.json_response({"ok": True, "game": pvp_view(row, uid)})


# ------------------------------------------------------------------- KROSSVORD
CW_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZŌĞ")


def load_crosswords():
    if not CW_PATH.exists():
        logging.warning("crosswords.json topilmadi: krossvord o'chirilgan")
        return {}
    out = {}
    for p in json.loads(CW_PATH.read_text(encoding="utf-8")):
        sol = {}
        for w in p["words"]:
            for k, ch in enumerate(w["answer"]):
                r, c = (w["r"], w["c"] + k) if w["dir"] == "A" else (w["r"] + k, w["c"])
                sol[f"{r},{c}"] = ch
        nums = {f"{w['r']},{w['c']}": w["n"] for w in p["words"]}
        out[p["id"]] = {**p, "sol": sol, "nums": nums}
    return out


CW = load_crosswords()


def cw_unlocked(pid: int) -> bool:
    day = today_day()
    return day >= pid or day > TOTAL_DAYS


def cw_row(uid, pid):
    return db.execute("SELECT * FROM cw_progress WHERE user_id=? AND cw_id=?", (uid, pid)).fetchone()


def cw_store(uid, pid, letters, hints=None, solved=None, coin=None):
    row = cw_row(uid, pid)
    h = row["hints"] if row else 0
    sv = row["solved"] if row else 0
    cn = row["coin_awarded"] if row else 0
    db.execute(
        "INSERT INTO cw_progress(user_id, cw_id, letters, hints, solved, coin_awarded, updated_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id, cw_id) DO UPDATE SET letters=excluded.letters, "
        "hints=excluded.hints, solved=excluded.solved, coin_awarded=excluded.coin_awarded, "
        "updated_at=excluded.updated_at",
        (uid, pid, json.dumps(letters, ensure_ascii=False), h if hints is None else hints,
         sv if solved is None else solved, cn if coin is None else coin, now_iso()))
    db.commit()


def cw_clean(puzzle, letters) -> dict:
    out = {}
    if isinstance(letters, dict):
        for k, v in letters.items():
            if k in puzzle["sol"] and isinstance(v, str) and len(v) == 1 and v.upper() in CW_ALPHABET:
                out[k] = v.upper()
    return out


def cw_finish(uid, pid, puzzle, letters):
    """Hammasi to'g'ri to'ldirilgan bo'lsa, krossvordni yechilgan deb belgilaydi."""
    wrong = [k for k, v in letters.items() if puzzle["sol"][k] != v]
    complete = len(letters) == len(puzzle["sol"]) and not wrong
    gained = 0
    row = cw_row(uid, pid)
    if complete:
        coin = row["coin_awarded"] if row else 0
        if not coin:
            add_coins(uid, COIN_CROSSWORD, "crossword")
            gained = COIN_CROSSWORD
            coin = 1
        cw_store(uid, pid, letters, solved=1, coin=coin)
    return wrong, complete, gained


def cw_layout(puzzle):
    cells = sorted(([int(k.split(",")[0]), int(k.split(",")[1]), puzzle["nums"].get(k, 0)]
                    for k in puzzle["sol"]))
    words = [{"n": w["n"], "dir": w["dir"], "r": w["r"], "c": w["c"], "len": w["len"], "clue": w["clue"]}
             for w in puzzle["words"]]
    return {"id": puzzle["id"], "title": puzzle["title"], "rows": puzzle["rows"],
            "cols": puzzle["cols"], "cells": cells, "words": words}


async def cw_ctx(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    return body, uid, err


def cw_pick(body, uid):
    try:
        pid = int(body.get("id"))
    except (TypeError, ValueError):
        return None, {"ok": False, "error": "not_found", "message": "Krossvord topilmadi."}
    puzzle = CW.get(pid)
    if not puzzle:
        return None, {"ok": False, "error": "not_found", "message": "Krossvord topilmadi."}
    if not cw_unlocked(pid):
        return None, {"ok": False, "error": "locked",
                      "message": f"Bu krossvord {pid}-kuni ochiladi."}
    return puzzle, None


async def api_cw_list(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    items = []
    for pid, p in sorted(CW.items()):
        row = cw_row(uid, pid)
        letters = json.loads(row["letters"]) if row else {}
        items.append({"id": pid, "title": p["title"], "words": len(p["words"]),
                      "unlocked": cw_unlocked(pid), "solved": bool(row and row["solved"]),
                      "filled": len(letters), "total": len(p["sol"])})
    return web.json_response({"ok": True, "items": items})


async def api_cw_get(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    puzzle, perr = cw_pick(body, uid)
    if perr:
        return web.json_response(perr)
    row = cw_row(uid, puzzle["id"])
    solved = bool(row and row["solved"])
    letters = dict(puzzle["sol"]) if solved else (json.loads(row["letters"]) if row else {})
    hints = row["hints"] if row else 0
    return web.json_response({"ok": True, **cw_layout(puzzle), "letters": letters, "solved": solved,
                              "hints_left": max(0, CW_MAX_HINTS - hints),
                              "coin": COIN_CROSSWORD})


async def api_cw_save(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    puzzle, perr = cw_pick(body, uid)
    if perr:
        return web.json_response(perr)
    row = cw_row(uid, puzzle["id"])
    if row and row["solved"]:
        return web.json_response({"ok": True})
    cw_store(uid, puzzle["id"], cw_clean(puzzle, body.get("letters")))
    return web.json_response({"ok": True})


async def api_cw_check(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    puzzle, perr = cw_pick(body, uid)
    if perr:
        return web.json_response(perr)
    row = cw_row(uid, puzzle["id"])
    if row and row["solved"]:
        return web.json_response({"ok": True, "wrong": [], "complete": True, "gained": 0})
    letters = cw_clean(puzzle, body.get("letters"))
    cw_store(uid, puzzle["id"], letters)
    wrong, complete, gained = cw_finish(uid, puzzle["id"], puzzle, letters)
    return web.json_response({"ok": True, "wrong": wrong, "complete": complete, "gained": gained,
                              "filled": len(letters), "total": len(puzzle["sol"])})


async def api_cw_hint(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    puzzle, perr = cw_pick(body, uid)
    if perr:
        return web.json_response(perr)
    cell = str(body.get("cell", ""))
    row = cw_row(uid, puzzle["id"])
    if cell not in puzzle["sol"] or (row and row["solved"]):
        return web.json_response({"ok": False, "error": "bad_cell"})
    hints = row["hints"] if row else 0
    if hints >= CW_MAX_HINTS:
        return web.json_response({"ok": False, "error": "no_hints",
                                  "message": "Bu krossvordda harf ochish tugadi."})
    letters = cw_clean(puzzle, body.get("letters"))
    letters[cell] = puzzle["sol"][cell]
    cw_store(uid, puzzle["id"], letters, hints=hints + 1)
    wrong, complete, gained = cw_finish(uid, puzzle["id"], puzzle, letters)
    return web.json_response({"ok": True, "cell": cell, "letter": puzzle["sol"][cell],
                              "hints_left": CW_MAX_HINTS - hints - 1, "wrong": wrong,
                              "complete": complete, "gained": gained})


# ------------------------------------------------------------ POYTAXTNI TOP
async def handle_world(request: web.Request):
    return web.FileResponse(WORLD_JSON, headers={"Cache-Control": "public, max-age=86400"})


def geo_stats(uid: int) -> dict:
    today = datetime.now(TZ).date().isoformat()
    coins = db.execute("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id=? AND reason='geo' "
                       "AND ts>=?", (uid, today)).fetchone()[0]
    right = db.execute("SELECT COALESCE(SUM(correct),0) FROM geo_answers WHERE user_id=?",
                       (uid,)).fetchone()[0]
    return {"today_coins": coins, "limit": GEO_DAILY_LIMIT, "right": right, "coins": total_coins(uid)}


async def api_geo_question(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    if err:
        return web.json_response(err)
    row = db.execute("SELECT * FROM geo_current WHERE user_id=?", (uid,)).fetchone()
    # javob berilmagan savol saqlanadi: qayta ochib, osonrog'ini tanlab bo'lmaydi
    if row and row["code"] in geo.COUNTRIES:
        code, options = row["code"], json.loads(row["options"])
    else:
        recent = {r["code"] for r in db.execute(
            "SELECT code FROM geo_answers WHERE user_id=? ORDER BY id DESC LIMIT 60", (uid,))}
        code, options = geo.pick(recent)
        db.execute("INSERT OR REPLACE INTO geo_current(user_id, code, options) VALUES(?,?,?)",
                   (uid, code, json.dumps(options)))
        db.commit()
    name, _, region, lat, lng = geo.COUNTRIES[code]
    # to'g'ri javob brauzerga yuborilmaydi
    return web.json_response({"ok": True, "code": code, "name": name, "region": region,
                              "lat": lat, "lng": lng, "options": options, "stats": geo_stats(uid)})


async def api_geo_answer(request: web.Request):
    body, uid, tu = await read_ctx(request)
    err = await access_error(request, uid, cached=True)
    if err:
        return web.json_response(err)
    row = db.execute("SELECT * FROM geo_current WHERE user_id=?", (uid,)).fetchone()
    if not row or row["code"] != body.get("code") or row["code"] not in geo.COUNTRIES:
        return web.json_response({"ok": False, "error": "stale"})
    capital = geo.COUNTRIES[row["code"]][1]
    correct = body.get("answer") == capital
    db.execute("DELETE FROM geo_current WHERE user_id=?", (uid,))
    db.execute("INSERT INTO geo_answers(user_id, code, correct, ts) VALUES(?,?,?,?)",
               (uid, row["code"], int(correct), now_iso()))
    db.commit()
    gained = 0
    if correct and geo_stats(uid)["today_coins"] < GEO_DAILY_LIMIT:
        add_coins(uid, COIN_GEO, "geo")
        gained = COIN_GEO
    return web.json_response({"ok": True, "correct": correct, "right_answer": capital,
                              "gained": gained, "stats": geo_stats(uid)})


# ------------------------------------------------------------ MANTIQIY SAVOLLAR
def load_mantiq():
    if not MQ_PATH.exists():
        logging.warning("mantiq.json topilmadi: mantiqiy savollar o'chirilgan")
        return []
    return json.loads(MQ_PATH.read_text(encoding="utf-8"))


MQ = load_mantiq()
MQ_DAYS: dict[int, list[int]] = {}
for _i in range(len(MQ)):
    MQ_DAYS.setdefault(_i // MQ_PER_DAY + 1, []).append(_i)


def mq_start_date() -> date:
    """Mantiqiy savollar 1-kuni: MQ_START_DATE berilsa shu sana, aks holda birinchi ishga tushgan kun."""
    env = os.getenv("MQ_START_DATE")
    if env:
        return date.fromisoformat(env)
    row = db.execute("SELECT v FROM meta WHERE k='mq_start'").fetchone()
    if row:
        return date.fromisoformat(row[0])
    d = datetime.now(TZ).date()
    db.execute("INSERT INTO meta(k, v) VALUES('mq_start', ?)", (d.isoformat(),))
    db.commit()
    return d


MQ_START = mq_start_date()
MQ_LAST_DAY = max(MQ_DAYS) if MQ_DAYS else 0


def mq_day() -> int:
    return (datetime.now(TZ).date() - MQ_START).days + 1


def mq_status(day: int) -> str:
    if day < 1:
        return "not_started"
    if day > MQ_LAST_DAY:
        return "finished"
    return "ok" if MQ_DAYS.get(day) else "no_questions"


def mq_options(uid: int, qid: int):
    """Variantlar tartibi har bir o'quvchi uchun har xil, lekin doim bir xil (soxtalashtirib bo'lmaydi)."""
    q = MQ[qid]
    opts = [q["a"], *q["w"]]
    random.Random(f"mq:{uid}:{qid}").shuffle(opts)
    return opts


def mq_progress(uid: int):
    day = mq_day()
    qids = MQ_DAYS.get(day, []) if 1 <= day <= MQ_LAST_DAY else []
    rows = db.execute("SELECT qid, correct FROM mq_answers WHERE user_id=? AND day=?", (uid, day)).fetchall()
    return {"day": day, "total": len(qids), "answered": len(rows),
            "correct": sum(r["correct"] for r in rows), "qids": qids,
            "done_ids": {r["qid"] for r in rows}}


async def api_mq_state(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    p = mq_progress(uid)
    day = p["day"]
    base = {"ok": True, "day": day, "coin": COIN_MANTIQ, "start_date": MQ_START.strftime("%d.%m.%Y")}
    status = mq_status(day)
    if status != "ok":
        return web.json_response({**base, "state": status})
    pending = [q for q in p["qids"] if q not in p["done_ids"]]
    if not pending:
        return web.json_response({**base, "state": "done", "total": p["total"],
                                  "correct": p["correct"], "coins": p["correct"] * COIN_MANTIQ})
    qid = pending[0]
    return web.json_response({**base, "state": "question", "qid": qid, "idx": p["answered"] + 1,
                              "total": p["total"], "text": MQ[qid]["q"], "options": mq_options(uid, qid)})


async def api_mq_answer(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    try:
        qid, choice = int(body.get("qid")), int(body.get("choice"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "bad_request"})
    p = mq_progress(uid)
    pending = [q for q in p["qids"] if q not in p["done_ids"]]
    if not pending or pending[0] != qid:
        return web.json_response({"ok": False, "error": "stale"})
    opts = mq_options(uid, qid)
    if not 0 <= choice < len(opts):
        return web.json_response({"ok": False, "error": "bad_request"})
    q = MQ[qid]
    ok = opts[choice] == q["a"]
    cur = db.execute("INSERT OR IGNORE INTO mq_answers(user_id, qid, day, choice, correct, ts) VALUES(?,?,?,?,?,?)",
                     (uid, qid, p["day"], choice, int(ok), now_iso()))
    db.commit()
    if cur.rowcount == 0:
        return web.json_response({"ok": False, "error": "stale"})
    if ok:
        add_coins(uid, COIN_MANTIQ, "logic", p["day"])
    return web.json_response({"ok": True, "correct": ok, "gained": COIN_MANTIQ if ok else 0,
                              "right_index": opts.index(q["a"]), "note": q.get("i", ""),
                              "day_complete": len(pending) == 1})



# --------------------------------------------------- KUNLIK SOVG'A (YANGI YIL QUTILARI)
GIFT_BOXES = 6                         # qutilar soni
GIFT_FIXED = {0: 3, 10: 1, 5: 2}       # {tanga: nechta qutida}
GIFT_REST_PRIZE = 2                    # qolgan (yuqorida sanalmagan) qutilarda shuncha tanga
assert sum(GIFT_FIXED.values()) <= GIFT_BOXES, "GIFT_FIXED yig'indisi qutilar sonidan oshmasligi kerak"
_GIFT_RNG = random.SystemRandom()      # oldindan aytib bo'lmaydigan tasodifiylik


def gift_layout() -> list:
    """Qutilar ichidagi tangalar: har safar yangi, tasodifiy joylashuv."""
    boxes = [p for p, n in GIFT_FIXED.items() for _ in range(n)]
    boxes += [GIFT_REST_PRIZE] * (GIFT_BOXES - len(boxes))
    _GIFT_RNG.shuffle(boxes)
    return boxes


def gift_day() -> str:
    return datetime.now(TZ).date().isoformat()


def gift_seconds_left() -> int:
    now = datetime.now(TZ)
    midnight = datetime.combine(now.date(), datetime.min.time(), tzinfo=TZ) + timedelta(days=1)
    return max(1, int((midnight - now).total_seconds()))


def gift_row(uid):
    return db.execute("SELECT * FROM gift_opens WHERE user_id=? AND day=?", (uid, gift_day())).fetchone()


def gift_view(uid, row=None):
    row = row or gift_row(uid)
    v = {"ok": True, "boxes": GIFT_BOXES, "opened": bool(row), "seconds_left": gift_seconds_left(),
         "total_won": db.execute("SELECT COALESCE(SUM(prize),0) FROM gift_opens WHERE user_id=?",
                                 (uid,)).fetchone()[0]}
    if row:
        v.update(box=row["box"], prize=row["prize"], layout=json.loads(row["layout"]))
    return v


async def api_gift_state(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    return web.json_response(gift_view(uid))


async def api_gift_open(request: web.Request):
    body, uid, err = await cw_ctx(request)
    if err:
        return web.json_response(err)
    try:
        box = int(body.get("box"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "bad_request"})
    if not 0 <= box < GIFT_BOXES:
        return web.json_response({"ok": False, "error": "bad_request"})
    layout = gift_layout()
    prize = layout[box]
    cur = db.execute("INSERT OR IGNORE INTO gift_opens(user_id, day, box, prize, layout, ts) VALUES(?,?,?,?,?,?)",
                     (uid, gift_day(), box, prize, json.dumps(layout), now_iso()))
    db.commit()
    if cur.rowcount == 0:
        return web.json_response({**gift_view(uid), "ok": False, "error": "already",
                                  "message": "Bugungi sovg'ani allaqachon ochgansiz. Ertaga yana urinib ko'ring!"})
    if prize > 0:
        add_coins(uid, prize, "gift")
    return web.json_response(gift_view(uid))


def build_web_app(bot) -> web.Application:
    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/logo", handle_logo)
    app.router.add_get("/world.json", handle_world)
    app.router.add_post("/api/geo/question", api_geo_question)
    app.router.add_post("/api/geo/answer", api_geo_answer)
    app.router.add_post("/api/me", api_me)
    app.router.add_post("/api/register", api_register)
    app.router.add_post("/api/question", api_question)
    app.router.add_post("/api/answer", api_answer)
    app.router.add_post("/api/top", api_top)
    app.router.add_post("/api/test", api_test)
    app.router.add_post("/api/test/answer", api_test_answer)
    app.router.add_post("/api/game/state", api_game_state)
    app.router.add_post("/api/game/new", api_game_new)
    app.router.add_post("/api/game/move", api_game_move)
    app.router.add_post("/api/game/resign", api_game_resign)
    app.router.add_post("/api/mq/state", api_mq_state)
    app.router.add_post("/api/mq/answer", api_mq_answer)
    app.router.add_post("/api/gift/state", api_gift_state)
    app.router.add_post("/api/gift/open", api_gift_open)
    for name, fn in (("list", api_cw_list), ("get", api_cw_get), ("save", api_cw_save),
                     ("check", api_cw_check), ("hint", api_cw_hint)):
        app.router.add_post(f"/api/cw/{name}", fn)
    for name, fn in (("active", api_pvp_active), ("find", api_pvp_find), ("cancel", api_pvp_cancel),
                     ("invite", api_pvp_invite), ("join", api_pvp_join), ("state", api_pvp_state),
                     ("move", api_pvp_move), ("resign", api_pvp_resign)):
        app.router.add_post(f"/api/pvp/{name}", fn)
    return app


# ------------------------------------------------------------------- BOT
def open_kb():
    rows = []
    if WEBAPP_URL:
        rows.append([InlineKeyboardButton(text="🎮 O'yinni ochish", web_app=WebAppInfo(url=WEBAPP_URL))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    ref = None
    if command.args and command.args.startswith("ref_"):
        try:
            ref = int(command.args[4:])
        except ValueError:
            ref = None
    ensure_user(message.from_user.id, message.from_user.username, ref)
    if WEBAPP_URL and command.args and command.args.startswith("g_") and command.args[2:].isdigit():
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="⚔️ O'yinga qo'shilish",
            web_app=WebAppInfo(url=f"{WEBAPP_URL}/?join={command.args[2:]}"))]])
        await message.answer("Do'stingiz sizni shaxmat/shashka o'yiniga chaqirdi! ⚔️\n"
                             "Qo'shilish uchun pastdagi tugmani bosing 👇", reply_markup=kb)
        return
    if WEBAPP_URL:
        text = ("Assalomu alaykum! 👋\n\nQishki ta'til zakovat tanlovi ilovasiga xush kelibsiz.\n"
                "Har kuni 10 ta savol, tangalar va umumiy reyting sizni kutmoqda.\n\n"
                "Boshlash uchun pastdagi tugmani bosing 👇")
    else:
        text = "Ilova manzili hali sozlanmagan. Administratorga murojaat qiling."
    await message.answer(text, reply_markup=open_kb())


def is_admin(message: Message) -> bool:
    return message.from_user.id in ADMIN_IDS


@router.message(Command("stat"))
async def cmd_stat(message: Message):
    if not is_admin(message):
        return
    users = db.execute("SELECT COUNT(*) FROM users WHERE registered=1").fetchone()[0]
    day = today_day()
    today = db.execute("SELECT COUNT(DISTINCT user_id) FROM answers WHERE day=?", (day,)).fetchone()[0]
    full = db.execute("SELECT COUNT(*) FROM daily_done WHERE day=?", (day,)).fetchone()[0]
    await message.answer(f"👤 Ro'yxatdan o'tganlar: {users}\n📅 Bugungi kun: {day}\n"
                         f"🎯 Bugun o'ynaganlar: {today}\n✅ Bugun hammasini yechganlar: {full}")


@router.message(Command("export"))
async def cmd_export(message: Message):
    if not is_admin(message):
        return
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["orin", "ism_familiya", "maktab", "sinf", "tanga", "username", "user_id"])
    for i, r in enumerate(leaderboard(), 1):
        w.writerow([i, r["full_name"], r["school"], r["grade"], r["coins"],
                    r["username"] or "", r["user_id"]])
    await message.answer_document(
        BufferedInputFile(buf.getvalue().encode("utf-8-sig"), filename="reyting.csv"))


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, command: CommandObject):
    if not is_admin(message):
        return
    if not command.args:
        await message.answer("Foydalanish: /broadcast xabar matni")
        return
    ids = [r[0] for r in db.execute("SELECT user_id FROM users WHERE registered=1")]
    sent = 0
    for uid in ids:
        try:
            await message.bot.send_message(uid, command.args, reply_markup=open_kb())
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await message.answer(f"Yuborildi: {sent}/{len(ids)}")


@router.message()
async def fallback(message: Message):
    await message.answer("O'yinni ochish uchun pastdagi tugmani bosing 👇", reply_markup=open_kb())


# ---------------------------------------------------------------- ISHGA TUSHIRISH
async def main():
    global BOT_USERNAME
    bot = Bot(BOT_TOKEN)
    BOT_USERNAME = (await bot.get_me()).username

    runner = web.AppRunner(build_web_app(bot))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logging.info("Veb-server ishga tushdi: port %s | WEBAPP_URL=%s", PORT, WEBAPP_URL or "(yo'q)")

    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="🎮 O'ynash", web_app=WebAppInfo(url=WEBAPP_URL)))
        except Exception:
            logging.exception("Menyu tugmasini o'rnatib bo'lmadi")

    dp = Dispatcher()
    dp.include_router(router)
    logging.info("Bot ishga tushdi: @%s | savollar: %d | kunlar: %d",
                 BOT_USERNAME, len(QUESTIONS), TOTAL_DAYS)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
