"""Адаптер Telegram: превращает апдейты бота в вызовы ядра и доставляет сообщения в Telegram."""

import asyncio
import json
import logging
import mimetypes
import re
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    PreCheckoutQuery,
    Message,
    ReplyKeyboardMarkup,
    ReplyParameters,
)

from core import config
from core.media import MediaStore
from core.models import Media, Msg, make_uid
from core.service import ChatService
from core.texts import PRIVACY_TEXT, SYSTEM

log = logging.getLogger("tg")

PLATFORM = "tg"
SPOILER_KINDS = {"photo", "video", "animation"}

BTN_SEARCH = "🔍 Найти собеседника"
BTN_NEXT = "⏭ Следующий"
BTN_STOP = "⛔ Стоп"
BTN_REPORT = "🚩 Пожаловаться"
BTN_PREMIUM = "💎 Премиум"
BTN_ACH = "🏅 Достижения"
BTN_RATING = "⭐ Рейтинг"
BTN_SETTINGS = "⚙️ Настройки"
BTN_CANCEL = "❌ Остановить поиск"


def _kb(*rows):
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t) for t in row] for row in rows],
                               resize_keyboard=True)


# Клавиатура зависит от состояния: показываем только то, что можно нажать сейчас.
KB_IDLE = _kb([BTN_SEARCH], [BTN_ACH, BTN_RATING], [BTN_PREMIUM, BTN_SETTINGS])   # не в диалоге
KB_SEARCHING = _kb([BTN_CANCEL])                              # идёт поиск
KB_CHAT = _kb([BTN_NEXT, BTN_STOP], [BTN_REPORT])             # в диалоге

EVENT_KB = {
    "searching": KB_SEARCHING, "already_searching": KB_SEARCHING,
    "matched": KB_CHAT, "already_in_chat": KB_CHAT,
    "partner_left": KB_IDLE, "ended": KB_IDLE, "reported": KB_IDLE, "search_stopped": KB_IDLE,
    "not_in_chat": KB_IDLE, "report_not_in_chat": KB_IDLE, "deleted": KB_IDLE,
}
# после этих событий клавиатура зависит от того, где сейчас пользователь (в диалоге / в поиске / нигде)
STATE_KB_EVENTS = {"verify_ok", "verify_skipped", "verify_sent"}
HTML_EVENTS = {"need_verify"}
SKIP_KB = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="⏭ Пропустить пока", callback_data="vskip")]]
)

HELP_TEXT = (
    "<b>Как это работает</b>\n\n"
    f"{BTN_SEARCH} — найти собеседницу (из Telegram или из приложения)\n"
    f"{BTN_NEXT} — завершить и сразу искать новую\n"
    f"{BTN_STOP} — завершить диалог\n"
    f"{BTN_CANCEL} — перестать искать\n"
    f"{BTN_REPORT} — пожаловаться\n\n"
    "/verify — пройти проверку (получить ✅)\n"
    "/settings — общаться только с проверенными\n"
    "/premium — премиум 💎\n"
    "/invite — пригласить подругу 🎁\n"
    "/gift — подарить собеседнице премиум 💝 (во время диалога)\n"
    "/block — больше не соединять с собеседницей 🚫\n"
    "/promo КОД — активировать промокод 🎟\n"
    "/rating — мой рейтинг ⭐\n"
    "/achievements — мои достижения 🏅\n"
    "/channel — наш канал\n"
    "/privacy — политика конфиденциальности\n"
    "/paysupport — вопросы по оплате"
)

PRIVACY_KB = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="✅ Принимаю", callback_data="privacy_ok")]]
)

FILENAMES = {"photo": "photo.jpg", "video": "video.mp4", "animation": "anim.mp4",
             "voice": "voice.ogg", "video_note": "note.mp4", "audio": "audio.mp3", "document": "file"}


def channel_url() -> str:
    c = config.CHANNEL
    return f"https://t.me/{c.lstrip('@')}" if c.startswith("@") else c


def uid_of(user_id: int) -> str:
    return make_uid(PLATFORM, user_id)


def message_to_msg(m: Message) -> Msg:
    """Сообщение Telegram → общее сообщение (с id для ответов и правок)."""
    msg = _message_to_msg(m)
    msg.ref = str(m.message_id)
    msg.reply_to = str(m.reply_to_message.message_id) if m.reply_to_message else None
    return msg


def _message_to_msg(m: Message) -> Msg:
    copy = (m.chat.id, m.message_id)
    if m.photo:
        return Msg("photo", m.caption, Media("photo", m.photo[-1].file_id, mime="image/jpeg"), copy)
    if m.video:
        return Msg("video", m.caption, Media("video", m.video.file_id, mime=m.video.mime_type or "video/mp4"), copy)
    if m.animation:
        return Msg("animation", m.caption, Media("animation", m.animation.file_id, mime="video/mp4"), copy)
    if m.voice:
        return Msg("voice", None, Media("voice", m.voice.file_id, mime="audio/ogg"), copy)
    if m.video_note:
        return Msg("video_note", None, Media("video_note", m.video_note.file_id, mime="video/mp4"), copy)
    if m.audio:
        return Msg("audio", m.caption, Media("audio", m.audio.file_id, mime=m.audio.mime_type), copy)
    if m.document:
        return Msg("document", m.caption, Media("document", m.document.file_id, mime=m.document.mime_type), copy)
    if m.sticker:
        return Msg("sticker", m.sticker.emoji or "🙂", None, copy)
    if m.text:
        return Msg("text", m.text, None, copy)
    return Msg("other", "[сообщение]", None, copy)


