"""Приглашения, метки источников, /sources, /broadcast: python tests/test_referrals.py ."""
import asyncio, os, sys, datetime
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0", ADMIN_IDS="1")
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import Update, Message, Chat, User, MessageId
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg
from adapters.telegram_bot import TelegramTransport, build_router

calls = []
class S(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__; calls.append((name, method))
        if name == "GetMe":
            return User(id=123, is_bot=True, first_name="B", username="barachat_bot")
        if name in ("SendMessage", "CopyMessage") and getattr(method, "chat_id", None) == 66:
            raise TelegramForbiddenError(method=method, message="blocked")
        if name == "CopyMessage":
            return MessageId(message_id=1)
        if name in ("AnswerCallbackQuery", "EditMessageText"): return True
        return Message(message_id=len(calls), date=datetime.datetime.now(), chat=Chat(id=1, type="private"))
    async def stream_content(self, *a, **k): yield b""
    async def close(self): pass

def msg(n, uid, text): return Update(update_id=n, message={"message_id": n, "date": 0, "chat": {"id": uid, "type": "private"},
                                       "from": {"id": uid, "is_bot": False, "first_name": "U"}, "text": text})
def cb(n, uid, data): return Update(update_id=n, callback_query={"id": "q", "from": {"id": uid, "is_bot": False, "first_name": "U"},
    "chat_instance": "c", "data": data, "message": {"message_id": 5, "date": 0, "chat": {"id": uid, "type": "private"}, "text": "x"}})
texts_to = lambda chat: [c[1].text for c in calls if c[0] == "SendMessage" and c[1].chat_id == chat]

async def ready(db, u):
    await db.accept_privacy(u); await db.set_age(u, 20)

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=S()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))

    await dp.feed_update(bot, msg(1, 7, "/start tiktok"))                 # пришла из TikTok
    assert (await db.get_user("tg:7"))["source"] == "tiktok"
    await dp.feed_update(bot, msg(2, 7, "/invite"))
    assert "https://t.me/barachat_bot?start=ref_7" in texts_to(7)[-1]
    await dp.feed_update(bot, msg(3, 9, "/start ref_7"))                  # подруга по ссылке
    assert (await db.get_user("tg:9"))["referred_by"] == "tg:7"
    await dp.feed_update(bot, msg(4, 7, "/start ref_9"))                  # старую пользовательницу не переписать
    assert (await db.get_user("tg:7"))["referred_by"] is None
    await dp.feed_update(bot, msg(5, 10, "/start ref_10"))                # себя пригласить нельзя
    assert (await db.get_user("tg:10"))["referred_by"] is None
    await dp.feed_update(bot, msg(6, 11, "/start ref_999"))               # несуществующая приглашающая
    assert (await db.get_user("tg:11"))["referred_by"] is None

    for u in ("tg:7", "tg:9", "tg:10"): await ready(db, u)
    # переход по ссылке ещё не даёт премиум; диалог, где писала только одна, — тоже
    await svc.search("tg:9"); await svc.search("tg:10"); await svc.relay("tg:9", Msg("text", "привет")); await svc.stop("tg:9")
    assert not await svc.is_premium("tg:7") and not await svc.is_premium("tg:9")
    # первый настоящий диалог → обеим премиум
    await svc.search("tg:9"); await svc.search("tg:10")
    await svc.relay("tg:9", Msg("text", "привет")); await svc.relay("tg:10", Msg("text", "хай")); await svc.stop("tg:9")
    assert await svc.is_premium("tg:7") and await svc.is_premium("tg:9")
    assert any("подруга" in t.lower() for t in texts_to(7)) and any("по приглашению" in t for t in texts_to(9))
    until = (await db.get_user("tg:7"))["premium_until"]
    # второй диалог награды не даёт
    await svc.search("tg:9"); await svc.search("tg:10")
    await svc.relay("tg:9", Msg("text", "ещё")); await svc.relay("tg:10", Msg("text", "да")); await svc.stop("tg:9")
    assert (await db.get_user("tg:7"))["premium_until"] == until
    st = await db.referral_stats("tg:7"); assert st == {"invited": 1, "active": 1, "month": 1}, st

    # /sources
    await dp.feed_update(bot, msg(7, 1, "/sources"))
    out = texts_to(1)[-1]
    assert "tiktok: 1 пришли" in out and "приглашения: 1 пришли · 1 пообщались" in out, out
    # /broadcast: подтверждение → рассылка, один заблокировал бота
    await db.ensure_user("tg:66")
    await dp.feed_update(bot, msg(8, 1, "/broadcast Мы открылись! 🎉"))
    assert "Разослать это" in texts_to(1)[-1]
    await dp.feed_update(bot, cb(9, 1, "bc:yes"))
    for _ in range(50):
        await asyncio.sleep(0.05)
        rep = [c[1].text for c in calls if c[0] == "EditMessageText" and "закончена" in (c[1].text or "")]
        if rep: break
    assert rep and "Заблокировали бота: 1" in rep[-1], rep
    got = {c[1].chat_id for c in calls if c[0] == "SendMessage" and c[1].text == "Мы открылись! 🎉"}
    assert {7, 9, 10, 11} <= got, got
    # не-админ рассылать не может
    n = len(calls); await dp.feed_update(bot, msg(10, 7, "/broadcast спам"))
    assert not any(c[0] == "SendMessage" and "Разослать" in (c[1].text or "") for c in calls[n:])
    print("REFERRALS OK"); await db.conn.close()
asyncio.run(main())
