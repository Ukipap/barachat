"""Премиум за Stars: меню, счёт, проверка перед оплатой, оплата, значок, возврат: python tests/test_premium.py ."""
import asyncio, os, sys, datetime, time
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0", ADMIN_IDS="1")
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update, Message, Chat
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from adapters.telegram_bot import TelegramTransport, build_router

calls = []
class S(BaseSession):
    async def make_request(self, bot, method, timeout=None):
        calls.append((type(method).__name__, method))
        if type(method).__name__ in ("AnswerCallbackQuery", "EditMessageText", "AnswerPreCheckoutQuery", "RefundStarPayment"):
            return True
        return Message(message_id=len(calls), date=datetime.datetime.now(), chat=Chat(id=1, type="private"))
    async def stream_content(self, *a, **k): yield b""
    async def close(self): pass

def user(uid): return {"id": uid, "is_bot": False, "first_name": "U"}
def msg(n, uid, text=None, **extra):
    m = {"message_id": n, "date": 0, "chat": {"id": uid, "type": "private"}, "from": user(uid)}
    if text: m["text"] = text
    m.update(extra); return Update(update_id=n, message=m)
def cb(n, uid, data):
    return Update(update_id=n, callback_query={"id": "q", "from": user(uid), "chat_instance": "c", "data": data,
        "message": {"message_id": 5, "date": 0, "chat": {"id": uid, "type": "private"}, "text": "x"}})
def pre(n, uid, payload, amount):
    return Update(update_id=n, pre_checkout_query={"id": "p", "from": user(uid), "currency": "XTR",
        "total_amount": amount, "invoice_payload": payload})
last = lambda name: [c[1] for c in calls if c[0] == name][-1]

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=S()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))
    for u in ("tg:7", "tg:8"):
        await db.accept_privacy(u); await db.set_age(u, 20)

    # меню через кнопку вкладки
    await dp.feed_update(bot, msg(1, 7, "💎 Премиум"))
    m = last("SendMessage"); assert "Оплата звёздами" in m.text
    rows = [[b.text for b in row] for row in m.reply_markup.inline_keyboard]
    assert ["7 дн. — 50 ⭐", "30 дн. — 150 ⭐", "90 дн. — 350 ⭐"] in rows and "Пригласить подругу" in rows[-1][0], rows
    # счёт на 30 дней
    await dp.feed_update(bot, cb(2, 7, "buy:30"))
    inv = last("SendInvoice"); assert inv.currency == "XTR" and inv.prices[0].amount == 150 and inv.payload == "premium:30"
    # проверка перед оплатой: верная цена — ок, подменённая — отказ
    await dp.feed_update(bot, pre(3, 7, "premium:30", 150)); assert last("AnswerPreCheckoutQuery").ok is True
    await dp.feed_update(bot, pre(4, 7, "premium:30", 1)); assert last("AnswerPreCheckoutQuery").ok is False
    # значок без премиума включить нельзя
    await dp.feed_update(bot, cb(5, 7, "pbadge:1")); assert not (await db.get_user("tg:7"))["premium_badge"]
    # успешная оплата → премиум + поздравление; повтор того же платежа не продлевает
    paid = {"currency": "XTR", "total_amount": 150, "invoice_payload": "premium:30",
            "telegram_payment_charge_id": "CH1", "provider_payment_charge_id": ""}
    await dp.feed_update(bot, msg(6, 7, successful_payment=paid))
    assert await svc.is_premium("tg:7")
    assert any("Поздравляем с покупкой" in (c[1].text or "") for c in calls if c[0] == "SendMessage")
    until = (await db.get_user("tg:7"))["premium_until"]
    await dp.feed_update(bot, msg(7, 7, successful_payment=paid))
    assert (await db.get_user("tg:7"))["premium_until"] == until
    assert 29.9 < (until - time.time()) / 86400 < 30.1
    # значок по умолчанию выключен → в «нашли собеседницу» его нет
    await svc.search("tg:7"); await svc.search("tg:8")
    seen = [c[1].text for c in calls if c[0] == "SendMessage" and c[1].chat_id == 8 and "найдена" in (c[1].text or "")][-1]
    assert "💎" not in seen; await svc.stop("tg:7")
    # включила в меню → видно
    await dp.feed_update(bot, cb(8, 7, "pbadge:1")); assert (await db.get_user("tg:7"))["premium_badge"] == 1
    assert "Значок 💎 включён" in str(last("EditMessageText").reply_markup)
    await svc.search("tg:7"); await svc.search("tg:8")
    seen = [c[1].text for c in calls if c[0] == "SendMessage" and c[1].chat_id == 8 and "найдена" in (c[1].text or "")][-1]
    assert "💎 У собеседницы премиум" in seen, seen; await svc.stop("tg:7")
    # возврат админом → дни убраны, звёзды вернулись
    await dp.feed_update(bot, msg(9, 1, "/refund CH1"))
    r = last("RefundStarPayment"); assert r.user_id == 7 and r.telegram_payment_charge_id == "CH1"
    assert not await svc.is_premium("tg:7") and await db.stars_total() == 0
    # /givepremium (админ) и не-админ не может
    await dp.feed_update(bot, msg(10, 8, "/givepremium tg:8 30")); assert not await svc.is_premium("tg:8")
    await dp.feed_update(bot, msg(11, 1, "/givepremium tg:8 30")); assert await svc.is_premium("tg:8")
    print("PREMIUM OK"); await db.conn.close()