class TelegramTransport:
    platform = PLATFORM

    def __init__(self, bot: Bot, media: MediaStore):
        self.bot = bot
        self.media = media
        # ext_id -> клавиатура по текущему состоянию; задаёт build_router
        self.state_kb = lambda ext_id: KB_IDLE

    async def fetch(self, file_id: str) -> tuple[bytes, str]:
        """Скачать файл из Telegram (для отправки в приложение)."""
        f = await self.bot.get_file(file_id)
        buf = await self.bot.download_file(f.file_path)
        mime = mimetypes.guess_type(f.file_path or "")[0] or "application/octet-stream"
        return buf.read(), mime

    def _file(self, media: Media):
        """file_id, если файл из TG, иначе байты из MediaStore."""
        if media.tg_file_id:
            return media.tg_file_id
        item = self.media.get(media.media_id) if media.media_id else None
        if not item:
            return None
        return BufferedInputFile(item[0], filename=FILENAMES.get(media.kind, "file"))

    async def deliver(self, ext_id: str, msg: Msg):
        """Возвращает id доставленного сообщения, True (доставлено без id) или False (получательница недоступна)."""
        chat = int(ext_id)
        b = self.bot
        kw = {"protect_content": True}
        if msg.reply_to:
            kw["reply_parameters"] = ReplyParameters(message_id=int(msg.reply_to), allow_sending_without_reply=True)
        try:
            m = msg.media
            if m and m.kind in SPOILER_KINDS:
                file = self._file(m)
                if file is None:
                    await b.send_message(chat, "[медиафайл недоступен]")
                    return True
                send = {"photo": b.send_photo, "video": b.send_video, "animation": b.send_animation}[m.kind]
                sent = await send(chat, file, caption=msg.text, has_spoiler=True, **kw)
            elif msg.tg_copy:
                # из Telegram в Telegram — точная копия (стикеры, голосовые, кружки...) без «переслано от»
                sent = await b.copy_message(chat, msg.tg_copy[0], msg.tg_copy[1], **kw)
            elif m:
                file = self._file(m)
                if file is None:
                    await b.send_message(chat, "[медиафайл недоступен]")
                    return True
                elif m.kind == "voice" and (m.mime or "").startswith("audio/ogg"):
                    sent = await b.send_voice(chat, file, **kw)
                elif (m.mime or "").startswith("audio/"):
                    sent = await b.send_audio(chat, file, caption=msg.text, **kw)
                else:
                    sent = await b.send_document(chat, file, caption=msg.text, **kw)
            else:
                sent = await b.send_message(chat, msg.text or "…", **kw)
            return str(sent.message_id)
        except TelegramForbiddenError:
            return False
        except TelegramBadRequest as e:
            log.warning("deliver bad request: %s", e)
            return True

    async def edit(self, ext_id: str, msg_id: str, text: str, kind: str) -> bool:
        try:
            if kind in ("text", "sticker", "other"):
                await self.bot.edit_message_text(text, chat_id=int(ext_id), message_id=int(msg_id))
            else:
                await self.bot.edit_message_caption(chat_id=int(ext_id), message_id=int(msg_id), caption=text)
            return True
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            log.info("edit failed: %s", e)
            return False

    async def ask_rating(self, ext_id: str, dialog_id: int, text: str) -> bool:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👍", callback_data=f"r:{dialog_id}:1"),
             InlineKeyboardButton(text="👎", callback_data=f"r:{dialog_id}:-1")],
            [InlineKeyboardButton(text="🚩 Пожаловаться", callback_data=f"rep:{dialog_id}"),
             InlineKeyboardButton(text="🚫 Больше не соединять", callback_data=f"blk:{dialog_id}")],
        ])
        try:
            await self.bot.send_message(int(ext_id), text, reply_markup=kb)
            return True
        except (TelegramForbiddenError, TelegramBadRequest):
            return False

    async def system(self, ext_id: str, event: str, text: str) -> bool:
        kw = {}
        if event == "need_privacy":
            text, kw = PRIVACY_TEXT, {"parse_mode": "HTML", "reply_markup": PRIVACY_KB}
        elif event in EVENT_KB:
            kw = {"reply_markup": EVENT_KB[event]}
        elif event in STATE_KB_EVENTS:
            kw = {"reply_markup": self.state_kb(ext_id)}
        elif event == "need_verify" and "скажи слово" in text:
            kw = {"reply_markup": SKIP_KB}
        if event in HTML_EVENTS:
            kw["parse_mode"] = "HTML"
        if event == "channel_promo" and config.CHANNEL:
            kw = {"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📢 Открыть канал", url=channel_url())]])}
        if event == "matched":
            text += "\n\nФото и видео приходят размытыми — нажми, чтобы открыть."
        if event == "partner_left":
            text += "\nНажми «Найти собеседника», чтобы начать новый."
        try:
            await self.bot.send_message(int(ext_id), text, **kw)
            return True
        except (TelegramForbiddenError, TelegramBadRequest):
            return False


