"""Веб-панель админа: /admin. Вход по паролю ADMIN_PANEL_PASSWORD (в .env).

На сервере открывай панель только через HTTPS — иначе пароль идёт открытым текстом.
"""

import hmac
import secrets
import time
from pathlib import Path

from aiohttp import web

from core import config
from core.service import ChatService

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
SESSION_TTL = 12 * 3600
COOKIE = "barachat_admin"


def register_admin(app: web.Application, service: ChatService):
    sessions: dict[str, float] = {}           # токен -> когда истекает
    fails: dict[str, list] = {}               # ip -> времена неудачных входов

    def authed(request: web.Request) -> bool:
        token = request.cookies.get(COOKIE)
        return bool(token) and sessions.get(token, 0) > time.time()

    def guard(handler):
        async def wrapped(request: web.Request):
            if not config.ADMIN_PANEL_PASSWORD:
                raise web.HTTPForbidden(text="panel disabled")
            if not authed(request):
                raise web.HTTPUnauthorized(text="login required")
            # защита от CSRF: изменяющие запросы — только из самой панели (кастомный заголовок)
            if request.method != "GET" and request.headers.get("X-Admin") != "1":
                raise web.HTTPForbidden(text="bad request origin")
            return await handler(request)
        return wrapped

    async def page(_):
        if not config.ADMIN_PANEL_PASSWORD:
            return web.Response(text="Панель выключена: задай ADMIN_PANEL_PASSWORD в .env и перезапусти бота.",
                                content_type="text/plain")
        return web.FileResponse(WEB_DIR / "admin.html")

    async def login(request: web.Request):
        if not config.ADMIN_PANEL_PASSWORD:
            raise web.HTTPForbidden(text="panel disabled")
        ip = request.remote or "?"
        now = time.time()
        recent = [t for t in fails.get(ip, []) if now - t < 600]
        if len(recent) >= 5:
            raise web.HTTPTooManyRequests(text="too many attempts, wait 10 minutes")
        data = await request.json()
        if not hmac.compare_digest(str(data.get("password", "")), config.ADMIN_PANEL_PASSWORD):
            fails[ip] = recent + [now]
            raise web.HTTPUnauthorized(text="wrong password")
        fails.pop(ip, None)
        token = secrets.token_urlsafe(32)
        sessions[token] = now + SESSION_TTL
        resp = web.json_response({"ok": True})
        resp.set_cookie(COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="Strict",
                        secure=request.secure)
        return resp

    async def logout(request: web.Request):
        sessions.pop(request.cookies.get(COOKIE, ""), None)
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE)
        return resp

    async def me(request: web.Request):
        return web.json_response({"authed": authed(request), "enabled": bool(config.ADMIN_PANEL_PASSWORD)})

    @guard
    async def stats(_):
        db = service.db
        s = service.stats()
        now = int(time.time())
        return web.json_response({
            "users": await db.count("users"),
            "verified": await db.scalar("SELECT COUNT(*) FROM users WHERE verified = 1"),
            "premium": await db.scalar("SELECT COUNT(*) FROM users WHERE premium_until > ?", (now,)),
            "active_today": await db.scalar("SELECT COUNT(*) FROM users WHERE last_active_day = ?",
                                            (time.strftime("%Y-%m-%d"),)),
            "in_chat": s["in_chat"], "searching": s["searching"], "online_by_platform": s["online_by_platform"],
            "reports_open": await db.scalar("SELECT COUNT(*) FROM reports WHERE status = 'open'"),
            "bans": await db.count("bans"),
            "ratings": await db.count("ratings"),
            "stars": await db.stars_total(),
            "verifications_pending": await db.pending_verifications(),
            "sources": [{"source": a, "total": b, "talked": c or 0, "returned": d or 0}
                        for a, b, c, d in await db.source_stats()],
        })

    @guard
    async def reports(request: web.Request):
        status = request.query.get("status", "open")
        return web.json_response(await service.db.list_reports(None if status == "all" else status))

    @guard
    async def report_action(request: web.Request):
        rid = int(request.match_info["id"])
        action = request.match_info["action"]
        rep = await service.db.get_report(rid)
        if rep is None:
            raise web.HTTPNotFound(text="no such report")
        if action == "ban":
            await service.ban(rep["reported"])
            await service.db.set_report_status(rid, "banned")
        elif action == "close":
            await service.db.set_report_status(rid, "closed")
        else:
            raise web.HTTPBadRequest(text="unknown action")
        return web.json_response({"ok": True})

    @guard
    async def user(request: web.Request):
        uid = request.query.get("uid", "").strip()
        if uid.isdigit():
            uid = f"tg:{uid}"
        info = await service.user_info(uid)
        if info is None:
            raise web.HTTPNotFound(text="user not found")
        u = await service.db.get_user(uid)
        info.update({"source": u["source"], "referred_by": u["referred_by"], "created_at": u["created_at"],
                     "messages": u["messages_count"], "active_days": u["active_days"]})
        info["payments"] = [p for p in await service.db.recent_payments(500)
                            if p["uid"] == uid or p.get("payer") == uid]
        info["reports_against"] = [r for r in await service.db.list_reports(None, 500) if r["reported"] == uid][:20]
        return web.json_response(info)

    @guard
    async def user_action(request: web.Request):
        data = await request.json()
        uid, action = str(data.get("uid", "")), data.get("action")
        if await service.db.get_user(uid) is None and action != "unban":
            raise web.HTTPNotFound(text="user not found")
        if action == "ban":
            await service.ban(uid)
        elif action == "unban":
            await service.db.unban(uid)
        elif action == "wipe":
            await service.delete(uid)
        elif action == "premium":
            days = int(data.get("days", 0))
            if not 0 < days <= 3650:
                raise web.HTTPBadRequest(text="bad days")
            await service.grant_premium(uid, days)
        else:
            raise web.HTTPBadRequest(text="unknown action")
        return web.json_response({"ok": True})

    @guard
    async def promos(_):
        return web.json_response({"promos": await service.db.list_promos(), "sale": await sale_info()})

    @guard
    async def promo_create(request: web.Request):
        data = await request.json()
        code = (str(data.get("code") or "").strip().upper() or secrets.token_hex(3).upper())
        days, uses, valid_days = int(data.get("days", 0)), int(data.get("max_uses", 0)), int(data.get("valid_days", 0))
        if not (code.replace("_", "").isalnum() and len(code) <= 32 and 0 < days <= 365 and 0 < uses <= 100000
                and 0 <= valid_days <= 3650):
            raise web.HTTPBadRequest(text="bad promo params")
        expires = int(time.time()) + valid_days * 86400 if valid_days else 0
        if not await service.db.create_promo(code, days, uses, expires):
            raise web.HTTPConflict(text="code exists")
        return web.json_response({"ok": True, "code": code})

    @guard
    async def promo_toggle(request: web.Request):
        data = await request.json()
        await service.db.set_promo_active(str(data.get("code", "")), bool(data.get("active")))
        return web.json_response({"ok": True})

    async def sale_info():
        pct, until = await service.sale()
        return {"percent": pct, "until": until,
                "premium": await service.prices(config.PREMIUM_PLANS), "gift": await service.prices(config.GIFT_PLANS)}

    @guard
    async def sale_set(request: web.Request):
        data = await request.json()
        pct, hours = int(data.get("percent", 0)), float(data.get("hours", 0))
        if pct == 0:
            await service.set_sale(0, 0)                         # остановить акцию
        elif not (5 <= pct <= 90 and 0 < hours <= 24 * 60):
            raise web.HTTPBadRequest(text="bad sale params")
        else:
            await service.set_sale(pct, int(time.time() + hours * 3600))
        return web.json_response({"ok": True, "sale": await sale_info()})

    @guard
    async def payments(_):
        return web.json_response(await service.db.recent_payments(100))

    app.router.add_get("/admin", page)
    app.router.add_get("/admin/api/me", me)
    app.router.add_post("/admin/api/login", login)
    app.router.add_post("/admin/api/logout", logout)
    app.router.add_get("/admin/api/stats", stats)
    app.router.add_get("/admin/api/reports", reports)
    app.router.add_post("/admin/api/reports/{id}/{action}", report_action)
    app.router.add_get("/admin/api/user", user)
    app.router.add_post("/admin/api/user/action", user_action)
    app.router.add_get("/admin/api/payments", payments)
    app.router.add_get("/admin/api/promos", promos)
    app.router.add_post("/admin/api/promos", promo_create)
    app.router.add_post("/admin/api/promos/toggle", promo_toggle)
    app.router.add_post("/admin/api/sale", sale_set)
