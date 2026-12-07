"""Ядро чата. Ничего не знает про Telegram или приложение — работает через Transport.

Каждая платформа (адаптер) регистрирует свой Transport и вызывает методы сервиса:
search / next / stop / report / relay / delete / disconnect.
"""

import logging
import random
import secrets
import time
from typing import Awaitable, Callable, Protocol

from . import config
from .db import DB
from . import achievements
from .matcher import Matcher, Seeker
from .media import MediaStore
from .models import Media, Msg, split_uid
from .texts import GESTURES, RATING_INFO, REJECT_REASONS, REJECT_RETRY, SYSTEM, VERIFY_INTRO, WORDS

log = logging.getLogger("core")


class Transport(Protocol):
    platform: str

    async def deliver(self, ext_id: str, msg: Msg) -> bool:
        """Доставить сообщение собеседника. False — получатель недоступен (ушёл/заблокировал)."""

    async def system(self, ext_id: str, event: str, text: str) -> bool:
        """Системное уведомление (matched, partner_left, ...)."""

    async def ask_rating(self, ext_id: str, dialog_id: int, text: str) -> bool:
        """Предложить оценить собеседницу (👍/👎) после диалога."""

    async def edit(self, ext_id: str, msg_id: str, text: str, kind: str) -> bool:
        """Изменить ранее доставленное сообщение (текст или подпись)."""