def build_router(service: ChatService, transport: TelegramTransport) -> Router:
    root = Router()
    groups = Router()       # команды, которые работают в группах (чат жалоб)
    r = Router()            # всё остальное — только в личке с ботом
    r.message.filter(F.chat.type == "private")
    r.edited_message.filter(F.chat.type == "private")
    root.include_router(groups)
    root.include_router(r)
    bot = transport.bot

    @groups.message(Command("chatid"), F.from_user.id.in_(config.ADMIN_IDS))
    async def cmd_chatid(message: Message):
        await message.reply(f"ID этого чата: <code>{message.chat.id}</code>\n"
                            f"Впиши в .env: <code>REPORTS_CHAT_ID={message.chat.id}</code>", parse_mode="HTML")

    @groups.message(Command("setreports"), F.from_user.id.in_(config.ADMIN_IDS))
    async def cmd_setreports(message: Message):
        if message.chat.type == "private":
            await message.answer("Эту команду нужно написать в группе, куда должны приходить жалобы.")
            return
        config.REPORTS_CHAT_ID = message.chat.id
        await service.db.set_setting("reports_chat_id", str(message.chat.id))
        await message.reply("✅ Теперь жалобы будут приходить сюда.")

    @groups.callback_query(F.data.startswith("rpt:"))
    async def cb_report_action(cb: CallbackQuery):
        await report_decision(cb, service)

    def current_kb(uid: str):
        if service.in_chat(uid):
            return KB_CHAT
        if service.matcher.in_queue(uid):
            return KB_SEARCHING
        return KB_IDLE

    transport.state_kb = lambda ext_id: current_kb(uid_of(int(ext_id)))

    async def auto_verify_admin(user_id: int):
        """Админов не заставляем проходить проверку кружком."""
        if user_id in config.ADMIN_IDS:
            uid = uid_of(user_id)
            user = await service.db.get_user(uid)
            if user and not user["verified"]:
                await service.db.set_verified(uid, True)

    @r.message(CommandStart())
    async def cmd_start(message: Message, command: CommandObject):
        uid = uid_of(message.from_user.id)
        # метка из ссылки t.me/бот?start=...: ref_<id> — приглашение, иначе — источник (tiktok, канал...)
        payload = command.args if command.args and re.fullmatch(r"[A-Za-z0-9_]{1,64}", command.args) else None
        await service.register_start(uid, payload)
        await auto_verify_admin(message.from_user.id)
        st = await service.status(uid)
        if st == "ok":
            await message.answer(HELP_TEXT, parse_mode="HTML", reply_markup=current_kb(uid))
        else:
            if st == "need_privacy":
                await message.answer("Привет! 👋 Это анонимный чат для девушек.")
            await service.notify(uid, st)

    @r.callback_query(F.data == "privacy_ok")
    async def cb_privacy(cb: CallbackQuery):
        await service.db.accept_privacy(uid_of(cb.from_user.id))
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.message.answer("Спасибо! Сколько тебе лет? Напиши число.")
        await cb.answer()

    @r.message(Command("privacy"))
    async def cmd_privacy(message: Message):
        await message.answer(PRIVACY_TEXT, parse_mode="HTML")

    @r.message(Command("help"))
    async def cmd_help(message: Message):
        await message.answer(HELP_TEXT, parse_mode="HTML", reply_markup=current_kb(uid_of(message.from_user.id)))

    # --- админка: /ban tg:123 или /ban app:abc (просто число = Telegram)

    def parse_target(text: str) -> str | None:
        parts = text.split()
        if len(parts) != 2:
            return None
        t = parts[1]
        if t.isdigit():
            return uid_of(int(t))
        if t.startswith(("tg:", "app:")):
            return t
        return None

    admin = F.from_user.id.in_(config.ADMIN_IDS)

    @r.message(Command("ban"), admin)
    async def cmd_ban(message: Message):
        target = parse_target(message.text)
        if not target:
            await message.answer("Формат: /ban tg:123456 или /ban app:abcdef")
            return
        await service.ban(target)
        await message.answer(f"{target} заблокирован(а).")

    @r.message(Command("unban"), admin)
    async def cmd_unban(message: Message):
        target = parse_target(message.text)
        if not target:
            await message.answer("Формат: /unban tg:123456 или /unban app:abcdef")
            return
        await service.db.unban(target)
        await message.answer(f"{target} разблокирован(а).")

    @r.message(Command("wipe"), admin)
    async def cmd_wipe(message: Message):
        """Удалить данные пользователя по его запросу (GDPR). Бан при этом сохраняется."""
        target = parse_target(message.text)
        if not target:
            await message.answer("Формат: /wipe tg:123456 или /wipe app:abcdef")
            return
        await service.delete(target)
        await message.answer(f"Данные {target} удалены.")

    @r.message(Command("givepremium"), admin)
    async def cmd_givepremium(message: Message):
        """/givepremium tg:123 30 — подарить премиум на 30 дней (тесты, конкурсы, извинения)."""
        parts = (message.text or "").split()
        target = parse_target(" ".join(parts[:2])) if len(parts) >= 2 else None
        if not target or len(parts) != 3 or not parts[2].isdigit():
            await message.answer("Формат: /givepremium tg:123456 30  (на сколько дней)")
            return
        await service.grant_premium(target, int(parts[2]))
        await message.answer(f"💎 {target}: премиум на {parts[2]} дн.")

    @r.message(Command("sources"), admin)
    async def cmd_sources(message: Message):
        rows = await service.db.source_stats()
        me = await bot.me()
        lines = [f"{src}: {total} пришли · {talked or 0} пообщались · {returned or 0} вернулись"
                 for src, total, talked, returned in rows] or ["пока никого"]
        await message.answer(
            "📊 <b>Откуда приходят</b>\n(пришли · пообщались хотя бы раз · заходили 2+ дня)\n\n"
            + "\n".join(lines)
            + f"\n\nСвоя метка для рекламы: <code>https://t.me/{me.username}?start=tiktok</code>\n"
              "(вместо tiktok — любое слово из латиницы, цифр и _)",
            parse_mode="HTML")

    broadcasts: dict[int, tuple] = {}     # админ -> что рассылать

    @r.message(Command("broadcast"), admin)
    async def cmd_broadcast(message: Message):
        """Ответь /broadcast на сообщение (текст, фото, видео) или напиши /broadcast текст."""
        text = (message.text or "").partition(" ")[2].strip()
        if message.reply_to_message:
            broadcasts[message.from_user.id] = ("copy", message.chat.id, message.reply_to_message.message_id)
        elif text:
            broadcasts[message.from_user.id] = ("text", text)
        else:
            await message.answer("Ответь /broadcast на сообщение, которое надо разослать, или напиши /broadcast текст")
            return
        n = len(await service.db.telegram_uids())
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"📣 Отправить всем ({n})", callback_data="bc:yes"),
            InlineKeyboardButton(text="Отмена", callback_data="bc:no")]])
        await message.answer(f"Разослать это {n} пользователям Telegram?", reply_markup=kb)

    @r.callback_query(F.data.startswith("bc:"))
    async def cb_broadcast(cb: CallbackQuery):
        job = broadcasts.pop(cb.from_user.id, None)
        if cb.from_user.id not in config.ADMIN_IDS or job is None or cb.data == "bc:no":
            await cb.message.edit_text("Рассылка отменена.")
            await cb.answer()
            return
        await cb.message.edit_text("📣 Рассылка началась…")
        await cb.answer()
        asyncio.create_task(run_broadcast(job, cb.message))

    async def run_broadcast(job: tuple, status: Message):
        uids = await service.db.telegram_uids()
        sent = blocked = failed = 0
        for i, uid in enumerate(uids, 1):
            if await service.db.is_banned(uid):
                continue
            chat = int(uid.split(":")[1])
            try:
                if job[0] == "copy":
                    await bot.copy_message(chat, job[1], job[2])
                else:
                    await bot.send_message(chat, job[1])
                sent += 1
            except TelegramForbiddenError:
                blocked += 1                       # заблокировала бота
            except TelegramBadRequest:
                failed += 1
            await asyncio.sleep(0.05)              # ~20 сообщений в секунду — в пределах лимитов Telegram
            if i % 200 == 0:
                try:
                    await status.edit_text(f"📣 Рассылка… {i}/{len(uids)}")
                except TelegramBadRequest:
                    pass
        try:
            await status.edit_text(f"✅ Рассылка закончена\nДоставлено: {sent}\nЗаблокировали бота: {blocked}\n"
                                   f"Ошибки: {failed}")
        except TelegramBadRequest:
            pass

    @r.message(Command("stats"), admin)
    async def cmd_stats(message: Message):
        s = service.stats()
        platforms = ", ".join(f"{k}: {v}" for k, v in s["online_by_platform"].items()) or "—"
        await message.answer(
            f"👥 Пользователей: {await service.db.count('users')}\n"
            f"💬 В диалогах: {s['in_chat']}\n"
            f"🔎 В поиске: {s['searching']}\n"
            f"📱 Онлайн по платформам: {platforms}\n"
            f"🚩 Жалоб (за {config.REPORT_TTL_DAYS} дн.): {await service.db.count('reports')}\n"
            f"🚫 Банов: {await service.db.count('bans')}\n"
            f"📹 Ждут проверки: {await service.db.pending_verifications()}\n"
            f"⭐ Оценок всего: {await service.db.count('ratings')}\n"
            f"💎 Заработано звёзд: {await service.db.stars_total()}"
        )

    # --- правки: отредактировала своё сообщение — меняем и у собеседницы

    @r.edited_message()
    async def on_edited(message: Message):
        uid = uid_of(message.from_user.id)
        if service.in_chat(uid):
            await service.edit_message(uid, str(message.message_id), message.text or message.caption)

    # --- премиум: меню, покупка за Telegram Stars, значок

    async def premium_view(uid: str):
        p = await service.profile(uid)
        rows = []
        if p["premium"]:
            until = time.strftime("%d.%m.%Y", time.localtime(p["premium_until"]))
            text = (f"💎 <b>Премиум активен до {until}</b>\n\n"
                    f"Значок 💎 у собеседниц: {'включён' if p['badge'] else 'выключен'}\n"
                    f"Фильтр «⭐ {config.RATING_FILTER_PREMIUM}%+» — в /settings\n\nПродлить:")
            rows.append([InlineKeyboardButton(
                text=("✅ Значок 💎 включён" if p["badge"] else "⬜ Показывать значок 💎"),
                callback_data=f"pbadge:{0 if p['badge'] else 1}")])
        else:
            text = ("💎 <b>Премиум</b>\n\n"
                    f"• фильтр собеседниц «⭐ {config.RATING_FILTER_PREMIUM}%+» — только с хорошим рейтингом\n"
                    "• значок 💎, который видят собеседницы (включается по желанию)\n\n"
                    "Оплата звёздами Telegram ⭐ прямо здесь:")
        pct, sale_until = await service.sale()
        if pct:
            text += f"\n\n🔥 <b>Акция −{pct}%</b> до {time.strftime('%d.%m %H:%M', time.localtime(sale_until))}"
        rows.append([InlineKeyboardButton(text=(f"{days} дн. — {price} ⭐" + (f" (было {base})" if price != base else "")),
                                          callback_data=f"buy:{days}")
                     for days, price, base in await service.prices(config.PREMIUM_PLANS)])
        rows.append([InlineKeyboardButton(text="🎟 Ввести промокод", callback_data="promo_help")])
        rows.append([InlineKeyboardButton(text=f"🎁 Пригласить подругу — +{config.REFERRAL_DAYS} дн. бесплатно",
                                          callback_data="invite")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    async def invite_text(user_id: int) -> str:
        me = await bot.me()
        link = f"https://t.me/{me.username}?start=ref_{user_id}"
        st = await service.db.referral_stats(uid_of(user_id))
        return (f"🎁 <b>Пригласи подругу — получите обе по {config.REFERRAL_DAYS} дн. премиума</b>\n\n"
                f"Твоя ссылка:\n{link}\n\n"
                "Премиум начислится, когда подруга впервые пообщается в чате (обе напишут хотя бы по сообщению).\n"
                f"Можно получить до {config.REFERRAL_MAX_PER_MONTH} наград в месяц.\n\n"
                f"Приглашено: {st['invited']}, уже пообщались: {st['active']}")

    @r.message(Command("invite"))
    async def cmd_invite(message: Message):
        await message.answer(await invite_text(message.from_user.id), parse_mode="HTML", disable_web_page_preview=True)

    @r.callback_query(F.data == "invite")
    async def cb_invite(cb: CallbackQuery):
        await bot.send_message(cb.from_user.id, await invite_text(cb.from_user.id), parse_mode="HTML",
                               disable_web_page_preview=True)
        await cb.answer()

    @r.message(F.text == BTN_PREMIUM)
    @r.message(Command("premium"))
    async def on_premium(message: Message):
        text, kb = await premium_view(uid_of(message.from_user.id))
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @r.callback_query(F.data.startswith("pbadge:"))
    async def cb_badge(cb: CallbackQuery):
        uid = uid_of(cb.from_user.id)
        ok = await service.set_badge(uid, cb.data.endswith(":1"))
        text, kb = await premium_view(uid)
        try:
            await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except TelegramBadRequest:
            pass
        await cb.answer("Сохранено" if ok else "Значок доступен с премиумом")

    @r.callback_query(F.data.startswith("buy:"))
    async def cb_buy(cb: CallbackQuery):
        days = int(cb.data.split(":")[1])
        plan = await service.price_of(config.PREMIUM_PLANS, days)
        if plan is None:
            await cb.answer("Тариф не найден", show_alert=True)
            return
        await bot.send_invoice(
            chat_id=cb.from_user.id,
            title=f"Премиум BaraChat на {days} дн.",
            description=f"Фильтр собеседниц «{config.RATING_FILTER_PREMIUM}%+» и значок 💎 на {days} дней.",
            payload=f"premium:{days}",
            currency="XTR",                        # Telegram Stars
            prices=[LabeledPrice(label=f"Премиум на {days} дн.", amount=plan)],
        )
        await cb.answer()

    @r.message(Command("gift"))
    async def cmd_gift(message: Message):
        """/gift во время диалога — подарить текущей собеседнице премиум."""
        uid = uid_of(message.from_user.id)
        if not service.in_chat(uid):
            await service.notify(uid, "gift_unavailable")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"{days} дн. — {price} ⭐", callback_data=f"giftbuy:{days}")
            for days, price, _ in await service.prices(config.GIFT_PLANS)]])
        await message.answer("💝 Подарить собеседнице премиум — анонимно, она не узнает, от кого:", reply_markup=kb)

    @r.callback_query(F.data.startswith("giftbuy:"))
    async def cb_gift_buy(cb: CallbackQuery):
        days = cb.data.split(":")[1]
        token = await service.create_gift(uid_of(cb.from_user.id), int(days))
        if token:
            await bot.send_invoice(
                chat_id=cb.from_user.id,
                title=f"Подарок: премиум на {days} дн.",
                description="Премиум для твоей прошлой собеседницы. Она получит его анонимно.",
                payload=f"gift:{days}:{token}",
                currency="XTR",
                prices=[LabeledPrice(label=f"Подарок на {days} дн.",
                                     amount=await service.price_of(config.GIFT_PLANS, int(days)))],
            )
        await cb.answer()

    @r.pre_checkout_query()
    async def on_pre_checkout(q: PreCheckoutQuery):
        # последняя проверка перед списанием: тариф существует и цена совпадает
        try:
            parts = q.invoice_payload.split(":")
            if parts[0] == "premium":
                ok = await service.price_of(config.PREMIUM_PLANS, int(parts[1])) == q.total_amount
            elif parts[0] == "gift":
                gift = await service.db.get_gift(parts[2])
                ok = (gift is not None and gift["status"] == "pending" and gift["giver"] == uid_of(q.from_user.id)
                      and await service.price_of(config.GIFT_PLANS, gift["days"]) == q.total_amount)
            else:
                ok = False
        except (ValueError, IndexError):
            ok = False
        if await service.db.is_banned(uid_of(q.from_user.id)):
            ok = False
        await q.answer(ok=ok, error_message=None if ok else "Тариф изменился — открой меню «💎 Премиум» заново.")

    @r.message(F.successful_payment)
    async def on_paid(message: Message):
        sp = message.successful_payment
        parts = sp.invoice_payload.split(":")
        days = int(parts[1])
        if parts[0] == "gift":
            await service.gift_paid(parts[2], sp.telegram_payment_charge_id, sp.total_amount)
        else:
            await service.premium_purchased(uid_of(message.from_user.id), sp.telegram_payment_charge_id,
                                            sp.total_amount, days)
        log.info("Оплата: tg:%s, %s ⭐, %s дн., charge_id=%s (для /refund)",
                 message.from_user.id, sp.total_amount, days, sp.telegram_payment_charge_id)

    @r.message(Command("paysupport"))
    async def cmd_paysupport(message: Message):
        await message.answer(
            "💳 <b>Вопросы по оплате</b>\n\nЕсли премиум не включился или что-то пошло не так — напиши: "
            f"{config.CONTACT}. Пришли дату покупки — разберёмся и при необходимости вернём звёзды.",
            parse_mode="HTML")

    @r.message(Command("refund"), admin)
    async def cmd_refund(message: Message):
        """/refund <charge_id> — вернуть звёзды (charge_id есть в логах и в таблице payments)."""
        parts = (message.text or "").split()
        if len(parts) != 2:
            await message.answer("Формат: /refund <telegram_payment_charge_id>")
            return
        pay = await service.db.get_payment(parts[1])
        if pay is None or pay["refunded"]:
            await message.answer("Платёж не найден или уже возвращён.")
            return
        try:
            payer = pay["payer"] or pay["uid"]          # звёзды возвращаются тому, кто платил
            await bot.refund_star_payment(user_id=int(payer.split(":")[1]), telegram_payment_charge_id=parts[1])
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            await message.answer(f"Telegram не принял возврат: {e.message}")
            return
        await service.premium_refund(parts[1])
        await message.answer(f"✅ Возвращено {pay['stars']} ⭐ пользователю {pay['uid']}, премиум уменьшен на {pay['days']} дн.")

    # --- «больше не соединять» и промокоды

    @r.message(Command("block"))
    async def cmd_block(message: Message):
        await service.block(uid_of(message.from_user.id))

    @r.callback_query(F.data.startswith("blk:"))
    async def cb_block(cb: CallbackQuery):
        ok = await service.block(uid_of(cb.from_user.id), int(cb.data.split(":")[1]))
        if ok:
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
        await cb.answer()

    @r.message(Command("promo"))
    async def cmd_promo(message: Message, command: CommandObject):
        if not command.args:
            await message.answer("Напиши код после команды, например: /promo BARA2026")
            return
        await service.redeem_promo(uid_of(message.from_user.id), command.args.split()[0][:32])

    @r.callback_query(F.data == "promo_help")
    async def cb_promo_help(cb: CallbackQuery):
        await bot.send_message(cb.from_user.id, "🎟 Напиши промокод командой, например: /promo BARA2026")
        await cb.answer()

    # --- рейтинг

    @r.message(F.text == BTN_RATING)
    @r.message(Command("rating"))
    async def cmd_rating(message: Message):
        await message.answer(await service.rating_info(uid_of(message.from_user.id)), parse_mode="HTML")

    # --- достижения

    @r.message(F.text == BTN_ACH)
    @r.message(Command("achievements"))
    async def cmd_achievements(message: Message):
        await message.answer(await service.achievements_text(uid_of(message.from_user.id)))

    # --- канал

    @r.message(Command("channel"))
    async def cmd_channel(message: Message):
        if not config.CHANNEL:
            await message.answer("Канала пока нет 🙂")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📢 Открыть канал", url=channel_url())]])
        await message.answer(f"Наш канал: {config.CHANNEL}", reply_markup=kb)

    @r.message(Command("post"), F.from_user.id.in_(config.ADMIN_IDS))
    async def cmd_post(message: Message):
        """Опубликовать в канал: ответь командой /post на любое сообщение (текст, фото, видео) или /post текст."""
        if not config.CHANNEL:
            await message.answer("Канал не задан: впиши CHANNEL=@имя_канала в .env")
            return
        try:
            if message.reply_to_message:
                await bot.copy_message(config.CHANNEL, message.chat.id, message.reply_to_message.message_id)
            else:
                text = (message.text or "").partition(" ")[2].strip()
                if not text:
                    await message.answer("Ответь /post на сообщение, которое нужно опубликовать, или напиши /post текст")
                    return
                await bot.send_message(config.CHANNEL, text)
            await message.answer("✅ Опубликовано в канале")
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            await message.answer(f"Не получилось: {e.message}\nПроверь, что бот — админ канала с правом публикации.")

    # --- проверка: пропуск, /verify, /settings

    @r.callback_query(F.data == "vskip")
    async def cb_skip(cb: CallbackQuery):
        await cb.message.edit_reply_markup(reply_markup=None)
        await service.skip_verification(uid_of(cb.from_user.id))
        await cb.answer()

    @r.message(Command("verify"))
    async def cmd_verify(message: Message):
        uid = uid_of(message.from_user.id)
        st = await service.status(uid)
        if st in ("banned", "need_privacy", "need_age"):
            await service.notify(uid, st)
        else:
            await service.start_verification(uid)

    async def settings_view(uid: str):
        p = await service.profile(uid)
        user = await service.db.get_user(uid)
        rating = await service.rating_line(uid)
        premium = (f"💎 Премиум до {time.strftime('%d.%m.%Y', time.localtime(user['premium_until']))}"
                   if p["premium"] else "💎 Премиум: нет")
        free, prem = config.RATING_FILTER_FREE, config.RATING_FILTER_PREMIUM
        lines = ["⚙️ <b>Настройки</b>\n", f"Мой рейтинг: {rating}", premium, ""]
        rows = []
        if p["verified"]:
            only = p["only_verified"]
            rows.append([InlineKeyboardButton(text=("✅ " if only else "⬜ ") + "Только с проверенными",
                                              callback_data=f"set:ov:{0 if only else 1}")])
            lines.append("Только с проверенными: " + ("включено" if only else "выключено"))
        else:
            lines.append("Только с проверенными: доступно после проверки — /verify")
        mr = p["min_rating"]
        mark = lambda v: "✅ " if mr == v else ""
        rows.append([InlineKeyboardButton(text=f"{mark(0)}Все", callback_data="set:mr:0"),
                     InlineKeyboardButton(text=f"{mark(free)}⭐ {free}%+", callback_data=f"set:mr:{free}"),
                     InlineKeyboardButton(text=f"{mark(prem)}⭐ {prem}%+ 💎", callback_data=f"set:mr:{prem}")])
        lines.append(f"Рейтинг собеседниц: {'все' if not mr else f'от {mr}%'} "
                     f"(новенькие без оценок проходят всегда)")
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    @r.message(F.text == BTN_SETTINGS)
    @r.message(Command("settings"))
    async def cmd_settings(message: Message):
        text, kb = await settings_view(uid_of(message.from_user.id))
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @r.callback_query(F.data.startswith("set:"))
    async def cb_settings(cb: CallbackQuery):
        uid = uid_of(cb.from_user.id)
        _, what, value = cb.data.split(":")
        if what == "ov":
            ok = await service.set_only_verified(uid, value == "1")
        else:
            ok = await service.set_min_rating(uid, int(value))
        text, kb = await settings_view(uid)
        try:
            await cb.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        except TelegramBadRequest:
            pass
        await cb.answer("Сохранено" if ok else "Недоступно")

    # --- оценки после диалога

    @r.callback_query(F.data.startswith("r:"))
    async def cb_rate(cb: CallbackQuery):
        _, dialog_id, value = cb.data.split(":")
        ok = await service.rate(uid_of(cb.from_user.id), int(dialog_id), int(value))
        mark = "👍" if int(value) > 0 else "👎"
        try:
            await cb.message.edit_text(f"{SYSTEM['rated']} {mark}" if ok else SYSTEM["rate_expired"])
        except TelegramBadRequest:
            pass
        await cb.answer()

    @r.callback_query(F.data.startswith("rep:"))
    async def cb_report_after(cb: CallbackQuery):
        await service.report(uid_of(cb.from_user.id), int(cb.data.split(":")[1]))
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        await cb.answer()

    @r.message(Command("user"), admin)
    async def cmd_user(message: Message):
        target = parse_target(message.text)
        info = await service.user_info(target) if target else None
        if not info:
            await message.answer("Формат: /user tg:123456 или /user app:abcdef (пользователь должен существовать)")
            return
        await message.answer(
            f"👤 {info['uid']}\n"
            f"Возраст: {info['age']}\n"
            f"Проверка: {'✅ пройдена' if info['verified'] else '— нет'}\n"
            f"Оценки: 👍 {info['likes']} / 👎 {info['dislikes']}\n"
            f"Диалогов: {info['dialogs']}, достижений: {info['achievements']}\n"
            f"Рейтинг: {str(info['rating_pct']) + '%' if info['rating_pct'] is not None else 'новенькая'}\n"
            f"Премиум: {time.strftime('%d.%m.%Y', time.localtime(info['premium_until'])) if info['premium_until'] > time.time() else 'нет'}\n"
            f"Жалоб на неё: {info['reports']}\n"
            f"Бан: {'🚫 да' if info['banned'] else 'нет'}\n"
            f"Сейчас онлайн: {'да' if info['online'] else 'нет'}"
        )

    # --- проверка: решения модераторов

    @r.callback_query(F.data.startswith("v:"))
    async def cb_verify(cb: CallbackQuery):
        await verify_decision(cb, service, msg_bot=bot, main_bot=bot)

    # --- кнопки

    @r.message(F.text == BTN_SEARCH)
    @r.message(Command("search"))
    async def on_search(message: Message):
        await auto_verify_admin(message.from_user.id)
        await service.search(uid_of(message.from_user.id))

    @r.message(F.text == BTN_NEXT)
    @r.message(Command("next"))
    async def on_next(message: Message):
        await service.next(uid_of(message.from_user.id))

    @r.message(F.text == BTN_CANCEL)
    @r.message(Command("cancel"))
    async def on_cancel(message: Message):
        await service.stop(uid_of(message.from_user.id))

    @r.message(F.text == BTN_STOP)
    @r.message(Command("stop"))
    async def on_stop(message: Message):
        await service.stop(uid_of(message.from_user.id))

    @r.message(F.text == BTN_REPORT)
    @r.message(Command("report"))
    async def on_report(message: Message):
        await service.report(uid_of(message.from_user.id))

    # --- всё остальное: ввод возраста или сообщение собеседнице

    @r.message()
    async def on_any(message: Message):
        uid = uid_of(message.from_user.id)
        if service.in_chat(uid):
            await service.relay(uid, message_to_msg(message))
            return
        st = await service.status(uid)
        if st == "need_age":
            text = (message.text or "").strip()
            if not text.isdigit():
                await message.answer("Напиши возраст числом, например: 17")
                return
            err = await service.set_age(uid, int(text))
            if err:
                await message.answer(err)
                return
            await auto_verify_admin(message.from_user.id)
            st = await service.status(uid)
            if st == "ok":
                await message.answer("Готово! ✅\n\n" + HELP_TEXT, parse_mode="HTML", reply_markup=current_kb(uid))
            else:
                await service.notify(uid, st)
        elif st in ("need_verify", "ok") and (message.video_note or message.video) \
                and not (await service.profile(uid))["verified"]:
            # кружок вне диалога от непроверенной = заявка на проверку
            if message.forward_origin is not None:
                # пересланное видео могло быть записано кем угодно — нужен свой свежий кружок
                await message.answer("⚠️ Пересланные кружки не принимаются. Запиши новый сама — "
                                     "с заданием из /verify.")
                return
            if message.video_note:
                media = Media("video_note", message.video_note.file_id, mime="video/mp4")
            else:
                media = Media("video", message.video.file_id, mime=message.video.mime_type or "video/mp4")
            await service.submit_verification(uid, media, {"chat": message.chat.id, "msg": message.message_id})
        elif st == "need_verify":
            await service.notify(uid, "need_verify")
        elif st != "ok":
            await service.notify(uid, st)
        else:
            await service.notify(uid, "not_in_chat")

    return root