asyncio.run(main())


async def gift_test():
    """Подарок собеседнице: кнопка → тариф → счёт → проверка → оплата → премиум получательнице; возврат — дарившей."""
    calls.clear()
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    bot = Bot("123:abc", session=S()); tg = TelegramTransport(bot, svc.media); svc.register(tg)
    dp = Dispatcher(); dp.include_router(build_router(svc, tg))
    from core.models import Msg
    for u in ("tg:7", "tg:8"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    # вне диалога /gift не работает
    await dp.feed_update(bot, msg(19, 7, "/gift"))
    assert "только во время диалога" in [c[1].text for c in calls if c[0] == "SendMessage" and c[1].chat_id == 7][-1]
    await svc.search("tg:7"); await svc.search("tg:8")
    await dp.feed_update(bot, msg(20, 7, "/gift"))
    kb = last("SendMessage").reply_markup
    assert [b.text for b in kb.inline_keyboard[0]] == ["7 дн. — 50 ⭐", "30 дн. — 150 ⭐"]
    await dp.feed_update(bot, cb(21, 7, "giftbuy:7"))
    await svc.stop("tg:8")                                       # диалог закончился до оплаты — подарок всё равно дойдёт
    inv = last("SendInvoice"); assert inv.payload.startswith("gift:7:") and inv.prices[0].amount == 50
    token = inv.payload.split(":")[2]
    await dp.feed_update(bot, pre(22, 7, inv.payload, 50)); assert last("AnswerPreCheckoutQuery").ok is True
    await dp.feed_update(bot, pre(23, 9, inv.payload, 50)); assert last("AnswerPreCheckoutQuery").ok is False  # чужой счёт
    paid = {"currency": "XTR", "total_amount": 50, "invoice_payload": inv.payload,
            "telegram_payment_charge_id": "G1", "provider_payment_charge_id": ""}
    await dp.feed_update(bot, msg(24, 7, successful_payment=paid))
    assert await svc.is_premium("tg:8") and not await svc.is_premium("tg:7")
    to8 = [c[1].text for c in calls if c[0] == "SendMessage" and c[1].chat_id == 8]
    assert any("подарила тебе премиум" in t for t in to8)
    await dp.feed_update(bot, msg(25, 7, successful_payment=paid))       # повтор — не продлевает
    assert (await db.get_gift(token))["status"] == "paid"
    await dp.feed_update(bot, msg(26, 1, "/refund G1"))
    assert last("RefundStarPayment").user_id == 7 and not await svc.is_premium("tg:8")  # деньги — дарившей
    # после диалога кнопка тарифа уже не создаёт счёт
    calls.clear()
    await dp.feed_update(bot, cb(27, 7, "giftbuy:7"))
    assert not [c for c in calls if c[0] == "SendInvoice"]
    # в сообщении после диалога кнопки подарка больше нет
    await svc.search("tg:7"); await svc.search("tg:8")
    await svc.relay("tg:7", Msg("text", "a")); await svc.relay("tg:8", Msg("text", "b")); await svc.stop("tg:8")
    rate_kb = [c[1] for c in calls if c[0] == "SendMessage" and c[1].chat_id == 7 and "прошлая" in (c[1].text or "")][-1]
    assert not any("Подарить" in b.text for row in rate_kb.reply_markup.inline_keyboard for b in row)
    print("GIFT OK"); await db.conn.close()
asyncio.run(gift_test())
