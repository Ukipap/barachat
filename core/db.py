import json
import time

import aiosqlite

from . import config


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self):
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                uid              TEXT PRIMARY KEY,   -- "tg:123" / "app:abc"
                age              INTEGER,
                privacy_accepted INTEGER NOT NULL DEFAULT 0,
                created_at       INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS verifications (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                uid         TEXT NOT NULL,
                challenge   TEXT NOT NULL,
                status      TEXT NOT NULL,          -- challenge / pending / approved / rejected
                user_ref    TEXT,                   -- где лежит кружок у пользователя (чтобы удалить)
                mod_msgs    TEXT,                   -- сообщения у модераторов (чтобы удалить)
                reason      TEXT,
                decided_by  TEXT,
                created_at  INTEGER NOT NULL,
                decided_at  INTEGER
            );
            CREATE TABLE IF NOT EXISTS ratings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                rater       TEXT NOT NULL,
                rated       TEXT NOT NULL,
                value       INTEGER NOT NULL,       -- +1 / -1
                created_at  INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ratings_rated ON ratings (rated);
            CREATE TABLE IF NOT EXISTS achievements (
                uid        TEXT NOT NULL,
                code       TEXT NOT NULL,
                earned_at  INTEGER NOT NULL,
                PRIMARY KEY (uid, code)
            );
            CREATE TABLE IF NOT EXISTS payments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                uid         TEXT NOT NULL,
                charge_id   TEXT NOT NULL UNIQUE,   -- telegram_payment_charge_id (нужен для возврата)
                stars       INTEGER NOT NULL,
                days        INTEGER NOT NULL,
                refunded    INTEGER NOT NULL DEFAULT 0,
                created_at  INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gifts (
                token       TEXT PRIMARY KEY,       -- в payload счёта; по нему находим получательницу
                giver       TEXT NOT NULL,
                recipient   TEXT NOT NULL,
                days        INTEGER NOT NULL,
                status      TEXT NOT NULL,          -- pending / paid
                created_at  INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocks (
                blocker     TEXT NOT NULL,
                blocked     TEXT NOT NULL,
                created_at  INTEGER NOT NULL,
                PRIMARY KEY (blocker, blocked)
            );
            CREATE TABLE IF NOT EXISTS promos (
                code        TEXT PRIMARY KEY,
                days        INTEGER NOT NULL,
                max_uses    INTEGER NOT NULL,
                used        INTEGER NOT NULL DEFAULT 0,
                expires_at  INTEGER NOT NULL DEFAULT 0,     -- 0 = бессрочно
                active      INTEGER NOT NULL DEFAULT 1,
                created_at  INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS promo_uses (
                code        TEXT NOT NULL,
                uid         TEXT NOT NULL,
                used_at     INTEGER NOT NULL,
                PRIMARY KEY (code, uid)
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bans (
                uid        TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reports (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                reporter    TEXT NOT NULL,
                reported    TEXT NOT NULL,
                messages    TEXT NOT NULL,
                created_at  INTEGER NOT NULL
            );
            """
        )
        # миграция старой базы: колонка verified
        async with self.conn.execute("PRAGMA table_info(users)") as cur:
            cols = [r[1] for r in await cur.fetchall()]
        for col in ("verified", "verify_skipped", "only_verified", "dialogs_count", "messages_count", "active_days"):
            if col not in cols:
                await self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        for col in ("min_rating", "premium_until", "low_rating_warned", "low_rating_flagged", "premium_badge"):
            if col not in cols:
                await self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        for col in ("source", "referred_by"):
            if col not in cols:
                await self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
        if "referral_rewarded" not in cols:
            await self.conn.execute("ALTER TABLE users ADD COLUMN referral_rewarded INTEGER NOT NULL DEFAULT 0")
        async with self.conn.execute("PRAGMA table_info(reports)") as cur:
            if "status" not in [r[1] for r in await cur.fetchall()]:   # open / banned / closed
                await self.conn.execute("ALTER TABLE reports ADD COLUMN status TEXT NOT NULL DEFAULT 'open'")
        async with self.conn.execute("PRAGMA table_info(payments)") as cur:
            pcols = [r[1] for r in await cur.fetchall()]
        if "payer" not in pcols:          # кто платил (для подарков отличается от получательницы)
            await self.conn.execute("ALTER TABLE payments ADD COLUMN payer TEXT")
        if "last_active_day" not in cols:
            await self.conn.execute("ALTER TABLE users ADD COLUMN last_active_day TEXT")
        await self.conn.commit()

    async def get_user(self, uid: str):
        async with self.conn.execute("SELECT * FROM users WHERE uid = ?", (uid,)) as cur:
            return await cur.fetchone()

    async def ensure_user(self, uid: str):
        await self.conn.execute(
            "INSERT OR IGNORE INTO users (uid, created_at) VALUES (?, ?)", (uid, int(time.time()))
        )
        await self.conn.commit()
        return await self.get_user(uid)

    async def accept_privacy(self, uid: str):
        await self.ensure_user(uid)
        await self.conn.execute("UPDATE users SET privacy_accepted = 1 WHERE uid = ?", (uid,))
        await self.conn.commit()

    async def set_age(self, uid: str, age: int):
        await self.conn.execute("UPDATE users SET age = ? WHERE uid = ?", (age, uid))
        await self.conn.commit()

    async def delete_user(self, uid: str):
        await self.conn.execute("DELETE FROM users WHERE uid = ?", (uid,))
        await self.conn.execute("DELETE FROM verifications WHERE uid = ?", (uid,))
        await self.conn.execute("DELETE FROM ratings WHERE rater = ? OR rated = ?", (uid, uid))
        await self.conn.execute("DELETE FROM achievements WHERE uid = ?", (uid,))
        await self.conn.execute("DELETE FROM blocks WHERE blocker = ? OR blocked = ?", (uid, uid))
        await self.conn.commit()

    async def set_verified(self, uid: str, value: bool = True):
        await self.conn.execute("UPDATE users SET verified = ? WHERE uid = ?", (int(value), uid))
        await self.conn.commit()

    async def set_int(self, uid: str, col: str, value: int):
        assert col in ("min_rating", "premium_until", "low_rating_warned", "low_rating_flagged", "premium_badge")
        await self.conn.execute(f"UPDATE users SET {col} = ? WHERE uid = ?", (int(value), uid))
        await self.conn.commit()

    async def set_flag(self, uid: str, flag: str, value: bool):
        assert flag in ("verify_skipped", "only_verified")
        await self.conn.execute(f"UPDATE users SET {flag} = ? WHERE uid = ?", (int(value), uid))
        await self.conn.commit()

    # --- проверки

    async def open_verification(self, uid: str):
        """Текущая незавершённая проверка (challenge или pending)."""
        async with self.conn.execute(
            "SELECT * FROM verifications WHERE uid = ? AND status IN ('challenge', 'pending') "
            "ORDER BY id DESC LIMIT 1", (uid,)
        ) as cur:
            return await cur.fetchone()

    async def create_challenge(self, uid: str, challenge: str) -> int:
        cur = await self.conn.execute(
            "INSERT INTO verifications (uid, challenge, status, created_at) VALUES (?, ?, 'challenge', ?)",
            (uid, challenge, int(time.time())),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_verification(self, ver_id: int):
        async with self.conn.execute("SELECT * FROM verifications WHERE id = ?", (ver_id,)) as cur:
            return await cur.fetchone()

    async def mark_pending(self, ver_id: int, user_ref: dict | None):
        await self.conn.execute(
            "UPDATE verifications SET status = 'pending', user_ref = ? WHERE id = ?",
            (json.dumps(user_ref) if user_ref else None, ver_id),
        )
        await self.conn.commit()

    async def set_mod_msgs(self, ver_id: int, mod_msgs: list):
        await self.conn.execute("UPDATE verifications SET mod_msgs = ? WHERE id = ?", (json.dumps(mod_msgs), ver_id))
        await self.conn.commit()

    async def decide_verification(self, ver_id: int, status: str, reason: str | None, moderator: str) -> bool:
        """Атомарно: решение принимается, только если проверка ещё ждёт (защита от двух модераторов сразу)."""
        cur = await self.conn.execute(
            "UPDATE verifications SET status = ?, reason = ?, decided_by = ?, decided_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, reason, moderator, int(time.time()), ver_id),
        )
        await self.conn.commit()
        return cur.rowcount == 1

    async def count_rejected(self, uid: str) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) FROM verifications WHERE uid = ? AND status = 'rejected'", (uid,)
        ) as cur:
            return (await cur.fetchone())[0]

    async def pending_verifications(self) -> int:
        async with self.conn.execute("SELECT COUNT(*) FROM verifications WHERE status = 'pending'") as cur:
            return (await cur.fetchone())[0]

    async def is_banned(self, uid: str) -> bool:
        async with self.conn.execute("SELECT 1 FROM bans WHERE uid = ?", (uid,)) as cur:
            return await cur.fetchone() is not None

    async def ban(self, uid: str):
        await self.conn.execute(
            "INSERT OR IGNORE INTO bans (uid, created_at) VALUES (?, ?)", (uid, int(time.time()))
        )
        await self.conn.commit()

    async def unban(self, uid: str):
        await self.conn.execute("DELETE FROM bans WHERE uid = ?", (uid,))
        await self.conn.commit()

    async def add_report(self, reporter: str, reported: str, messages: list) -> int:
        cur = await self.conn.execute(
            "INSERT INTO reports (reporter, reported, messages, created_at) VALUES (?, ?, ?, ?)",
            (reporter, reported, json.dumps(messages, ensure_ascii=False), int(time.time())),
        )
        await self.conn.commit()
        return cur.lastrowid

    # --- достижения и счётчики

    async def incr(self, uid: str, col: str):
        assert col in ("dialogs_count", "messages_count")
        await self.conn.execute(f"UPDATE users SET {col} = {col} + 1 WHERE uid = ?", (uid,))
        await self.conn.commit()

    async def touch_day(self, uid: str) -> bool:
        """Отметить активность сегодня. True — если это новый день."""
        today = time.strftime("%Y-%m-%d")
        cur = await self.conn.execute(
            "UPDATE users SET active_days = active_days + 1, last_active_day = ? "
            "WHERE uid = ? AND (last_active_day IS NULL OR last_active_day != ?)", (today, uid, today))
        await self.conn.commit()
        return cur.rowcount == 1

    async def metrics(self, uid: str) -> dict:
        user = await self.get_user(uid)
        if user is None:
            return {}
        likes, _ = await self.rating_of(uid)
        return {"dialogs": user["dialogs_count"], "messages": user["messages_count"], "days": user["active_days"],
                "likes": likes, "verified": int(bool(user["verified"]))}

    async def achievements_of(self, uid: str) -> set:
        async with self.conn.execute("SELECT code FROM achievements WHERE uid = ?", (uid,)) as cur:
            return {r[0] for r in await cur.fetchall()}

    async def grant(self, uid: str, code: str) -> bool:
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO achievements (uid, code, earned_at) VALUES (?, ?, ?)", (uid, code, int(time.time())))
        await self.conn.commit()
        return cur.rowcount == 1

    # --- оплаты

    async def add_payment(self, uid: str, charge_id: str, stars: int, days: int, payer: str | None = None) -> bool:
        """uid — кому премиум, payer — кто платил. False — этот платёж уже учтён (Telegram может прислать повторно)."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO payments (uid, charge_id, stars, days, created_at, payer) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, charge_id, stars, days, int(time.time()), payer or uid))
        await self.conn.commit()
        return cur.rowcount == 1

    async def create_gift(self, token: str, giver: str, recipient: str, days: int):
        await self.conn.execute(
            "INSERT INTO gifts (token, giver, recipient, days, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (token, giver, recipient, days, int(time.time())))
        await self.conn.commit()

    async def get_gift(self, token: str):
        async with self.conn.execute("SELECT * FROM gifts WHERE token = ?", (token,)) as cur:
            return await cur.fetchone()

    async def mark_gift_paid(self, token: str):
        await self.conn.execute("UPDATE gifts SET status = 'paid' WHERE token = ?", (token,))
        await self.conn.commit()

    async def recent_payments(self, limit: int = 50) -> list:
        async with self.conn.execute("SELECT * FROM payments ORDER BY id DESC LIMIT ?", (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_payment(self, charge_id: str):
        async with self.conn.execute("SELECT * FROM payments WHERE charge_id = ?", (charge_id,)) as cur:
            return await cur.fetchone()

    async def mark_refunded(self, charge_id: str):
        await self.conn.execute("UPDATE payments SET refunded = 1 WHERE charge_id = ?", (charge_id,))
        await self.conn.commit()

    async def stars_total(self) -> int:
        async with self.conn.execute("SELECT COALESCE(SUM(stars), 0) FROM payments WHERE refunded = 0") as cur:
            return (await cur.fetchone())[0]

    # --- источники и приглашения

    async def set_origin(self, uid: str, source: str | None, referred_by: str | None):
        await self.conn.execute("UPDATE users SET source = ?, referred_by = ? WHERE uid = ?", (source, referred_by, uid))
        await self.conn.commit()

    async def mark_referral_rewarded(self, uid: str):
        await self.conn.execute("UPDATE users SET referral_rewarded = 1 WHERE uid = ?", (uid,))
        await self.conn.commit()

    async def referral_stats(self, uid: str) -> dict:
        async with self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(referral_rewarded), 0) FROM users WHERE referred_by = ?", (uid,)
        ) as cur:
            invited, active = await cur.fetchone()
        month_ago = int(time.time()) - 30 * 86400
        async with self.conn.execute(
            "SELECT COUNT(*) FROM users WHERE referred_by = ? AND referral_rewarded = 1 AND created_at > ?",
            (uid, month_ago)
        ) as cur:
            month = (await cur.fetchone())[0]
        return {"invited": invited, "active": int(active), "month": month}

    async def source_stats(self) -> list:
        """По источникам: всего пришло / пообщались хотя бы раз / заходили 2+ дня."""
        async with self.conn.execute(
            "SELECT CASE WHEN referred_by IS NOT NULL THEN 'приглашения' ELSE COALESCE(source, 'без метки') END AS src, "
            "COUNT(*), SUM(dialogs_count > 0), SUM(active_days >= 2) FROM users GROUP BY src ORDER BY COUNT(*) DESC"
        ) as cur:
            return [tuple(r) for r in await cur.fetchall()]

    async def telegram_uids(self) -> list[str]:
        async with self.conn.execute("SELECT uid FROM users WHERE uid LIKE 'tg:%'") as cur:
            return [r[0] for r in await cur.fetchall()]

    # --- «больше не соединять»

    async def add_block(self, blocker: str, blocked: str):
        await self.conn.execute("INSERT OR IGNORE INTO blocks (blocker, blocked, created_at) VALUES (?, ?, ?)",
                                (blocker, blocked, int(time.time())))
        await self.conn.commit()

    async def blocks_involving(self, uid: str) -> set:
        """Все, с кем uid нельзя соединять: кого она заблокировала и кто заблокировал её."""
        async with self.conn.execute(
            "SELECT blocked FROM blocks WHERE blocker = ? UNION SELECT blocker FROM blocks WHERE blocked = ?", (uid, uid)
        ) as cur:
            return {r[0] for r in await cur.fetchall()}

    # --- промокоды

    async def create_promo(self, code: str, days: int, max_uses: int, expires_at: int) -> bool:
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO promos (code, days, max_uses, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (code, days, max_uses, expires_at, int(time.time())))
        await self.conn.commit()
        return cur.rowcount == 1

    async def get_promo(self, code: str):
        async with self.conn.execute("SELECT * FROM promos WHERE code = ?", (code,)) as cur:
            return await cur.fetchone()

    async def list_promos(self) -> list:
        async with self.conn.execute("SELECT * FROM promos ORDER BY created_at DESC") as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_promo_active(self, code: str, active: bool):
        await self.conn.execute("UPDATE promos SET active = ? WHERE code = ?", (int(active), code))
        await self.conn.commit()

    async def use_promo(self, code: str, uid: str) -> bool:
        """Атомарно: одна активация на человека и не больше max_uses всего."""
        cur = await self.conn.execute("INSERT OR IGNORE INTO promo_uses (code, uid, used_at) VALUES (?, ?, ?)",
                                      (code, uid, int(time.time())))
        if cur.rowcount != 1:
            await self.conn.commit()
            return False
        cur = await self.conn.execute(
            "UPDATE promos SET used = used + 1 WHERE code = ? AND used < max_uses AND active = 1", (code,))
        if cur.rowcount != 1:
            await self.conn.execute("DELETE FROM promo_uses WHERE code = ? AND uid = ?", (code, uid))
            await self.conn.commit()
            return False
        await self.conn.commit()
        return True

    async def get_setting(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    async def set_setting(self, key: str, value: str):
        await self.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        await self.conn.commit()

    async def get_report(self, report_id: int):
        async with self.conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)) as cur:
            return await cur.fetchone()

    async def set_report_status(self, report_id: int, status: str):
        await self.conn.execute("UPDATE reports SET status = ? WHERE id = ?", (status, report_id))
        await self.conn.commit()

    async def list_reports(self, status: str | None = "open", limit: int = 100) -> list:
        sql, args = "SELECT * FROM reports", ()
        if status:
            sql, args = sql + " WHERE status = ?", (status,)
        async with self.conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + (limit,)) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            r["messages"] = json.loads(r["messages"])
        return rows

    async def scalar(self, sql: str, args: tuple = ()) -> int:
        async with self.conn.execute(sql, args) as cur:
            return (await cur.fetchone())[0] or 0

    async def cleanup_reports(self) -> int:
        border = int(time.time()) - config.REPORT_TTL_DAYS * 86400
        cur = await self.conn.execute("DELETE FROM reports WHERE created_at < ?", (border,))
        await self.conn.commit()
        return cur.rowcount

    async def add_rating(self, rater: str, rated: str, value: int):
        await self.conn.execute(
            "INSERT INTO ratings (rater, rated, value, created_at) VALUES (?, ?, ?, ?)",
            (rater, rated, 1 if value > 0 else -1, int(time.time())),
        )
        await self.conn.commit()

    async def rating_of(self, uid: str, last: int | None = None) -> tuple[int, int]:
        """(лайки, дизлайки) — за всё время или по последним `last` оценкам."""
        sql = "SELECT value FROM ratings WHERE rated = ? ORDER BY id DESC"
        args: tuple = (uid,)
        if last:
            sql += " LIMIT ?"
            args = (uid, last)
        async with self.conn.execute(
            f"SELECT COALESCE(SUM(value > 0), 0), COALESCE(SUM(value < 0), 0) FROM ({sql})", args
        ) as cur:
            up, down = await cur.fetchone()
            return int(up), int(down)

    async def reports_against(self, uid: str) -> int:
        async with self.conn.execute("SELECT COUNT(*) FROM reports WHERE reported = ?", (uid,)) as cur:
            return (await cur.fetchone())[0]

    async def count(self, table: str) -> int:
        assert table in ("users", "bans", "reports", "ratings")
        async with self.conn.execute(f"SELECT COUNT(*) FROM {table}") as cur:
            return (await cur.fetchone())[0]