# ---------------------------------------------------------------- решения модераторов (общие для всех ботов)

async def verify_decision(cb: CallbackQuery, service: ChatService, msg_bot: Bot, main_bot: Bot):
    """Кнопка под кружком. msg_bot — бот, который прислал кружок модераторам; main_bot — основной (у девушки)."""
    if cb.from_user.id not in config.MODERATOR_IDS:
        await cb.answer("Нет доступа", show_alert=True)
        return
    _, action, ver_id = cb.data.split(":")
    ver = await service.decide_verification(int(ver_id), action, uid_of(cb.from_user.id))
    if ver is None:
        await cb.answer("Уже проверено другим модератором")
        try:
            await cb.message.delete()
        except TelegramBadRequest:
            pass
        return
    # удаляем видео отовсюду: у всех модераторов и у самой пользовательницы
    for chat_id, msg_id in json.loads(ver["mod_msgs"] or "[]"):
        try:
            await msg_bot.delete_message(chat_id, msg_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    if ver["user_ref"]:
        ref = json.loads(ver["user_ref"])
        try:
            await main_bot.delete_message(ref["chat"], ref["msg"])
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    labels = {"ok": "✅ Принята", "not_girl": "❌ Отклонена (не девушка)",
              "bad_task": "❌ Отклонена (нет задания)", "ban": "🚫 Забанена"}
    await cb.answer(f"Проверка #{ver_id}: {labels.get(action, action)}")
    try:
        await msg_bot.send_message(cb.from_user.id, f"Проверка #{ver_id} ({ver['uid']}): {labels.get(action, action)}")
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def report_decision(cb: CallbackQuery, service: ChatService):
    """Кнопки «Забанить / Закрыть» под жалобой."""
    if cb.from_user.id not in config.MODERATOR_IDS:
        await cb.answer("Только для модераторов", show_alert=True)
        return
    _, action, report_id = cb.data.split(":")
    rep = await service.db.get_report(int(report_id))
    who = cb.from_user.full_name
    if rep is None:
        result = "Жалоба уже удалена (старше 30 дней)"
    elif action == "ban":
        await service.ban(rep["reported"])
        await service.db.set_report_status(int(report_id), "banned")
        result = f"🚫 {rep['reported']} забанена — {who}"
    else:
        await service.db.set_report_status(int(report_id), "closed")
        result = f"✅ Закрыто без бана — {who}"
    try:
        await cb.message.edit_text(f"{cb.message.text}\n\n{result}", reply_markup=None)
    except TelegramBadRequest:
        pass
    await cb.answer(result[:200])


def build_verify_router(service: ChatService, main_bot: Bot, verify_bot: Bot) -> Router:
    """@bara_verifbot: присылает кружки на проверку, принимает решения модераторов."""
    r = Router()

    @r.message(CommandStart())
    async def start(message: Message):
        if message.from_user.id in config.MODERATOR_IDS:
            await message.answer("✅ Готово! Сюда будут приходить кружки на проверку с кнопками решения.")
        else:
            await message.answer("Это служебный бот BaraChat для модераторов.")

    @r.callback_query(F.data.startswith("v:"))
    async def cb(cbq: CallbackQuery):
        await verify_decision(cbq, service, msg_bot=verify_bot, main_bot=main_bot)

    return r


def build_reports_router(service: ChatService) -> Router:
    """@bara_reportbot: присылает жалобы, принимает решения модераторов, умеет /setreports в группе."""
    r = Router()

    @r.message(CommandStart())
    async def start(message: Message):
        if message.from_user.id in config.MODERATOR_IDS:
            await message.answer("✅ Готово! Сюда будут приходить жалобы с кнопками «Забанить / Закрыть».\n"
                                 "Хочешь в группу — добавь меня туда и напиши в группе /setreports")
        else:
            await message.answer("Это служебный бот BaraChat для модераторов.")

    @r.message(Command("chatid"), F.from_user.id.in_(config.ADMIN_IDS))
    async def chatid(message: Message):
        await message.reply(f"ID этого чата: <code>{message.chat.id}</code>", parse_mode="HTML")

    @r.message(Command("setreports"), F.from_user.id.in_(config.ADMIN_IDS))
    async def setreports(message: Message):
        if message.chat.type == "private":
            await message.answer("Напиши эту команду в группе, куда должны приходить жалобы.")
            return
        config.REPORTS_CHAT_ID = message.chat.id
        await service.db.set_setting("reports_chat_id", str(message.chat.id))
        await message.reply("✅ Теперь жалобы будут приходить сюда.")

    @r.callback_query(F.data.startswith("rpt:"))
    async def cb(cbq: CallbackQuery):
        await report_decision(cbq, service)

    return r


async def _as_upload(transport: "TelegramTransport", sender: Bot, media: Media, file_id: str | None, kind: str):
    """file_id в Telegram у каждого бота свой: если шлёт другой бот — скачиваем у основного и загружаем заново."""
    if file_id and sender is transport.bot:
        return file_id
    if file_id:
        data, _ = await transport.fetch(file_id)
        return BufferedInputFile(data, filename=FILENAMES.get(kind, "file"))
    return transport._file(media) if media else None


def make_admin_notify(bot: Bot, media: MediaStore, transport: "TelegramTransport | None" = None):
    async def admin_notify(report_id: int, reporter: str, reported: str, history: list):
        lines = []
        for e in history:
            who = "👤 Жалобщица" if e["from"] == reporter else "⚠️ Нарушитель"
            lines.append(f"{who} [{e['kind']}]: {e.get('text') or ''}"[:300])
        if reporter == config.RATING_REPORTER:
            text = (f"📉 Очень низкий рейтинг (#{report_id})\nКто: {reported}\n"
                    + "\n".join(e.get("text") or "" for e in history)
                    + "\n\nПохоже, на неё часто жалуются оценками. Посмотри /user и реши, банить ли.")
        else:
            text = (f"🚩 Жалоба #{report_id}\nОт: {reporter}\nНа: {reported}\n\n"
                    + ("\n".join(lines) or "(сообщений не было)"))
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🚫 Забанить", callback_data=f"rpt:ban:{report_id}"),
            InlineKeyboardButton(text="✅ Закрыть", callback_data=f"rpt:ok:{report_id}"),
        ]])
        # жалобы — в отдельный чат, если он настроен; иначе — админам в личку
        targets = [config.REPORTS_CHAT_ID] if config.REPORTS_CHAT_ID else list(config.ADMIN_IDS)
        for admin in targets:
            try:
                for e in history:
                    if e["from"] != reported or e["kind"] not in SPOILER_KINDS:
                        continue
                    file = e.get("tg_file_id")
                    if file and transport is not None and bot is not transport.bot:
                        file = await _as_upload(transport, bot, None, file, e["kind"])
                    if not file and e.get("media_id") and media.get(e["media_id"]):
                        file = BufferedInputFile(media.get(e["media_id"])[0], filename=FILENAMES[e["kind"]])
                    if file:
                        send = {"photo": bot.send_photo, "video": bot.send_video,
                                "animation": bot.send_animation}[e["kind"]]
                        await send(admin, file, has_spoiler=True, caption=f"Жалоба #{report_id}")
                await bot.send_message(admin, text[:4000], reply_markup=kb)
            except (TelegramForbiddenError, TelegramBadRequest) as err:
                log.warning("admin notify failed %s: %s", admin, err)

    return admin_notify


