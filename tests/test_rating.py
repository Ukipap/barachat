"""Тест оценок после диалога: python tests/test_rating.py ."""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1]); os.chdir(sys.argv[1])
os.environ["BOT_TOKEN"] = ""; os.environ["REQUIRE_VERIFICATION"] = "0"
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg

class Fake:
    def __init__(s, platform): s.platform = platform; s.got = []
    async def deliver(s, ext, msg): s.got.append(("msg", ext, msg.text)); return True
    async def system(s, ext, ev, text): s.got.append(("sys", ext, ev)); return True
    async def ask_rating(s, ext, did, text): s.got.append(("rate", ext, did)); return True

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    tg = Fake("tg"); app = Fake("app"); svc.register(tg); svc.register(app)
    for u, age in (("tg:1", 20), ("app:x", 22), ("tg:3", 25)):
        await db.accept_privacy(u); await db.set_age(u, age)
    rates = lambda t: [g for g in t.got if g[0] == "rate"]

    # 1) пустой диалог — никто не оценивает
    await svc.search("tg:1"); assert await svc.search("app:x") == "matched"
    await svc.stop("tg:1"); assert not rates(tg) and not rates(app)

    # 2) пишет только tg:1 → оценить может только app:x
    await svc.search("tg:1"); await svc.search("app:x")
    await svc.relay("tg:1", Msg("text", "привет"))
    await svc.next("app:x")
    assert len(rates(app)) == 1 and not rates(tg)
    did = rates(app)[0][2]
    assert await svc.rate("tg:1", did, 1) is False          # чужая оценка не принимается
    assert await svc.rate("app:x", did, -1) is True
    assert await svc.rate("app:x", did, -1) is False        # второй раз нельзя
    assert await db.rating_of("tg:1") == (0, 1)

    # 3) оба писали → оценивают оба; диалог через «следующий» соединяет с новой
    await svc.stop("app:x"); await svc.search("tg:1"); await svc.search("tg:3")
    await svc.relay("tg:1", Msg("text", "хай")); await svc.relay("tg:3", Msg("text", "привет"))
    await svc.stop("tg:3")
    r = [g for g in rates(tg) if g[1] in ("1", "3")]
    assert {g[1] for g in r} == {"1", "3"}, r
    did2 = r[0][2]
    assert await svc.rate("tg:1", did2, 1) and await svc.rate("tg:3", did2, 1)
    assert await db.rating_of("tg:3") == (1, 0) and await db.rating_of("tg:1") == (1, 1)

    # 4) жалоба — оценку не предлагаем
    before = len(rates(tg)) + len(rates(app))
    await svc.search("tg:1"); await svc.search("app:x")
    await svc.relay("tg:1", Msg("text", "гадость")); await svc.relay("app:x", Msg("text", "фу"))
    await svc.report("app:x")
    assert len(rates(tg)) + len(rates(app)) == before

    # 4b) жалоба ПОСЛЕ диалога: на прошлую собеседницу, один раз, не трогая новый диалог
    reports = []
    async def an(rid, reporter, reported, buf): reports.append((reporter, reported, len(buf)))
    svc.admin_notify = an
    await svc.search("tg:1"); await svc.search("tg:3")
    await svc.relay("tg:3", Msg("text", "гадость и ушла")); await svc.stop("tg:3")
    await svc.report("tg:1")                                   # /report после выхода
    assert reports[-1] == ("tg:1", "tg:3", 1), reports
    await svc.report("tg:1"); assert tg.got[-1] == ("sys", "1", "already_reported")
    # жалоба по кнопке из сообщения с оценкой, пока уже идёт новый диалог
    await svc.search("tg:1"); await svc.search("tg:3")
    await svc.relay("tg:3", Msg("text", "ещё гадость")); await svc.next("tg:3"); await svc.stop("tg:3")
    did = [g for g in rates(tg) if g[1] == "1"][-1][2]
    await svc.search("tg:1"); await svc.search("app:x")        # новый диалог tg:1 ↔ app:x
    assert svc.matcher.partner["tg:1"] == "app:x"
    await svc.report("tg:1", did)
    assert reports[-1][:2] == ("tg:1", "tg:3") and svc.in_chat("tg:1")   # новый диалог не оборван
    assert await svc.rate("tg:1", did, 1) is False                      # после жалобы оценка закрыта
    await svc.stop("tg:1")
    assert not svc.matcher.queue, svc.matcher.queue
    # окно истекло
    import core.config as cfg
    old = cfg.REPORT_WINDOW_SEC; cfg.REPORT_WINDOW_SEC = 0
    await svc.search("tg:1"); await svc.search("tg:3"); await svc.relay("tg:3", Msg("text", "x")); await svc.stop("tg:3")
    await asyncio.sleep(0.01); await svc.report("tg:1"); assert tg.got[-1] == ("sys", "1", "report_not_in_chat"), tg.got[-4:]
    cfg.REPORT_WINDOW_SEC = old

    # 5) user_info и удаление данных чистит оценки
    info = await svc.user_info("tg:1")
    assert info["likes"] == 1 and info["dislikes"] == 1 and info["reports"] == 1, info
    await svc.delete("tg:1"); assert await db.rating_of("tg:1") == (0, 0)
    print("RATING OK"); await db.conn.close()
asyncio.run(main())
