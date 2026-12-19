"""
Zakovat boti: maktab o'quvchilari uchun qishki ta'til intellektual o'yini.
Python 3.10+, aiogram 3.x
"""
import asyncio
import csv
import io
import logging
import os
import re
import sqlite3
import unicodedata
from datetime import datetime, date
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardButton,
    InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup,
)

load_dotenv()

# ----------------------------------------------------------------- SOZLAMALAR
BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL = os.environ["CHANNEL"]                      # masalan: @kanal_nomi
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
START_DATE = date.fromisoformat(os.environ["START_DATE"])   # 1-kun sanasi: 2026-12-22
CSV_PATH = os.getenv("CSV_PATH", "zakovat_savollar_10kun.csv")
DB_PATH = os.getenv("DB_PATH", "zakovat.db")
TZ = ZoneInfo("Asia/Tashkent")

COIN_CORRECT = 1      # har bir to'g'ri javob
COIN_STREAK = 2       # ketma-ket kunlar uchun kunlik bonus (2-kundan boshlab)
COIN_REFERRAL = 5     # do'st taklif qilgani uchun
PAGE_SIZE = 10

BTN_PLAY = "🎯 Bugungi o'yin"
BTN_TOP = "🏆 Reyting"
BTN_ME = "📊 Mening hisobim"
BTN_INVITE = "👥 Do'st taklif qilish"
MENU_TEXTS = {BTN_PLAY, BTN_TOP, BTN_ME, BTN_INVITE}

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
    """Tahrirlash masofasi (faqat 0, 1 yoki 2+ qaytaradi)."""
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


# ----------------------------------------------------------- KLAVIATURALAR
def menu_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_PLAY)],
                  [KeyboardButton(text=BTN_TOP), KeyboardButton(text=BTN_ME)],
                  [KeyboardButton(text=BTN_INVITE)]],
        resize_keyboard=True)


def sub_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Kanalga obuna bo'lish",
                              url=f"https://t.me/{CHANNEL.lstrip('@')}")],
        [InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="check_sub")],
    ])


SUB_TEXT = ("Botdan foydalanish uchun avval kanalimizga obuna bo'ling, "
            "so'ng «Obunani tekshirish» tugmasini bosing 👇")


async def is_subscribed(bot: Bot, uid: int) -> bool:
    try:
        m = await bot.get_chat_member(CHANNEL, uid)
        return m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR,
                            ChatMemberStatus.CREATOR)
    except Exception:
        logging.exception("Obunani tekshirib bo'lmadi (bot kanalda admin ekanini tekshiring)")
        return False


class Reg(StatesGroup):
    name = State()
    school = State()
    grade = State()


async def require_access(message: Message) -> bool:
    uid = message.from_user.id
    if not await is_subscribed(message.bot, uid):
        await message.answer(SUB_TEXT, reply_markup=sub_kb())
        return False
    u = get_user(uid)
    if not u or not u["registered"]:
        await message.answer("Avval ro'yxatdan o'ting: /start ni bosing.")
        return False
    return True


# -------------------------------------------------------- START / RO'YXAT
async def after_sub(bot: Bot, chat_id: int, uid: int, state: FSMContext):
    u = get_user(uid)
    if u and u["registered"]:
        await bot.send_message(chat_id, "Asosiy menyu 👇", reply_markup=menu_kb())
        return
    await state.set_state(Reg.name)
    await bot.send_message(
        chat_id, "Xush kelibsiz! Ro'yxatdan o'tamiz.\n\nIsm va familiyangizni yozing "
                 "(masalan: Aliyev Vali):")


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    ref = None
    if command.args and command.args.startswith("ref_"):
        try:
            ref = int(command.args[4:])
        except ValueError:
            ref = None
    ensure_user(uid, message.from_user.username, ref)
    if not await is_subscribed(message.bot, uid):
        await message.answer(SUB_TEXT, reply_markup=sub_kb())
        return
    await after_sub(message.bot, message.chat.id, uid, state)


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    if not await is_subscribed(cb.bot, uid):
        await cb.answer("Siz hali kanalga obuna bo'lmagansiz ❗", show_alert=True)
        return
    ensure_user(uid, cb.from_user.username)
    await cb.answer("Obuna tasdiqlandi ✅")
    try:
        await cb.message.delete()
    except Exception:
        pass
    await after_sub(cb.bot, cb.message.chat.id, uid, state)


@router.message(Reg.name, F.text)
async def reg_name(message: Message, state: FSMContext):
    t = message.text.strip()
    if len(t.split()) < 2 or len(t) > 60:
        await message.answer("Iltimos, ism va familiyani to'liq yozing (masalan: Aliyev Vali).")
        return
    await state.update_data(name=t)
    await state.set_state(Reg.school)
    await message.answer("Maktab raqamingizni faqat raqamda yozing (masalan: 36):")


@router.message(Reg.school, F.text)
async def reg_school(message: Message, state: FSMContext):
    t = message.text.strip()
    if not t.isdigit() or not (1 <= int(t) <= 999):
        await message.answer("Maktab raqamini faqat raqamda yozing, masalan: 36")
        return
    await state.update_data(school=int(t))
    await state.set_state(Reg.grade)
    await message.answer("Sinfingizni yozing (masalan: 9-A):")


