"""Достижения: python tests/test_achievements.py ."""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "."); os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0")
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg

class Fake:
    platform = "tg"
    def __init__(s): s.got = []
    async def deliver(s, ext, msg): return True
    async def system(s, ext, ev, text): s.got.append((ext, ev, text)); return True
    async def ask_rating(s, ext, did, text): s.got.append((ext, "rate", did)); return True

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore()); tg = Fake(); svc.register(tg)
    for u in ("tg:1", "tg:2"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    ach = lambda ext: [t for (e, ev, t) in tg.got if e == ext and ev == "achievement"]

    # диалог без ответа второй — не засчитывается
    await svc.search("tg:1"); await svc.search("tg:2")
    await svc.relay("tg:1", Msg("text", "привет")); await svc.stop("tg:1")
    assert (await db.metrics("tg:1"))["dialogs"] == 0 and not any("знакомство" in t for t in ach("1"))
    # обе писали — «👋 Первое знакомство» обеим; «📅» засчитан день, но до 7 далеко
    await svc.search("tg:1"); await svc.search("tg:2")
    await svc.relay("tg:1", Msg("text", "привет")); await svc.relay("tg:2", Msg("text", "хай")); await svc.stop("tg:2")
    assert any("Первое знакомство" in t for t in ach("1")) and any("Первое знакомство" in t for t in ach("2"))
    # 👍 → «💜 Первая симпатия» оцененной
    did = [x[2] for x in tg.got if x[0] == "2" and x[1] == "rate"][-1]
    await svc.rate("tg:2", did, 1)
    assert any("Первая симпатия" in t for t in ach("1"))
    # повторно не выдаётся
    n = len(ach("1")); await svc.check_achievements("tg:1"); assert len(ach("1")) == n
    # 100 сообщений → «✍️ Писательница»
    for i in range(3, 103):
        await db.incr("tg:1", "messages_count")
    await svc.check_achievements("tg:1"); assert any("Писательница" in t for t in ach("1"))
    # проверка → «✅ Настоящая»
    await db.set_verified("tg:2", True); await svc.check_achievements("tg:2")
    assert any("Настоящая" in t for t in ach("2"))
    # текст списка: полученные + прогресс
    text = await svc.achievements_text("tg:1")
    assert "Достижения: 3 из" in text and "Болтушка — 10 диалогов (1/10)" in text, text
    # активные дни: второй раз за день не считается
    assert not await db.touch_day("tg:1")
    print("ACHIEVEMENTS OK"); await db.conn.close()
asyncio.run(main())
