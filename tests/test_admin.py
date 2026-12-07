"""Веб-панель админа: python tests/test_admin.py ."""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else ".")
os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0", ADMIN_PANEL_PASSWORD="s3cret-pass")
from aiohttp import web, ClientSession, CookieJar
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg
from adapters.app_ws import AppTransport, build_app
from adapters.admin_web import register_admin
import core.config as cfg

class Fake:
    platform = "tg"
    async def deliver(s, ext, msg): return True
    async def system(s, ext, ev, text): return True
    async def ask_rating(s, *a): return True

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    app_t = AppTransport(svc.media); svc.register(app_t); svc.register(Fake())
    for u in ("tg:1", "tg:2"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    await svc.search("tg:1"); await svc.search("tg:2"); await svc.relay("tg:2", Msg("text", "гадость")); await svc.report("tg:1")
    app = build_app(svc, app_t, svc.media); register_admin(app, svc)
    runner = web.AppRunner(app); await runner.setup(); await web.TCPSite(runner, "127.0.0.1", 8767).start()
    B = "http://127.0.0.1:8767/admin/api/"
    H = {"X-Admin": "1"}
    async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s:
        assert (await s.get(B + "stats")).status == 401                                  # без входа
        assert (await s.post(B + "login", json={"password": "nope"})).status == 401
        r = await s.post(B + "login", json={"password": "s3cret-pass"}); assert r.status == 200
        st = await (await s.get(B + "stats")).json()
        assert st["users"] == 2 and st["reports_open"] == 1, st
        reps = await (await s.get(B + "reports")).json()
        assert reps[0]["reported"] == "tg:2" and reps[0]["messages"][0]["text"] == "гадость"
        assert (await s.post(B + f"reports/{reps[0]['id']}/ban")).status == 403             # без X-Admin (CSRF)
        assert (await s.post(B + f"reports/{reps[0]['id']}/ban", headers=H)).status == 200
        assert await db.is_banned("tg:2") and (await db.get_report(reps[0]["id"]))["status"] == "banned"
        assert await (await s.get(B + "reports")).json() == []
        u = await (await s.get(B + "user?uid=2")).json()
        assert u["uid"] == "tg:2" and u["banned"] and u["reports"] == 1
        assert (await s.post(B + "user/action", json={"uid": "tg:2", "action": "unban"}, headers=H)).status == 200
        assert not await db.is_banned("tg:2")
        await s.post(B + "user/action", json={"uid": "tg:1", "action": "premium", "days": 30}, headers=H)
        assert await svc.is_premium("tg:1")
        assert (await s.post(B + "user/action", json={"uid": "tg:1", "action": "premium", "days": -5}, headers=H)).status == 400
        await s.post(B + "user/action", json={"uid": "tg:2", "action": "wipe"}, headers=H)
        assert await db.get_user("tg:2") is None
        assert (await s.get(B + "payments")).status == 200
        await s.post(B + "logout"); assert (await s.get(B + "stats")).status == 401
    # перебор пароля: после 5 неудач — 429
    async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s:
        codes = [(await s.post(B + "login", json={"password": "x"})).status for _ in range(6)]
        assert codes[-1] == 429, codes
    # без пароля в .env панель выключена
    cfg.ADMIN_PANEL_PASSWORD = ""
    async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as s:
        assert (await s.post(B + "login", json={"password": "s3cret-pass"})).status == 403
        assert "выключена" in await (await s.get("http://127.0.0.1:8767/admin")).text()
    await runner.shutdown(); await runner.cleanup(); await db.conn.close()
    print("ADMIN OK")
asyncio.run(main())