@router.message(Reg.grade, F.text)
async def reg_grade(message: Message, state: FSMContext):
    t = message.text.strip().upper()
    if not (1 <= len(t) <= 8):
        await message.answer("Sinfni qisqa yozing, masalan: 9-A")
        return
    data = await state.get_data()
    uid = message.from_user.id
    db.execute("UPDATE users SET full_name=?, school=?, grade=?, username=?, registered=1 "
               "WHERE user_id=?",
               (data["name"], data["school"], t, message.from_user.username, uid))
    db.commit()
    await state.clear()

    u = get_user(uid)
    inviter = u["referrer_id"]
    if inviter and not db.execute("SELECT 1 FROM referrals WHERE invitee_id=?", (uid,)).fetchone():
        db.execute("INSERT INTO referrals(invitee_id, inviter_id) VALUES(?,?)", (uid, inviter))
        db.commit()
        add_coins(inviter, COIN_REFERRAL, "referral")
        try:
            await message.bot.send_message(
                inviter, f"🎉 Do'stingiz {data['name']} qo'shildi! Sizga +{COIN_REFERRAL} 🪙 berildi.")
        except Exception:
            pass

    await message.answer(
        "✅ Ro'yxatdan o'tdingiz!\n\n"
        f"📋 Qoidalar:\n"
        f"• {TOTAL_DAYS} kun davomida har kuni {len(DAYS[1])} tadan savol.\n"
        f"• Har bir to'g'ri javob: +{COIN_CORRECT} 🪙\n"
        f"• Har kuni to'xtovsiz qatnashsangiz (2-kundan boshlab): +{COIN_STREAK} 🪙 bonus\n"
        f"• Do'st taklif qilsangiz: +{COIN_REFERRAL} 🪙\n\n"
        "Boshlash uchun «🎯 Bugungi o'yin» tugmasini bosing.",
        reply_markup=menu_kb())


# --------------------------------------------------------------- O'YIN
async def send_next(bot: Bot, chat_id: int, uid: int):
    day = today_day()
    if day < 1:
        await bot.send_message(
            chat_id, f"⏳ Tanlov {START_DATE.strftime('%d.%m.%Y')} sanada boshlanadi. Kuting!")
        return
    if day > TOTAL_DAYS:
        await bot.send_message(chat_id, "🏁 Tanlov yakunlandi. Natijalarni «🏆 Reyting» da ko'ring.")
        return
    qids = DAYS[day]
    answered = {r["qid"] for r in db.execute(
        "SELECT qid FROM answers WHERE user_id=? AND day=?", (uid, day))}
    pending = [q for q in qids if q not in answered]
    if not pending:
        db.execute("UPDATE users SET active_qid=NULL WHERE user_id=?", (uid,))
        db.commit()
        await bot.send_message(
            chat_id, f"✅ Bugungi {len(qids)} ta savolning hammasini yechdingiz!\n"
                     "Ertaga yangi savollar bilan kutamiz 👋")
        return
    qid = pending[0]
    db.execute("UPDATE users SET active_qid=? WHERE user_id=?", (qid, uid))
    db.commit()
    await bot.send_message(
        chat_id,
        f"📅 {day}-kun | {len(answered) + 1}/{len(qids)}-savol\n\n"
        f"{QUESTIONS[qid]['text']}\n\n✍️ Javobingizni yozib yuboring.")


@router.message(F.text == BTN_PLAY)
async def btn_play(message: Message, state: FSMContext):
    await state.clear()
    if not await require_access(message):
        return
    await send_next(message.bot, message.chat.id, message.from_user.id)


def streak_len(uid: int, day: int) -> int:
    n = 0
    while day >= 1 and db.execute(
            "SELECT 1 FROM daily_done WHERE user_id=? AND day=?", (uid, day)).fetchone():
        n += 1
        day -= 1
    return n


