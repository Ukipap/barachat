"""Ответы/правки/канал в адаптере Telegram: python tests/test_tg_replies.py ."""
import asyncio, os, sys, datetime, itertools
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0", ADMIN_IDS="1", CHANNEL="@barachat_news")
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update, Message, Chat, MessageId
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from adapters.telegram_bot import TelegramTransport, build_router

calls, ids = [], itertools.count(500)
class FakeSession(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        calls.append((name, method))
        if name == "CopyMessage":
            return MessageId(message_id=next(ids))
        if name in ("EditMessageText", "EditMessageCaption"):
            return True
        return Message(message_id=next(ids), date=datetime.datetime.now(), chat=Chat(id=1, type="private"))
    async def stream_content(self, *a, **k):
        yield b""
    async def close(self): pass

def upd(n, user, mid, text, reply_to=None, edited=False):
    m = {"message_id": mid, "date": 0, "chat": {"id": user, "type": "private"},
         "from": {"id": user, "is_bot": False, "first_name": "U"}, "text": text}
    if reply_to:
        m["reply_to_message"] = {"message_id": reply_to, "date": 0, "chat": {"id": user, "type": "private"}, "text": "q"}
    if edited:
        m["edit_date"] = 1
        return Update(update_id=n, edited_message=m)
    return Update(update_id=n, message=m)

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=FakeSession()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))
    for u in ("tg:1", "tg:2"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    await svc.search("tg:1"); await svc.search("tg:2")
    calls.clear()
    await dp.feed_update(bot, upd(1, 1, 10, "привет"))                 # у 2 станет копией (CopyMessage)
    copy_id = [c for c in calls if c[0] == "CopyMessage"][-1]
    copied_to = svc.matcher.linked("tg:1", "10"); assert copied_to[0] == "tg:2", copied_to
    calls.clear()
    await dp.feed_update(bot, upd(2, 2, 20, "и тебе", reply_to=int(copied_to[1])))   # 2 отвечает на копию
    cm = [c for c in calls if c[0] == "CopyMessage"][-1][1]
    assert cm.chat_id == 1 and cm.reply_parameters.message_id == 10, cm  # у 1 — ответ на его 10
    calls.clear()
    await dp.feed_update(bot, upd(3, 1, 10, "привет!!", edited=True))   # 1 правит своё
    ed = [c for c in calls if c[0] == "EditMessageText"][-1][1]
    assert ed.chat_id == 2 and ed.message_id == int(copied_to[1]) and ed.text == "привет!!", ed
    # /post в канал (ответом на сообщение) — только админ
    await svc.stop("tg:1"); calls.clear()
    await dp.feed_update(bot, upd(4, 1, 30, "/post", reply_to=29))
    cp = [c for c in calls if c[0] == "CopyMessage"]
    assert cp and cp[-1][1].chat_id == "@barachat_news" and cp[-1][1].message_id == 29, calls
    calls.clear()
    await dp.feed_update(bot, upd(5, 2, 31, "/post хак"))               # не админ — не публикует
    assert not any(c[0] in ("SendMessage", "CopyMessage") and getattr(c[1], "chat_id", None) == "@barachat_news" for c in calls)
    print("TG REPLIES OK"); await db.conn.close()
asyncio.run(main())