class ChatService:
    def __init__(self, db: DB, media: MediaStore):
        self.db = db
        self.media = media
        self.matcher = Matcher()
        self.transports: dict[str, Transport] = {}
        # (dialog_id, кто оценивает) -> (кого оценивает, когда диалог закончился)
        self.pending_ratings: dict[tuple[int, str], tuple[str, float]] = {}
        # недавние диалоги — чтобы можно было пожаловаться после выхода:
        # (dialog_id, участник) -> {"other", "buf", "t", "reported"};  участник -> последний dialog_id
        self.recent: dict[tuple[int, str], dict] = {}
        self.dialogs_done: dict[str, int] = {}          # сколько диалогов завершила (для напоминания о канале)
        self.last_dialog: dict[str, int] = {}
        # (report_id, reporter, reported, history) — задаёт адаптер, который умеет слать админам
        self.admin_notify: Callable[[int, str, str, list], Awaitable[None]] | None = None
        # (ver_id, uid, challenge, media) -> список отправленных модераторам сообщений
        self.moderator_notify: Callable[[int, str, str, Media], Awaitable[list]] | None = None

    def register(self, transport: Transport):
        self.transports[transport.platform] = transport

    # ---------------------------------------------------------------- helpers

    async def notify(self, uid: str, event: str, text: str | None = None):
        platform, ext = split_uid(uid)
        t = self.transports.get(platform)
        if text is None:
            text = await self.challenge_text(uid) if event == "need_verify" else SYSTEM[event]
        if t:
            try:
                await t.system(ext, event, text)
            except Exception:
                log.exception("notify failed %s %s", uid, event)

    async def status(self, uid: str) -> str:
        """banned / need_privacy / need_age / need_verify / ok

        need_verify — только самый первый раз: девушка ещё не решила, проходить проверку или пропустить.
        Пропустившие и ожидающие проверки общаются как «не проверенные»."""
        if await self.db.is_banned(uid):
            return "banned"
        user = await self.db.ensure_user(uid)
        if not user["privacy_accepted"]:
            return "need_privacy"
        if user["age"] is None:
            return "need_age"
        if config.REQUIRE_VERIFICATION and not user["verified"] and not user["verify_skipped"]:
            ver = await self.db.open_verification(uid)
            if not (ver and ver["status"] == "pending") and await self.db.count_rejected(uid) == 0:
                return "need_verify"
        return "ok"

    async def profile(self, uid: str) -> dict:
        """Состояние проверки и настройки — для интерфейса."""
        user = await self.db.get_user(uid)
        ver = await self.db.open_verification(uid)
        return {
            "verified": bool(user and user["verified"]),
            "pending": bool(ver and ver["status"] == "pending"),
            "only_verified": bool(user and user["only_verified"] and user["verified"]),
            "min_rating": await self.effective_min_rating(uid) if user else 0,
            "premium": await self.is_premium(uid),
            "premium_until": user["premium_until"] if user else 0,
            "badge": bool(user and user["premium_badge"]),
            "rating": await self.rating_pct(uid) if user else None,
        }

    async def can_submit_verification(self, uid: str) -> bool:
        p = await self.profile(uid)
        return (not p["verified"] and not p["pending"]
                and await self.db.count_rejected(uid) < config.MAX_VERIFY_ATTEMPTS)

    # ---------------------------------------------------------------- проверка

    async def challenge_text(self, uid: str) -> str:
        """Текст задания; создаёт новое задание, если открытого нет."""
        if await self.db.count_rejected(uid) >= config.MAX_VERIFY_ATTEMPTS:
            return SYSTEM["verify_limit"]
        ver = await self.db.open_verification(uid)
        if ver is None:
            challenge = f"{random.choice(GESTURES)} и скажи слово «{random.choice(WORDS)}»"
            await self.db.create_challenge(uid, challenge)
        else:
            challenge = ver["challenge"]
        return VERIFY_INTRO.format(challenge=challenge)

    async def start_verification(self, uid: str):
        """/verify — показать задание (или объяснить, почему нельзя)."""
        p = await self.profile(uid)
        if p["verified"]:
            await self.notify(uid, "already_verified")
        elif p["pending"]:
            await self.notify(uid, "verify_pending")
        elif self.in_chat(uid):
            await self.notify(uid, "verify_in_chat")
        else:
            await self.notify(uid, "need_verify")    # задание или verify_limit

    async def skip_verification(self, uid: str):
        await self.db.ensure_user(uid)
        await self.db.set_flag(uid, "verify_skipped", True)
        await self.notify(uid, "verify_skipped")

    async def set_only_verified(self, uid: str, value: bool) -> bool:
        if value and not (await self.profile(uid))["verified"]:
            await self.notify(uid, "only_verified_locked")
            return False
        await self.db.set_flag(uid, "only_verified", value)
        return True

    async def submit_verification(self, uid: str, media: Media, user_ref: dict | None = None) -> bool:
        """Пользователь прислал видео. Отправляем модераторам."""
        p = await self.profile(uid)
        if p["verified"]:
            await self.notify(uid, "already_verified")
            return False
        if p["pending"]:
            await self.notify(uid, "verify_pending")
            return False
        if await self.db.count_rejected(uid) >= config.MAX_VERIFY_ATTEMPTS:
            await self.notify(uid, "verify_limit")
            return False
        await self.challenge_text(uid)                 # гарантирует, что задание создано
        ver = await self.db.open_verification(uid)
        await self.db.mark_pending(ver["id"], user_ref)
        await self.notify(uid, "verify_sent")
        if self.moderator_notify:
            try:
                msgs = await self.moderator_notify(ver["id"], uid, ver["challenge"], media)
                await self.db.set_mod_msgs(ver["id"], msgs)
            except Exception:
                log.exception("moderator_notify failed")
        else:
            log.warning("Нет модераторов: проверка #%s ждёт", ver["id"])
        return True

    async def decide_verification(self, ver_id: int, action: str, moderator: str):
        """action: ok / not_girl / bad_task / ban. Возвращает строку проверки или None, если уже решено."""
        status = "approved" if action == "ok" else "rejected"
        if not await self.db.decide_verification(ver_id, status, None if action == "ok" else action, moderator):
            return None
        ver = await self.db.get_verification(ver_id)
        uid = ver["uid"]
        if action == "ok":
            await self.db.set_verified(uid, True)
            await self.notify(uid, "verify_ok")
            await self.check_achievements(uid)
        elif action == "ban":
            await self.ban(uid)
        else:
            reason = REJECT_REASONS.get(action, "Проверка не пройдена.")
            if await self.db.count_rejected(uid) >= config.MAX_VERIFY_ATTEMPTS:
                await self.notify(uid, "verify_rejected", f"❌ {reason}\n\n" + SYSTEM["verify_limit"])
            else:
                await self.notify(uid, "verify_rejected", f"❌ {reason}\n{REJECT_RETRY}")
        return ver

    def in_chat(self, uid: str) -> bool:
        return uid in self.matcher.partner

    async def _end(self, uid: str, notify_self: bool, ask_rating: bool = True) -> tuple[str | None, list]:
        other, buf, dialog_id = await self.matcher.end(uid)
        if other and dialog_id is not None:
            self._remember(dialog_id, uid, other, buf)
        if other and {e.get("from") for e in buf} >= {uid, other}:
            # диалог засчитывается, только если писали обе (защита от накрутки перебором)
            for u in (uid, other):
                await self.db.incr(u, "dialogs_count")
                await self.check_achievements(u)
                await self._maybe_reward_referral(u)
        if other:
            await self.notify(other, "partner_left")
            if notify_self:
                await self.notify(uid, "ended")
            if ask_rating and dialog_id is not None:
                await self._ask_ratings(dialog_id, uid, other, buf)
            if config.CHANNEL:
                for u in (uid, other):
                    self.dialogs_done[u] = self.dialogs_done.get(u, 0) + 1
                    if self.dialogs_done[u] % config.CHANNEL_PROMO_EVERY == 0:
                        await self.notify(u, "channel_promo", SYSTEM["channel_promo"].format(channel=config.CHANNEL))
        return other, buf

    # ---------------------------------------------------------------- оценки

    RATING_TTL = 24 * 3600     # сколько часов можно оценить после диалога

    async def _ask_ratings(self, dialog_id: int, a: str, b: str, buf: list):
        now = time.time()
        # чистим старые
        for k in [k for k, (_, t) in self.pending_ratings.items() if now - t > self.RATING_TTL]:
            del self.pending_ratings[k]
        for rater, rated in ((a, b), (b, a)):
            # оценивать есть смысл, только если собеседница что-то писала
            if not any(e.get("from") == rated for e in buf):
                continue
            self.pending_ratings[(dialog_id, rater)] = (rated, now)
            platform, ext = split_uid(rater)
            t = self.transports.get(platform)
            if t and hasattr(t, "ask_rating"):
                try:
                    await t.ask_rating(ext, dialog_id, SYSTEM["rate"])
                except Exception:
                    log.exception("ask_rating failed")

    async def rate(self, rater: str, dialog_id: int, value: int) -> bool:
        """True — оценка принята, False — уже оценено или устарело."""
        item = self.pending_ratings.pop((dialog_id, rater), None)
        if item is None or time.time() - item[1] > self.RATING_TTL:
            return False
        await self.db.add_rating(rater, item[0], value)
        if value > 0:
            await self.check_achievements(item[0])
        await self._after_rating(item[0])
        return True

    # ---------------------------------------------------------------- источники и приглашения

    async def register_start(self, uid: str, payload: str | None) -> bool:
        """Первый вход: запоминаем, откуда пришла. payload: 'ref_<id>' — приглашение, иначе — метка источника.
        Возвращает True, если пользователь новый."""
        is_new = await self.db.get_user(uid) is None
        await self.db.ensure_user(uid)
        if not is_new or not payload:
            return is_new
        platform = uid.split(":", 1)[0]
        if payload.startswith("ref_"):
            inviter = f"{platform}:{payload[4:]}"
            if inviter != uid and await self.db.get_user(inviter) is not None:
                await self.db.set_origin(uid, "ref", inviter)
        else:
            await self.db.set_origin(uid, payload[:32], None)
        return is_new

    async def _maybe_reward_referral(self, uid: str):
        """Первый настоящий диалог приглашённой → обеим по REFERRAL_DAYS дней премиума."""
        user = await self.db.get_user(uid)
        if not user or not user["referred_by"] or user["referral_rewarded"] or user["dialogs_count"] != 1:
            return
        inviter = user["referred_by"]
        await self.db.mark_referral_rewarded(uid)
        days = config.REFERRAL_DAYS
        await self.grant_premium(uid, days)
        await self.notify(uid, "referral_invited", SYSTEM["referral_invited"].format(days=days))
        if await self.db.get_user(inviter) is None or await self.db.is_banned(inviter):
            return
        if (await self.db.referral_stats(inviter))["month"] > config.REFERRAL_MAX_PER_MONTH:
            return                                   # лимит наград в месяц
        await self.grant_premium(inviter, days)
        await self.notify(inviter, "referral_inviter", SYSTEM["referral_inviter"].format(days=days))

    async def check_achievements(self, uid: str):
        """Выдать заработанные достижения и сообщить о каждом новом."""
        metrics = await self.db.metrics(uid)
        if not metrics:
            return
        for code, title, desc, _, _ in achievements.due(metrics, await self.db.achievements_of(uid)):
            if await self.db.grant(uid, code):
                await self.notify(uid, "achievement", SYSTEM["achievement"].format(title=title, desc=desc))

    async def achievements_text(self, uid: str) -> str:
        return achievements.render(await self.db.metrics(uid), await self.db.achievements_of(uid))

    async def user_info(self, uid: str) -> dict | None:
        user = await self.db.get_user(uid)
        if user is None:
            return None
        up, down = await self.db.rating_of(uid)
        return {
            "uid": uid, "age": user["age"], "verified": bool(user["verified"]),
            "likes": up, "dislikes": down, "reports": await self.db.reports_against(uid),
            "banned": await self.db.is_banned(uid),
            "achievements": len(await self.db.achievements_of(uid)), "dialogs": user["dialogs_count"],
            "premium_until": user["premium_until"], "rating_pct": await self.rating_pct(uid), "online": self.in_chat(uid) or self.matcher.in_queue(uid),
        }

    # ---------------------------------------------------------------- действия

    async def search(self, uid: str) -> str:
        st = await self.status(uid)
        if st != "ok":
            await self.notify(uid, st)
            return st
        if self.in_chat(uid):
            await self.notify(uid, "already_in_chat")
            return "in_chat"
        if self.matcher.in_queue(uid):
            await self.notify(uid, "already_searching")
            return "searching"
        if await self.db.touch_day(uid):
            await self.check_achievements(uid)
        user = await self.db.get_user(uid)
        me = Seeker(uid, user["age"], bool(user["verified"]), bool(user["only_verified"] and user["verified"]),
                    rating=await self.rating_pct(uid), min_rating=await self.effective_min_rating(uid),
                    blocked=frozenset(await self.db.blocks_involving(uid)))
        other = await self.matcher.search(me)
        if other is None:
            await self.notify(uid, "searching")
            return "searching"
        other_user = await self.db.get_user(other)
        badge = lambda u: SYSTEM["badge_verified"] if u and u["verified"] else SYSTEM["badge_unverified"]
        await self.notify(uid, "matched", f"{SYSTEM['matched']}\n{badge(other_user)}\n{await self.rating_line(other)}"
                                          + await self.premium_line(other))
        await self.notify(other, "matched", f"{SYSTEM['matched']}\n{badge(user)}\n{await self.rating_line(uid)}"
                                            + await self.premium_line(uid))
        return "matched"

    # ---------------------------------------------------------------- рейтинг и премиум

    async def rating_pct(self, uid: str) -> int | None:
        """% 👍 от всех оценок; None, если оценок меньше RATING_MIN_VOTES."""
        likes, dislikes = await self.db.rating_of(uid, config.RATING_WINDOW)
        if likes + dislikes < config.RATING_MIN_VOTES:
            return None
        return round(100 * likes / (likes + dislikes))

    async def rating_line(self, uid: str) -> str:
        pct = await self.rating_pct(uid)
        if pct is None:
            return SYSTEM["rating_new"]
        likes, _ = await self.db.rating_of(uid, config.RATING_WINDOW)
        return SYSTEM["rating"].format(pct=pct, likes=likes)

    async def rating_info(self, uid: str) -> str:
        """Подробный рейтинг для /rating."""
        up, down = await self.db.rating_of(uid, config.RATING_WINDOW)
        up_all, down_all = await self.db.rating_of(uid)
        pct = await self.rating_pct(uid)
        if pct is None:
            hint = ""
        elif pct >= config.RATING_FILTER_PREMIUM:
            hint = "\n🌟 Отличный рейтинг — тебя видят все, даже с фильтром 80%+."
        elif pct >= config.RATING_FILTER_FREE:
            hint = "\n👌 Тебя видят все, кроме тех, у кого фильтр 80%+."
        else:
            hint = "\n💛 Сейчас тебя не видят собеседницы с фильтром 50%+. Пара хороших диалогов — и рейтинг вырастет."
        return RATING_INFO.format(line=await self.rating_line(uid), window=config.RATING_WINDOW, up=up, down=down,
                                  up_all=up_all, down_all=down_all, min_votes=config.RATING_MIN_VOTES, hint=hint)

    async def _after_rating(self, uid: str):
        """После новой оценки: подсказка при низком рейтинге, модератору — если совсем плохо."""
        user = await self.db.get_user(uid)
        pct = await self.rating_pct(uid)
        if user is None or pct is None:
            return
        # мягкая подсказка — один раз, пока рейтинг снова не поднимется до 50%
        if pct < config.RATING_LOW_WARN and not user["low_rating_warned"]:
            await self.db.set_int(uid, "low_rating_warned", 1)
            await self.notify(uid, "rating_low")
        elif pct >= config.RATING_LOW_WARN and user["low_rating_warned"]:
            await self.db.set_int(uid, "low_rating_warned", 0)
        # совсем низкий рейтинг при большом числе оценок — пусть посмотрит модератор (бот сам не банит)
        up, down = await self.db.rating_of(uid, config.RATING_WINDOW)
        if up + down >= config.RATING_FLAG_VOTES and pct < config.RATING_FLAG_PCT and not user["low_rating_flagged"]:
            await self.db.set_int(uid, "low_rating_flagged", 1)
            note = [{"from": uid, "kind": "text", "text": f"Рейтинг {pct}% (👍 {up} / 👎 {down} из последних оценок)",
                     "tg_file_id": None, "media_id": None}]
            await self._file_report(config.RATING_REPORTER, uid, note)
        elif pct >= 2 * config.RATING_FLAG_PCT and user["low_rating_flagged"]:
            await self.db.set_int(uid, "low_rating_flagged", 0)

    async def is_premium(self, uid: str) -> bool:
        user = await self.db.get_user(uid)
        return bool(user and user["premium_until"] > time.time())

    async def premium_line(self, uid: str) -> str:
        """Строка «💎 У собеседницы премиум» — только если премиум активен и значок включён."""
        user = await self.db.get_user(uid)
        if user and user["premium_badge"] and await self.is_premium(uid):
            return "\n" + SYSTEM["badge_premium"]
        return ""

    async def set_badge(self, uid: str, on: bool) -> bool:
        if on and not await self.is_premium(uid):
            return False
        await self.db.set_int(uid, "premium_badge", int(on))
        return True

    async def premium_purchased(self, uid: str, charge_id: str, stars: int, days: int) -> bool:
        """Успешная оплата Stars. Повторное уведомление о том же платеже игнорируем."""
        if not await self.db.add_payment(uid, charge_id, stars, days):
            return False
        await self.grant_premium(uid, days)
        user = await self.db.get_user(uid)
        until = time.strftime("%d.%m.%Y", time.localtime(user["premium_until"]))
        await self.notify(uid, "premium_bought", SYSTEM["premium_bought"].format(until=until))
        return True

    # --- «больше не соединять»

    async def block(self, uid: str, dialog_id: int | None = None) -> bool:
        """Во время диалога — блок текущей собеседницы (и диалог завершается); после — прошлой (окно 30 мин)."""
        if dialog_id is None and self.in_chat(uid):
            other = self.matcher.partner[uid]
            await self.db.add_block(uid, other)
            await self._end(uid, notify_self=False, ask_rating=False)
            await self.notify(uid, "blocked_ok")
            return True
        if dialog_id is None:
            dialog_id = self.last_dialog.get(uid)
        item = self.recent.get((dialog_id, uid)) if dialog_id is not None else None
        if item is None or time.time() - item["t"] > config.REPORT_WINDOW_SEC:
            await self.notify(uid, "block_unavailable")
            return False
        await self.db.add_block(uid, item["other"])
        await self.notify(uid, "blocked_ok")
        return True

    # --- промокоды и акции

    async def redeem_promo(self, uid: str, code: str) -> bool:
        code = code.strip().upper()
        promo = await self.db.get_promo(code)
        if (promo is None or not promo["active"] or promo["used"] >= promo["max_uses"]
                or (promo["expires_at"] and promo["expires_at"] < time.time())):
            await self.notify(uid, "promo_bad")
            return False
        await self.db.ensure_user(uid)
        if not await self.db.use_promo(code, uid):
            again = await self.db.scalar("SELECT COUNT(*) FROM promo_uses WHERE code = ? AND uid = ?", (code, uid))
            await self.notify(uid, "promo_used" if again else "promo_bad")
            return False
        await self.grant_premium(uid, promo["days"])
        user = await self.db.get_user(uid)
        until = time.strftime("%d.%m.%Y", time.localtime(user["premium_until"]))
        await self.notify(uid, "promo_ok", SYSTEM["promo_ok"].format(days=promo["days"], until=until))
        return True

    async def sale(self) -> tuple[int, int]:
        """(скидка %, до какого времени) — или (0, 0), если акции нет."""
        pct = int(await self.db.get_setting("sale_percent") or 0)
        until = int(await self.db.get_setting("sale_until") or 0)
        if pct <= 0 or until < time.time():
            return 0, 0
        return pct, until

    async def set_sale(self, percent: int, until: int):
        await self.db.set_setting("sale_percent", str(percent))
        await self.db.set_setting("sale_until", str(until))

    async def prices(self, plans: list) -> list[tuple[int, int, int]]:
        """[(дней, цена сейчас, обычная цена)] с учётом акции."""
        pct, _ = await self.sale()
        return [(days, max(1, round(stars * (100 - pct) / 100)) if pct else stars, stars) for days, stars in plans]

    async def price_of(self, plans: list, days: int) -> int | None:
        return {d: p for d, p, _ in await self.prices(plans)}.get(days)

    # --- подарок премиума собеседнице

    async def create_gift(self, giver: str, days: int) -> str | None:
        """Готовит подарок ТЕКУЩЕЙ собеседнице (только во время диалога). Возвращает токен для счёта или None."""
        recipient = self.matcher.partner.get(giver)
        if recipient is None or days not in dict(config.GIFT_PLANS) or await self.db.is_banned(recipient):
            await self.notify(giver, "gift_unavailable")
            return None
        token = secrets.token_hex(8)
        await self.db.create_gift(token, giver, recipient, days)   # получательница зафиксирована сразу
        return token

    async def gift_paid(self, token: str, charge_id: str, stars: int) -> bool:
        gift = await self.db.get_gift(token)
        if gift is None or gift["status"] != "pending":
            return False
        if not await self.db.add_payment(gift["recipient"], charge_id, stars, gift["days"], payer=gift["giver"]):
            return False
        await self.db.mark_gift_paid(token)
        await self.grant_premium(gift["recipient"], gift["days"])
        user = await self.db.get_user(gift["recipient"])
        until = time.strftime("%d.%m.%Y", time.localtime(user["premium_until"]))
        await self.notify(gift["recipient"], "gift_received",
                          SYSTEM["gift_received"].format(days=gift["days"], until=until))
        await self.notify(gift["giver"], "gift_sent", SYSTEM["gift_sent"].format(days=gift["days"]))
        return True

    async def premium_refund(self, charge_id: str):
        """После возврата звёзд — убрать оплаченные дни. Возвращает платёж или None."""
        pay = await self.db.get_payment(charge_id)
        if pay is None or pay["refunded"]:
            return None
        await self.db.mark_refunded(charge_id)
        user = await self.db.get_user(pay["uid"])
        if user:
            await self.db.set_int(pay["uid"], "premium_until", max(0, user["premium_until"] - pay["days"] * 86400))
        await self.notify(pay["uid"], "premium_refunded", SYSTEM["premium_refunded"].format(days=pay["days"]))
        return pay

    async def grant_premium(self, uid: str, days: int):
        user = await self.db.ensure_user(uid)
        start = max(time.time(), user["premium_until"])
        await self.db.set_int(uid, "premium_until", int(start + days * 86400))

    async def effective_min_rating(self, uid: str) -> int:
        """Фильтр, который реально действует: премиум закончился — 80% превращается в 50%."""
        user = await self.db.get_user(uid)
        value = user["min_rating"] if user else 0
        if value > config.RATING_FILTER_FREE and not await self.is_premium(uid):
            return config.RATING_FILTER_FREE
        return value

    async def set_min_rating(self, uid: str, value: int) -> bool:
        if value not in (0, config.RATING_FILTER_FREE, config.RATING_FILTER_PREMIUM):
            return False
        if value > config.RATING_FILTER_FREE and not await self.is_premium(uid):
            await self.notify(uid, "rating_premium_only", SYSTEM["rating_premium_only"].format(
                pct=value, free=config.RATING_FILTER_FREE))
            return False
        await self.db.set_int(uid, "min_rating", value)
        return True

    async def next(self, uid: str) -> str:
        await self._end(uid, notify_self=False)
        return await self.search(uid)

    async def stop(self, uid: str):
        if self.in_chat(uid):
            await self._end(uid, notify_self=True)
        elif await self.matcher.leave_queue(uid):
            await self.notify(uid, "search_stopped")
        else:
            await self.notify(uid, "not_in_chat")

    def _remember(self, dialog_id: int, a: str, b: str, buf: list):
        now = time.time()
        for k in [k for k, v in self.recent.items() if now - v["t"] > config.REPORT_WINDOW_SEC]:
            del self.recent[k]
        for me, other in ((a, b), (b, a)):
            self.recent[(dialog_id, me)] = {"other": other, "buf": buf, "t": now, "reported": False}
            self.last_dialog[me] = dialog_id

    async def _file_report(self, reporter: str, reported: str, buf: list):
        report_id = await self.db.add_report(reporter, reported, buf)
        if self.admin_notify:
            try:
                await self.admin_notify(report_id, reporter, reported, buf)
            except Exception:
                log.exception("admin_notify failed")

    async def report(self, uid: str, dialog_id: int | None = None):
        """Жалоба: в диалоге — на текущую собеседницу; после — на прошлую (или на диалог dialog_id)."""
        if dialog_id is None and self.in_chat(uid):
            other, buf = await self._end(uid, notify_self=False, ask_rating=False)
            if not other:
                return
            self.recent[(self.last_dialog[uid], uid)]["reported"] = True
            await self.notify(uid, "reported")
            await self._file_report(uid, other, buf)
            return
        if dialog_id is None:
            dialog_id = self.last_dialog.get(uid)
        item = self.recent.get((dialog_id, uid)) if dialog_id is not None else None
        if item is None or time.time() - item["t"] > config.REPORT_WINDOW_SEC:
            await self.notify(uid, "report_not_in_chat")
            return
        if item["reported"]:
            await self.notify(uid, "already_reported")
            return
        item["reported"] = True
        self.pending_ratings.pop((dialog_id, uid), None)     # после жалобы оценка уже не нужна
        await self.notify(uid, "reported_after")
        await self._file_report(uid, item["other"], item["buf"])

    async def relay(self, uid: str, msg: Msg) -> bool:
        other = self.matcher.partner.get(uid)
        if not other:
            await self.notify(uid, "not_in_chat")
            return False
        if msg.media and msg.media.kind in config.PHOTO_LOCKED_KINDS:
            left = config.PHOTO_DELAY_SEC - self.matcher.seconds_in_dialog(uid)
            if left > 0:
                await self.notify(uid, "photo_locked", SYSTEM["photo_locked"].format(sec=int(left) + 1))
                return False
        if msg.reply_to:
            # ответ: id сообщения у отправительницы → id того же сообщения у получательницы
            link = self.matcher.linked(uid, msg.reply_to)
            msg.reply_to = link[1] if link else None
        platform, ext = split_uid(other)
        t = self.transports.get(platform)
        try:
            result = await t.deliver(ext, msg) if t else False
        except Exception:
            log.exception("deliver failed")
            await self.notify(uid, "send_failed")
            return False
        ok = result is not False
        if ok and msg.ref and not isinstance(result, bool):
            self.matcher.link(uid, msg.ref, other, str(result), msg.kind)
        if ok:
            await self.db.incr(uid, "messages_count")
            await self.check_achievements(uid)
        if not ok:
            # собеседница недоступна — завершаем диалог
            await self.matcher.end(uid)
            await self.notify(uid, "partner_left")
            return False
        m = msg.media
        self.matcher.record(uid, other, {
            "from": uid, "kind": msg.kind, "text": msg.text, "ref": msg.ref,
            "tg_file_id": m.tg_file_id if m else None,
            "media_id": m.media_id if m else None,
        })
        return True

    async def edit_message(self, uid: str, ref: str, text: str | None) -> bool:
        """Отправительница отредактировала своё сообщение — меняем и у собеседницы."""
        other = self.matcher.partner.get(uid)
        link = self.matcher.linked(uid, ref) if other else None
        if not link or link[3] != uid or not text:     # править можно только своё
            return False
        platform, ext = split_uid(other)
        t = self.transports.get(platform)
        try:
            ok = bool(t) and await t.edit(ext, link[1], text, link[2])
        except Exception:
            log.exception("edit failed")
            return False
        if ok:
            # в истории для жалоб видно и исходный текст, и правку
            self.matcher.record(uid, other, {"from": uid, "kind": "edit", "text": f"✏️ {text}",
                                             "ref": ref, "tg_file_id": None, "media_id": None})
        return ok

    async def disconnect(self, uid: str):
        """Пользователь отключился (закрыл приложение) — тихо убираем его отовсюду."""
        await self._end(uid, notify_self=False)
        await self.matcher.leave_queue(uid)

    async def delete(self, uid: str):
        await self.disconnect(uid)
        self.matcher.last_partner.pop(uid, None)
        await self.db.delete_user(uid)
        await self.notify(uid, "deleted")

    async def ban(self, uid: str):
        await self.db.ban(uid)
        await self.disconnect(uid)
        await self.notify(uid, "banned")

    async def set_age(self, uid: str, age: int) -> str | None:
        """Возвращает текст ошибки или None, если всё ок."""
        if age < config.MIN_AGE:
            return f"Извини, сервис только для тех, кому {config.MIN_AGE} и больше."
        if age > config.MAX_AGE:
            return "Хм, проверь число 🙂"
        await self.db.ensure_user(uid)
        await self.db.set_age(uid, age)
        return None

    def stats(self) -> dict:
        by_platform: dict[str, int] = {}
        for uid in list(self.matcher.partner) + [s.uid for s in self.matcher.queue]:
            p = uid.split(":", 1)[0]
            by_platform[p] = by_platform.get(p, 0) + 1
        return {
            "in_chat": len(self.matcher.partner),
            "searching": len(self.matcher.queue),
            "online_by_platform": by_platform,
        }