@router.message(StateFilter(None), F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def on_answer(message: Message):
    uid = message.from_user.id
    u = get_user(uid)
    if not u or not u["registered"]:
        await message.answer("Boshlash uchun /start ni bosing.")
        return
    qid = u["active_qid"]
    if not qid:
        await message.answer("Menyudan tanlang 👇", reply_markup=menu_kb())
        return
    if not await is_subscribed(message.bot, uid):
        await message.answer(SUB_TEXT, reply_markup=sub_kb())
        return

    q = QUESTIONS[qid]
    day = today_day()
    if q["day"] != day:
        db.execute("UPDATE users SET active_qid=NULL WHERE user_id=?", (uid,))
        db.commit()
        await message.answer("Bu savolning vaqti o'tgan. Bugungi savollarga o'tamiz 👇")
        await send_next(message.bot, message.chat.id, uid)
        return

    ok = is_correct(message.text, q["key"])
    cur = db.execute("INSERT OR IGNORE INTO answers(user_id, qid, day, correct, answer, ts) "
                     "VALUES(?,?,?,?,?,?)",
                     (uid, qid, day, int(ok), message.text[:300], now_iso()))
    db.execute("UPDATE users SET active_qid=NULL WHERE user_id=?", (uid,))
    db.commit()
    if cur.rowcount == 0:
        await send_next(message.bot, message.chat.id, uid)
        return

    if ok:
        add_coins(uid, COIN_CORRECT, "correct", day)
        reply = f"✅ To'g'ri! +{COIN_CORRECT} 🪙"
    else:
        reply = f"❌ Noto'g'ri.\nTo'g'ri javob: {q['answer']}"
    if q["note"]:
        reply += f"\n\nℹ️ {q['note']}"
    await message.answer(reply)

    done = db.execute("SELECT COUNT(*), COALESCE(SUM(correct),0) FROM answers "
                      "WHERE user_id=? AND day=?", (uid, day)).fetchone()
    if done[0] >= len(DAYS[day]):
        db.execute("INSERT OR IGNORE INTO daily_done(user_id, day) VALUES(?,?)", (uid, day))
        db.commit()
        summary = f"🎉 {day}-kun yakunlandi!\nNatija: {done[1]}/{len(DAYS[day])} to'g'ri."
        if db.execute("SELECT 1 FROM daily_done WHERE user_id=? AND day=?",
                      (uid, day - 1)).fetchone():
            add_coins(uid, COIN_STREAK, "streak", day)
            summary += (f"\n🔥 {streak_len(uid, day)} kun ketma-ket! "
                        f"Bonus: +{COIN_STREAK} 🪙")
        summary += f"\n💰 Jami: {total_coins(uid)} 🪙"
        await message.answer(summary)
        return
    await send_next(message.bot, message.chat.id, uid)


# ------------------------------------------------------------- REYTING
def render_top(rows, page: int, uid: int):
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    lines = [f"🏆 Umumiy reyting ({len(rows)} ta ishtirokchi)\n"]
    start = page * PAGE_SIZE
    for i, r in enumerate(rows[start:start + PAGE_SIZE], start=start + 1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        mark = " 👈" if r["user_id"] == uid else ""
        lines.append(f"{medal} {r['full_name']} — {r['school']}-maktab, {r['grade']} — "
                     f"{r['coins']} 🪙{mark}")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"top:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"top:{page + 1}"))
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[nav])


@router.message(F.text == BTN_TOP)
@router.message(Command("top"))
async def btn_top(message: Message, state: FSMContext):
    await state.clear()
    if not await require_access(message):
        return
    text, kb = render_top(leaderboard(), 0, message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("top:"))
async def cb_top(cb: CallbackQuery):
    page = int(cb.data.split(":")[1])
    text, kb = render_top(leaderboard(), page, cb.from_user.id)
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass
    await cb.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.message(F.text == BTN_ME)
@router.message(Command("mening_hisobim"))
async def btn_me(message: Message, state: FSMContext):
    await state.clear()
    if not await require_access(message):
        return
    uid = message.from_user.id
    rows = leaderboard()
    rank = next((i for i, r in enumerate(rows, 1) if r["user_id"] == uid), None)
    day = today_day()
    today_line = ""
    if 1 <= day <= TOTAL_DAYS:
        n = db.execute("SELECT COUNT(*) FROM answers WHERE user_id=? AND day=?",
                       (uid, day)).fetchone()[0]
        today_line = f"\n📅 Bugun: {n}/{len(DAYS[day])} savol yechildi"
    invited = db.execute("SELECT COUNT(*) FROM referrals WHERE inviter_id=?", (uid,)).fetchone()[0]
    await message.answer(
        f"📊 Sizning hisobingiz\n\n💰 Tangalar: {total_coins(uid)} 🪙\n"
        f"🏅 O'rningiz: {rank}-o'rin ({len(rows)} ta ishtirokchidan)"
        f"{today_line}\n👥 Taklif qilgan do'stlar: {invited}")


@router.message(F.text == BTN_INVITE)
async def btn_invite(message: Message, state: FSMContext):
    await state.clear()
    if not await require_access(message):
        return
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{message.from_user.id}"
    await message.answer(
        f"👥 Do'stlaringizni taklif qiling! Har bir do'st uchun +{COIN_REFERRAL} 🪙.\n\n"
        f"Sizning shaxsiy havolangiz:\n{link}\n\n"
        "Do'stingiz havola orqali kirib, obuna bo'lib, ro'yxatdan o'tgach tanga hisoblanadi.")


# --------------------------------------------------------------- ADMIN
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
            await message.bot.send_message(uid, command.args)
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await message.answer(f"Yuborildi: {sent}/{len(ids)}")


@router.message(StateFilter(None), ~F.text)
async def other(message: Message):
    await message.answer("Iltimos, matn ko'rinishida yozing yoki menyudan tanlang 👇",
                         reply_markup=menu_kb())


# ---------------------------------------------------------------- ISHGA TUSHIRISH
async def main():
    global BOT_USERNAME
    bot = Bot(BOT_TOKEN)
    BOT_USERNAME = (await bot.get_me()).username
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    logging.info("Bot ishga tushdi: @%s | savollar: %d | kunlar: %d",
                 BOT_USERNAME, len(QUESTIONS), TOTAL_DAYS)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
