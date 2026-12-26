"""Test o'yini (aiogram 3). Ulash: sozla(db, add_coins); dp.include_router(oyin_router)"""
import random
from datetime import datetime, timedelta, timezone

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from savollar import SAVOLLAR

TANGA, KUNLAR, SONI = 2, 10, 10
TOSHKENT = timezone(timedelta(hours=5))
oyin_router = Router()
db = None
add_coins = None


def sozla(baza, tanga_qoshish):
    """Botning bazasi va tanga tizimiga ulash."""
    global db, add_coins
    db, add_coins = baza, tanga_qoshish
    db.execute("""CREATE TABLE IF NOT EXISTS test_oyin(
        id INTEGER PRIMARY KEY, guruh TEXT, kun INTEGER DEFAULT 0,
        savol INTEGER DEFAULT 0, tanga INTEGER DEFAULT 0, tugagan TEXT DEFAULT '')""")
    db.commit()


def bugun():
    return datetime.now(TOSHKENT).date().isoformat()


def holat(uid):
    return db.execute("SELECT guruh,kun,savol,tanga,tugagan FROM test_oyin WHERE id=?", (uid,)).fetchone()


def tugmalar(juftlar):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d)] for t, d in juftlar])


async def savol_yubor(message: Message, uid: int):
    guruh, kun, n, tanga, tugagan = holat(uid)
    if kun >= KUNLAR:
        return await message.answer(f"🏁 O'yin tugadi! Jami: {tanga} tanga.")
    if n == 0 and tugagan == bugun():
        return await message.answer(f"✅ Bugungi savollar tugadi. Ertaga keling!\n💰 {tanga} tanga")
    if kun >= len(SAVOLLAR[guruh]):
        return await message.answer("⏳ Keyingi kun savollari hali qo'shilmagan.")
    savol, *javoblar = SAVOLLAR[guruh][kun][n]
    tartib = random.sample(range(4), 4)
    await message.answer(
        f"📅 {kun + 1}-kun, {n + 1}/{SONI}-savol\n\n{savol}",
        reply_markup=tugmalar([(javoblar[i], f"oj:{kun}:{n}:{i}") for i in tartib]))


@oyin_router.message(Command("test"))
async def boshla(message: Message):
    uid = message.from_user.id
    if holat(uid):
        return await savol_yubor(message, uid)
    await message.answer("Sinfingizni tanlang (keyin o'zgartirib bo'lmaydi):", reply_markup=tugmalar(
        [("7-9 sinf", "og:7-9"), ("10-11 sinf", "og:10-11")]))


@oyin_router.callback_query(F.data.startswith("og:"))
async def guruh_tanlash(call: CallbackQuery):
    uid = call.from_user.id
    db.execute("INSERT OR IGNORE INTO test_oyin(id,guruh) VALUES(?,?)", (uid, call.data[3:]))
    db.commit()
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await savol_yubor(call.message, uid)


@oyin_router.callback_query(F.data.startswith("oj:"))
async def javob(call: CallbackQuery):
    uid = call.from_user.id
    kun, n, tanlov = map(int, call.data.split(":")[1:])
    h = holat(uid)
    if not h or (h[1], h[2]) != (kun, n):  # eski yoki ikki marta bosilgan tugma
        return await call.answer("Bu savolga javob berilgan.")
    togri = tanlov == 0
    yangi_kun, yangi_n, tugagan = kun, n + 1, h[4]
    if yangi_n == SONI:
        yangi_kun, yangi_n, tugagan = kun + 1, 0, bugun()
    db.execute("UPDATE test_oyin SET kun=?,savol=?,tanga=tanga+?,tugagan=? WHERE id=?",
               (yangi_kun, yangi_n, TANGA if togri else 0, tugagan, uid))
    db.commit()
    if togri:
        add_coins(uid, TANGA, "test")
    natija = f"✅ To'g'ri! +{TANGA} tanga" if togri else f"❌ Xato. To'g'ri javob: {SAVOLLAR[h[0]][kun][n][1]}"
    await call.answer()
    await call.message.edit_text(f"{call.message.text}\n\n{natija}")
    await savol_yubor(call.message, uid)


@oyin_router.callback_query(F.data == "test_boshlash")
async def tugma_orqali(call: CallbackQuery):
    await call.answer()
    uid = call.from_user.id
    if holat(uid):
        return await savol_yubor(call.message, uid)
    await call.message.answer("Sinfingizni tanlang (keyin o'zgartirib bo'lmaydi):", reply_markup=tugmalar(
        [("7-9 sinf", "og:7-9"), ("10-11 sinf", "og:10-11")]))
