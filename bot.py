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
import re
import sqlite3
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from aiohttp import web
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, Router
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    MenuButtonWebApp, Message, WebAppInfo,
)

load_dotenv()

# ----------------------------------------------------------------- SOZLAMALAR
BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL"]                      # masalan: @kanal_nomi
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
TOP_PAGE = 20
INDEX_HTML = Path(__file__).with_name("index.html")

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


def streak_len(uid: int, day: int) -> int:
    n = 0
    while day >= 1 and db.execute(
            "SELECT 1 FROM daily_done WHERE user_id=? AND day=?", (uid, day)).fetchone():
        n += 1
        day -= 1
    return n


async def is_subscribed(bot: Bot, uid: int) -> bool:
    try:
        m = await bot.get_chat_member(CHANNEL, uid)
        return m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR,
                            ChatMemberStatus.CREATOR)
    except Exception:
        logging.exception("Obunani tekshirib bo'lmadi (bot kanalda admin ekanini tekshiring)")
        return False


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
    return {
        "ok": True, "uid": uid, "bot_username": BOT_USERNAME, "channel": CHANNEL.lstrip("@"),
        "registered": bool(u and u["registered"]),
        "name": (u["full_name"] if u and u["full_name"] else tu.get("first_name", "")),
        "school": u["school"] if u else None, "grade": u["grade"] if u else None,
        "coins": total_coins(uid), "rank": rank, "participants": len(rows),
        "day": day, "total_days": TOTAL_DAYS, "started": day >= 1, "finished": day > TOTAL_DAYS,
        "start_date": START_DATE.strftime("%d.%m.%Y"),
        "today_total": t_total, "today_answered": t_ans, "done_today": done_today,
        "streak": streak, "invited": invited,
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


async def access_error(request: web.Request, uid: int):
    if not await is_subscribed(request.app["bot"], uid):
        return {"ok": False, "error": "not_subscribed"}
    u = get_user(uid)
    if not u or not u["registered"]:
        return {"ok": False, "error": "not_registered"}
    return None


# ------------------------------------------------------------------- API
async def handle_index(request: web.Request):
    return web.FileResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})


async def handle_health(request: web.Request):
    return web.Response(text="ok")


async def api_me(request: web.Request):
    body, uid, tu = await read_ctx(request)
    state = build_state(uid, tu)
    state["subscribed"] = await is_subscribed(request.app["bot"], uid)
    return web.json_response(state)


async def api_register(request: web.Request):
    body, uid, tu = await read_ctx(request)
    if not await is_subscribed(request.app["bot"], uid):
        return web.json_response({"ok": False, "error": "not_subscribed"})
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


def build_web_app(bot) -> web.Application:
    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/me", api_me)
    app.router.add_post("/api/register", api_register)
    app.router.add_post("/api/question", api_question)
    app.router.add_post("/api/answer", api_answer)
    app.router.add_post("/api/top", api_top)
    return app


# ------------------------------------------------------------------- BOT
def open_kb():
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎮 O'yinni ochish", web_app=WebAppInfo(url=WEBAPP_URL))]])


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    ref = None
    if command.args and command.args.startswith("ref_"):
        try:
            ref = int(command.args[4:])
        except ValueError:
            ref = None
    ensure_user(message.from_user.id, message.from_user.username, ref)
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
