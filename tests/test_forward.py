import asyncio, os, sys, datetime
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "."); os.environ["BOT_TOKEN"] = ""; os.environ["REQUIRE_VERIFICATION"] = "1"
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update, Message, Chat
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from adapters.telegram_bot import TelegramTransport, build_router

sent = []
class FakeSession(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        sent.append((type(method).__name__, getattr(method, "text", None)))
        return Message(message_id=1, date=datetime.datetime.now(), chat=Chat(id=1, type="private"))
    async def stream_content(self, *a, **k):
        yield b""
    async def close(self): pass

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=FakeSession()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    subs = []
    async def mod(ver_id, uid, ch, m): subs.append(uid); return []
    svc.moderator_notify = mod
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))
    await db.accept_privacy("tg:42"); await db.set_age("tg:42", 18)
    base = {"message_id": 5, "date": 0, "chat": {"id": 42, "type": "private"}, "from": {"id": 42, "is_bot": False, "first_name": "A"},
            "video_note": {"file_id": "VN", "file_unique_id": "u", "length": 240, "duration": 3}}
    fwd = dict(base, forward_origin={"type": "user", "date": 0, "sender_user": {"id": 9, "is_bot": False, "first_name": "B"}})
    await dp.feed_update(bot, Update(update_id=1, message=fwd))
    assert not subs and any("Пересланные" in (t or "") for _, t in sent), sent
    await dp.feed_update(bot, Update(update_id=2, message=base))
    assert subs == ["tg:42"], subs
    print("FWD OK")
    await db.conn.close()
asyncio.run(main())
