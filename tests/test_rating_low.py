"""Низкий рейтинг: окно 50 оценок, подсказка, сигнал модератору, /rating: python tests/test_rating_low.py ."""
import asyncio, os, sys, time
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "."); os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0")
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
import core.config as cfg

class Fake:
    platform = "tg"
    def __init__(s): s.got = []
    async def deliver(s, ext, msg): return True
    async def system(s, ext, ev, text): s.got.append((ext, ev, text)); return True
    async def ask_rating(s, *a): return True

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore()); tg = Fake(); svc.register(tg)
    reports = []
    async def an(rid, reporter, reported, buf): reports.append((reporter, reported))
    svc.admin_notify = an
    await db.accept_privacy("tg:x"); await db.set_age("tg:x", 20)

    async def vote(v):
        # как настоящая оценка через rate(): заводим «диалог» и оцениваем
        svc.pending_ratings[(len(tg.got) + int(time.time() * 1000) % 100000, "tg:r")] = ("tg:x", time.time())
        key = list(svc.pending_ratings)[-1]
        assert await svc.rate("tg:r", key[0], v)
    warns = lambda: [t for (e, ev, t) in tg.got if e == "x" and ev == "rating_low"]

    # 4 оценки — ещё новенькая, ничего не происходит
    for _ in range(4): await vote(-1)
    assert await svc.rating_pct("tg:x") is None and not warns()
    # 5-я — рейтинг 0% → одна подсказка
    await vote(-1); assert await svc.rating_pct("tg:x") == 0 and len(warns()) == 1
    await vote(-1); assert len(warns()) == 1                      # повторно не пишем
    # 20+ оценок и < 20% → один сигнал модератору
    for _ in range(14): await vote(-1)
    assert reports == [(cfg.RATING_REPORTER, "tg:x")], reports
    await vote(-1); assert len(reports) == 1
    # исправляется: последние 50 хороших вытесняют старые плохие
    for _ in range(50): await vote(1)
    assert await svc.rating_pct("tg:x") == 100
    assert await db.rating_of("tg:x") == (50, 21)                # за всё время плохие остались
    u = await db.get_user("tg:x"); assert u["low_rating_warned"] == 0 and u["low_rating_flagged"] == 0
    # снова упал — подсказка придёт ещё раз
    for _ in range(30): await vote(-1)
    assert await svc.rating_pct("tg:x") == 40 and len(warns()) == 2
    # /rating
    text = await svc.rating_info("tg:x")
    assert "40%" in text and "👍 20 / 👎 30" in text and "👍 50 / 👎 51" in text and "фильтром 50%+" in text, text
    print("RATING LOW OK"); await db.conn.close()
asyncio.run(main())