def make_moderator_notify(transport: "TelegramTransport", sender: Bot | None = None):
    bot = sender or transport.bot          # кто присылает кружки модераторам (основной или @bara_verifbot)

    async def moderator_notify(ver_id: int, uid: str, challenge: str, media: Media) -> list:
        """Шлёт видео и кнопки всем модераторам. Возвращает [(chat_id, message_id), ...] для удаления."""
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Принять", callback_data=f"v:ok:{ver_id}")],
            [InlineKeyboardButton(text="❌ Не девушка", callback_data=f"v:not_girl:{ver_id}"),
             InlineKeyboardButton(text="❌ Нет задания", callback_data=f"v:bad_task:{ver_id}")],
            [InlineKeyboardButton(text="🚫 Бан", callback_data=f"v:ban:{ver_id}")],
        ])
        text = f"📹 Проверка #{ver_id}\nКто: {uid}\nЗадание: {challenge}"
        sent = []
        try:
            upload = await _as_upload(transport, bot, media, media.tg_file_id, media.kind)
        except Exception:
            log.exception("Не удалось скачать кружок для модераторов")
            return sent
        for mod in config.MODERATOR_IDS:
            try:
                # BufferedInputFile одноразовый — для каждого модератора свежая копия
                file = (BufferedInputFile(upload.data, filename=upload.filename)
                        if isinstance(upload, BufferedInputFile) else upload)
                if file is None:
                    continue
                if media.kind == "video_note" and media.tg_file_id:
                    m1 = await bot.send_video_note(mod, file, protect_content=True)
                else:
                    m1 = await bot.send_video(mod, file, protect_content=True)
                m2 = await bot.send_message(mod, text, reply_markup=kb)
                sent += [(mod, m1.message_id), (mod, m2.message_id)]
            except (TelegramBadRequest, TelegramForbiddenError) as err:
                log.warning("Не удалось отправить проверку модератору %s: %s", mod, err)
        return sent

    return moderator_notify
