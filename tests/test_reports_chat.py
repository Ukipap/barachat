"""Жалобы в отдельный чат: python tests/test_reports_chat.py ."""
import asyncio, os, sys, datetime
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0", ADMIN_IDS="100", REPORTS_CHAT_ID="-555")
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update, Message, Chat
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg
from adapters.telegram_bot import TelegramTransport, build_router, make_admin_notify

calls = []
class FakeSession(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        calls.append((type(method).__name__, getattr(method, "chat_id", None), getattr(method, "text", None) or ""))
        if type(method).__name__ in ("AnswerCallbackQuery", "EditMessageText"):
            return True
        return Message(message_id=len(calls), date=datetime.datetime.now(), chat=Chat(id=1, type="private"))
    async def stream_content(self, *a, **k):
        yield b""
    async def close(self): pass

def msg(chat_id, chat_type, user_id, text):
    return {"message_id": 7, "date": 0, "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "U"}, "text": text}

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=FakeSession()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    svc.admin_notify = make_admin_notify(bot, svc.media)
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))
    for u in ("tg:1", "tg:2"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    await svc.search("tg:1"); await svc.search("tg:2")
    await svc.relay("tg:2", Msg("text", "гадость")); calls.clear()
    await svc.report("tg:1")
    sent = [c for c in calls if c[0] == "SendMessage" and "Жалоба #1" in c[2]]
    assert sent and sent[0][1] == -555, calls                 # ушла в чат жалоб, не админу
    # не-модератор жмёт «Забанить» — отказ
    cb = lambda uid: {"id": "q", "from": {"id": uid, "is_bot": False, "first_name": "M"}, "chat_instance": "c",
                      "data": "rpt:ban:1", "message": {"message_id": 9, "date": 0, "chat": {"id": -555, "type": "supergroup"}, "text": "🚩 Жалоба #1"}}
    await dp.feed_update(bot, Update(update_id=1, callback_query=cb(999)))
    assert not await db.is_banned("tg:2")
    # модератор (админ) — бан
    await dp.feed_update(bot, Update(update_id=2, callback_query=cb(100)))
    assert await db.is_banned("tg:2")
    assert any(c[0] == "EditMessageText" and "забанена" in c[2] for c in calls), calls
    # обычное сообщение в группе бот игнорирует, /chatid от админа — отвечает
    calls.clear()
    await dp.feed_update(bot, Update(update_id=3, message=msg(-555, "supergroup", 100, "просто болтаем")))
    assert not calls, calls
    await dp.feed_update(bot, Update(update_id=4, message=msg(-555, "supergroup", 100, "/chatid")))
    assert any("-555" in c[2] for c in calls), calls
    # /setreports в другой группе — запоминается в базе
    await dp.feed_update(bot, Update(update_id=5, message=msg(-777, "group", 100, "/setreports")))
    import core.config as cfg
    assert cfg.REPORTS_CHAT_ID == -777 and await db.get_setting("reports_chat_id") == "-777"
    print("REPORTS CHAT OK"); await db.conn.close()
asyncio.run(main())
