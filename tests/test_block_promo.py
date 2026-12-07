"""«Больше не соединять», промокоды, акции: python tests/test_block_promo.py ."""
import asyncio, os, sys, time, datetime
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0", ADMIN_IDS="1", ADMIN_PANEL_PASSWORD="pw")
from aiohttp import web, ClientSession, CookieJar
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update, Message, Chat
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg
from adapters.telegram_bot import TelegramTransport, build_router
from adapters.app_ws import AppTransport, build_app
from adapters.admin_web import register_admin

calls = []
class S(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        calls.append((type(method).__name__, method))
        if type(method).__name__ in ("AnswerCallbackQuery", "EditMessageText", "AnswerPreCheckoutQuery", "EditMessageReplyMarkup"):
            return True
        return Message(message_id=len(calls), date=datetime.datetime.now(), chat=Chat(id=1, type="private"))
    async def stream_content(self, *a, **k): yield b""
    async def close(self): pass
def u(i): return {"id": i, "is_bot": False, "first_name": "U"}
def msg(n, i, text): return Update(update_id=n, message={"message_id": n, "date": 0, "chat": {"id": i, "type": "private"}, "from": u(i), "text": text})
def cb(n, i, data): return Update(update_id=n, callback_query={"id": "q", "from": u(i), "chat_instance": "c", "data": data,
    "message": {"message_id": 5, "date": 0, "chat": {"id": i, "type": "private"}, "text": "x"}})
def pre(n, i, payload, amount): return Update(update_id=n, pre_checkout_query={"id": "p", "from": u(i), "currency": "XTR", "total_amount": amount, "invoice_payload": payload})
last = lambda name: [c[1] for c in calls if c[0] == name][-1]
to = lambda chat: [c[1].text for c in calls if c[0] == "SendMessage" and c[1].chat_id == chat]

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=S()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))
    for i in (1, 2, 3):
        await db.accept_privacy(f"tg:{i}"); await db.set_age(f"tg:{i}", 20)

    # --- блок во время диалога: диалог завершается, больше не соединяет (в обе стороны)
    await svc.search("tg:2"); await svc.search("tg:3")
    await dp.feed_update(bot, msg(1, 2, "/block"))
    assert not svc.in_chat("tg:2") and "больше не встретитесь" in to(2)[-1]
    await svc.search("tg:3"); assert await svc.search("tg:2") == "searching"   # не соединяет
    await svc.stop("tg:2"); await svc.stop("tg:3")
    await svc.search("tg:2"); assert await svc.search("tg:3") == "searching"   # и в обратную сторону
    await svc.stop("tg:2"); await svc.stop("tg:3")
    # --- блок после диалога кнопкой
    await svc.search("tg:1"); await svc.search("tg:2")
    await svc.relay("tg:1", Msg("text", "a")); await svc.relay("tg:2", Msg("text", "b")); await svc.stop("tg:1")
    rate = [c[1] for c in calls if c[0] == "SendMessage" and c[1].chat_id == 1 and "прошлая" in (c[1].text or "")][-1]
    assert any("Больше не соединять" in b.text for row in rate.reply_markup.inline_keyboard for b in row)
    await dp.feed_update(bot, cb(2, 1, f"blk:{svc.last_dialog['tg:1']}"))
    await svc.search("tg:2"); assert await svc.search("tg:1") == "searching"
    await svc.stop("tg:1"); await svc.stop("tg:2")

    # --- промокоды
    await db.create_promo("BARA7", 7, 2, 0)
    await dp.feed_update(bot, msg(3, 1, "/promo bara7"))                  # регистр не важен
    assert await svc.is_premium("tg:1") and "активирован" in to(1)[-1]
    await dp.feed_update(bot, msg(4, 1, "/promo BARA7")); assert "уже активировала" in to(1)[-1]
    await dp.feed_update(bot, msg(5, 2, "/promo BARA7")); assert await svc.is_premium("tg:2")
    await dp.feed_update(bot, msg(6, 3, "/promo BARA7")); assert "закончился" in to(3)[-1]   # лимит 2
    await db.create_promo("OLD", 7, 10, int(time.time()) - 10)
    await dp.feed_update(bot, msg(7, 3, "/promo OLD")); assert not await svc.is_premium("tg:3")
    await db.create_promo("OFF", 7, 10, 0); await db.set_promo_active("OFF", False)
    await dp.feed_update(bot, msg(8, 3, "/promo OFF")); assert not await svc.is_premium("tg:3")
    await dp.feed_update(bot, msg(9, 3, "/promo NOPE")); assert "нет" in to(3)[-1]

    # --- акция: цены в меню, счёт и проверка перед оплатой со скидкой
    await svc.set_sale(50, int(time.time()) + 3600)
    await dp.feed_update(bot, msg(10, 3, "/premium"))
    m = last("SendMessage"); assert "Акция −50%" in m.text
    assert "30 дн. — 75 ⭐ (было 150)" in [b.text for row in m.reply_markup.inline_keyboard for b in row]
    await dp.feed_update(bot, cb(11, 3, "buy:30")); assert last("SendInvoice").prices[0].amount == 75
    await dp.feed_update(bot, pre(12, 3, "premium:30", 75)); assert last("AnswerPreCheckoutQuery").ok is True
    await svc.set_sale(0, 0)                                                # акция кончилась до оплаты
    await dp.feed_update(bot, pre(13, 3, "premium:30", 75)); assert last("AnswerPreCheckoutQuery").ok is False
    await svc.set_sale(30, int(time.time()) - 1)                            # просроченная = нет акции
    assert await svc.price_of([(30, 150)], 30) == 150

    # --- админка: промокод и акция
    app_t = AppTransport(svc.media); app = build_app(svc, app_t, svc.media); register_admin(app, svc)
    runner = web.AppRunner(app); await runner.setup(); await web.TCPSite(runner, "127.0.0.1", 8768).start()
    B = "http://127.0.0.1:8768/admin/api/"; H = {"X-Admin": "1"}
    async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s:
        await s.post(B + "login", json={"password": "pw"})
        r = await (await s.post(B + "promos", json={"code": "tiktok50", "days": 3, "max_uses": 50, "valid_days": 7}, headers=H)).json()
        assert r["code"] == "TIKTOK50"
        assert (await s.post(B + "promos", json={"code": "TIKTOK50", "days": 3, "max_uses": 5}, headers=H)).status == 409
        assert (await s.post(B + "promos", json={"code": "bad code!", "days": 3, "max_uses": 5}, headers=H)).status == 400
        rnd = await (await s.post(B + "promos", json={"days": 1, "max_uses": 1}, headers=H)).json()
        assert len(rnd["code"]) == 6
        data = await (await s.post(B + "sale", json={"percent": 40, "hours": 24}, headers=H)).json()
        assert data["sale"]["percent"] == 40 and data["sale"]["premium"][1] == [30, 90, 150]
        assert (await s.post(B + "sale", json={"percent": 95, "hours": 24}, headers=H)).status == 400
        lst = await (await s.get(B + "promos")).json()
        assert {p["code"] for p in lst["promos"]} >= {"TIKTOK50", "BARA7"} and lst["sale"]["percent"] == 40
        await s.post(B + "promos/toggle", json={"code": "TIKTOK50", "active": False}, headers=H)
        assert not (await db.get_promo("TIKTOK50"))["active"]
        await s.post(B + "sale", json={"percent": 0}, headers=H); assert (await svc.sale()) == (0, 0)
    await runner.shutdown(); await runner.cleanup()
    print("BLOCK PROMO OK"); await db.conn.close()
asyncio.run(main())
