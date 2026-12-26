"""Sinf testi (mini ilova ichida)."""
import random
from datetime import datetime, timedelta, timezone

from savollar import SAVOLLAR

TANGA, SONI = 2, 10
TOSHKENT = timezone(timedelta(hours=5))
db = add_coins = None


def sozla(baza, tanga_qoshish):
    global db, add_coins
    db, add_coins = baza, tanga_qoshish
    db.execute("""CREATE TABLE IF NOT EXISTS test_oyin(
        id INTEGER PRIMARY KEY, guruh TEXT, kun INTEGER DEFAULT 0,
        savol INTEGER DEFAULT 0, tanga INTEGER DEFAULT 0, tugagan TEXT DEFAULT '')""")
    db.commit()


def bugun():
    return datetime.now(TOSHKENT).date().isoformat()


def qator(uid):
    return db.execute("SELECT guruh,kun,savol,tanga,tugagan FROM test_oyin WHERE id=?", (uid,)).fetchone()


def holat(uid, guruh=None):
    if guruh in SAVOLLAR:
        db.execute("INSERT OR IGNORE INTO test_oyin(id,guruh) VALUES(?,?)", (uid, guruh))
        db.commit()
    h = qator(uid)
    if not h:
        return {"ok": True, "status": "guruh"}
    guruh, kun, n, tanga, tugagan = h
    res = {"ok": True, "guruh": guruh, "kun": kun + 1, "idx": n + 1, "total": SONI, "tanga": tanga}
    if n == 0 and tugagan == bugun():
        return {**res, "status": "ertaga" if kun < len(SAVOLLAR[guruh]) else "tugadi"}
    if kun >= len(SAVOLLAR[guruh]):
        return {**res, "status": "tugadi"}
    savol, *javoblar = SAVOLLAR[guruh][kun][n]
    random.shuffle(javoblar)
    return {**res, "status": "savol", "text": savol, "options": javoblar}


def javob(uid, kun, idx, matn):
    h = qator(uid)
    if not h or (h[1] + 1, h[2] + 1) != (kun, idx) or h[1] >= len(SAVOLLAR[h[0]]):
        return {"ok": False, "error": "stale"}
    togri_javob = SAVOLLAR[h[0]][h[1]][h[2]][1]
    togri = matn == togri_javob
    yangi_kun, yangi_n, tugagan = h[1], h[2] + 1, h[4]
    if yangi_n == SONI:
        yangi_kun, yangi_n, tugagan = h[1] + 1, 0, bugun()
    db.execute("UPDATE test_oyin SET kun=?,savol=?,tanga=tanga+?,tugagan=? WHERE id=?",
               (yangi_kun, yangi_n, TANGA if togri else 0, tugagan, uid))
    db.commit()
    if togri:
        add_coins(uid, TANGA, "test")
    return {"ok": True, "correct": togri, "right_answer": togri_javob, "gained": TANGA if togri else 0}
