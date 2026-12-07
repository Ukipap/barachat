"""Рейтинг при соединении, фильтр 50%+/80%+ и премиум: python tests/test_rating_filter.py ."""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "."); os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0")
from core.db import DB; from core.media import MediaStore; from core.service import ChatService

class Fake:
    platform = "tg"
    def __init__(s): s.got = []
    async def deliver(s, ext, msg): return True
    async def system(s, ext, ev, text): s.got.append((ext, ev, text)); return True
    async def ask_rating(s, *a): return True

async def votes(db, uid, up, down):
    for i in range(up): await db.add_rating(f"tg:v{i}", uid, 1)
    for i in range(down): await db.add_rating(f"tg:w{i}", uid, -1)

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore()); tg = Fake(); svc.register(tg)
    for u in ("tg:me", "tg:good", "tg:mid", "tg:bad", "tg:new"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    await votes(db, "tg:good", 9, 1)     # 90%
    await votes(db, "tg:mid", 6, 4)      # 60%
    await votes(db, "tg:bad", 2, 8)      # 20%
    await votes(db, "tg:new", 1, 1)      # 2 оценки — новенькая
    assert await svc.rating_pct("tg:good") == 90 and await svc.rating_pct("tg:new") is None

    # рейтинг собеседницы в сообщении о соединении
    await svc.search("tg:good"); await svc.search("tg:me")
    matched = [t for (e, ev, t) in tg.got if e == "me" and ev == "matched"][-1]
    assert "⭐ Рейтинг 90% (9 👍)" in matched, matched
    other = [t for (e, ev, t) in tg.got if e == "good" and ev == "matched"][-1]
    assert "Новенькая" in other, other
    await svc.stop("tg:me")

    async def who_matches(min_rating_user_first):
        """tg:me с фильтром ищет: по очереди пробуем кандидатов, кто из них соединится."""
        got = []
        for cand in ("tg:bad", "tg:mid", "tg:good", "tg:new"):
            await svc.search(cand)
            if await svc.search("tg:me") == "matched":
                got.append(cand); await svc.stop("tg:me")
            else:
                await svc.stop("tg:me"); await svc.stop(cand)
        return got

    # без фильтра — все
    assert await who_matches(0) == ["tg:bad", "tg:mid", "tg:good", "tg:new"]
    # 50%+ бесплатно
    assert await svc.set_min_rating("tg:me", 50)
    assert await who_matches(50) == ["tg:mid", "tg:good", "tg:new"]
    # 80%+ без премиума — нельзя
    assert not await svc.set_min_rating("tg:me", 80)
    assert any(ev == "rating_premium_only" for (e, ev, t) in tg.got if e == "me")
    # премиум → 80%+ можно
    await svc.grant_premium("tg:me", 30); assert await svc.is_premium("tg:me")
    assert await svc.set_min_rating("tg:me", 80)
    assert await who_matches(80) == ["tg:good", "tg:new"]
    # фильтр работает в обе стороны: у good фильтр 80%, а у tg:bad рейтинг 20% — не соединяем
    await svc.set_min_rating("tg:me", 0); await svc.grant_premium("tg:good", 1); await svc.set_min_rating("tg:good", 80)
    await svc.search("tg:good"); assert await svc.search("tg:bad") == "searching"
    await svc.stop("tg:good"); await svc.stop("tg:bad")
    # премиум закончился — 80% превращается в 50%
    await db.set_int("tg:me", "premium_until", 1); await db.set_int("tg:me", "min_rating", 80)
    assert await svc.effective_min_rating("tg:me") == 50
    p = await svc.profile("tg:me"); assert p["min_rating"] == 50 and not p["premium"]
    print("RATING FILTER OK"); await db.conn.close()
asyncio.run(main())
