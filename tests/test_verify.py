"""Тест проверки видеокружком: python tests/test_verify.py ."""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1]); os.chdir(sys.argv[1])
os.environ["BOT_TOKEN"] = ""; os.environ["REQUIRE_VERIFICATION"] = "1"
from aiohttp import web, ClientSession
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Media
from adapters.app_ws import AppTransport, build_app

class FakeTG:
    platform = "tg"
    def __init__(s): s.got = []
    async def deliver(s, ext, msg): return True
    async def system(s, ext, ev, text): s.got.append((ext, ev, text)); return True

async def recv_until(ws, pred, n=20):
    for _ in range(n):
        d = await asyncio.wait_for(ws.receive_json(), 3)
        if pred(d): return d
    raise AssertionError("not received")

async def main():
    db = DB(":memory:"); await db.connect(); media = MediaStore(); svc = ChatService(db, media)
    app_t = AppTransport(media); svc.register(app_t); tg = FakeTG(); svc.register(tg)
    mod_calls = []
    async def mod_notify(ver_id, uid, challenge, m):
        mod_calls.append((ver_id, uid, challenge, m.kind)); return [[1, 100 + ver_id]]
    svc.moderator_notify = mod_notify
    runner = web.AppRunner(build_app(svc, app_t, media)); await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8766).start()
    base = "http://127.0.0.1:8766"
    async with ClientSession() as s:
        # --- приложение: после регистрации — need_verify и задание
        a = await s.ws_connect(base + "/ws")
        await a.send_json({"type": "hello", "device_id": "verifyAAAA1", "privacy_accepted": True, "age": 20})
        assert (await a.receive_json())["status"] == "need_verify"
        assert (await a.receive_json())["type"] == "profile"
        d = await recv_until(a, lambda d: d.get("event") == "need_verify")
        assert "скажи слово" in d["text"]
        # поиск до проверки запрещён
        await a.send_json({"type": "search"}); await recv_until(a, lambda d: d.get("event") == "need_verify")
        assert not svc.matcher.in_queue("app:verifyAAAA1")
        # загрузка не-видео запрещена, видео — ок
        r = await s.post(base + "/upload?device_id=verifyAAAA1&purpose=verify", data=b"x", headers={"Content-Type": "image/png"})
        assert r.status == 415
        r = await s.post(base + "/upload?device_id=verifyAAAA1&purpose=verify", data=b"VIDEO", headers={"Content-Type": "video/mp4"})
        mid = (await r.json())["media_id"]
        await a.send_json({"type": "verify", "media_id": mid})
        await recv_until(a, lambda d: d.get("event") == "verify_sent")
        assert mod_calls[-1][1] == "app:verifyAAAA1" and mod_calls[-1][3] == "video"
        assert await svc.status("app:verifyAAAA1") == "ok"        # пока ждёт — может общаться
        assert (await svc.profile("app:verifyAAAA1"))["pending"]
        ver_id = mod_calls[-1][0]
        # отказ → новое задание
        assert await svc.decide_verification(ver_id, "bad_task", "tg:1") is not None
        d = await recv_until(a, lambda d: d.get("event") == "verify_rejected")
        assert "не видно задания" in d["text"] and "/verify" in d["text"]
        assert await svc.status("app:verifyAAAA1") == "ok"
        # повторное решение той же проверки — игнор
        assert await svc.decide_verification(ver_id, "ok", "tg:2") is None
        # вторая попытка → принять
        r = await s.post(base + "/upload?device_id=verifyAAAA1&purpose=verify", data=b"VIDEO2", headers={"Content-Type": "video/mp4"})
        await a.send_json({"type": "verify", "media_id": (await r.json())["media_id"]})
        await recv_until(a, lambda d: d.get("event") == "verify_sent")
        ver2 = mod_calls[-1][0]; assert ver2 != ver_id
        ver = await svc.decide_verification(ver2, "ok", "tg:1")
        assert ver["mod_msgs"] == "[[1, %d]]" % (100 + ver2)
        await recv_until(a, lambda d: d.get("event") == "verify_ok")
        assert await svc.status("app:verifyAAAA1") == "ok"
        await a.send_json({"type": "search"}); await recv_until(a, lambda d: d.get("event") == "searching")
        await a.close()

        # --- пропуск проверки, значки и фильтр «только с проверенными»
        for u, age in (("tg:10", 20), ("tg:11", 21), ("tg:12", 22)):
            await db.accept_privacy(u); await db.set_age(u, age)
        assert await svc.status("tg:10") == "need_verify"
        await svc.skip_verification("tg:10"); assert await svc.status("tg:10") == "ok"
        await svc.skip_verification("tg:11")
        assert not await svc.set_only_verified("tg:10", True)              # непроверенной нельзя
        await db.set_verified("tg:12", True); await db.set_flag("tg:12", "verify_skipped", True)
        assert await svc.set_only_verified("tg:12", True)
        await svc.search("tg:12"); assert await svc.search("tg:10") == "searching"   # фильтр не пустил
        await svc.stop("tg:10"); await svc.stop("tg:12")
        await svc.set_only_verified("tg:12", False)
        await svc.search("tg:12"); assert await svc.search("tg:11") == "matched"
        badges = [t for (ext, ev, t) in tg.got if ev == "matched" and ext in ("11", "12")]
        assert any("✅ Собеседница проверена" in t for t in badges) and any("не проверена" in t for t in badges), badges
        await svc.stop("tg:11")
        # /verify в диалоге — просим сначала выйти
        await svc.search("tg:12"); await svc.search("tg:11")
        await svc.start_verification("tg:11"); assert tg.got[-1][1] == "verify_in_chat"
        await svc.stop("tg:11")

        # --- Telegram: лимит попыток и бан
        u = "tg:555"; await db.accept_privacy(u); await db.set_age(u, 18)
        assert await svc.status(u) == "need_verify"
        for i in range(3):
            assert await svc.submit_verification(u, Media("video_note", tg_file_id=f"F{i}"), {"chat": 555, "msg": i})
            await svc.decide_verification(mod_calls[-1][0], "not_girl", "tg:1")
        assert "несколько раз" in tg.got[-1][2]
        assert not await svc.submit_verification(u, Media("video_note", tg_file_id="F9"))
        u2 = "tg:777"; await db.accept_privacy(u2); await db.set_age(u2, 25)
        await svc.submit_verification(u2, Media("video_note", tg_file_id="X"))
        await svc.decide_verification(mod_calls[-1][0], "ban", "tg:1")
        assert await svc.status(u2) == "banned"
        # миграция: старая база без колонки verified
        import aiosqlite
        old = await aiosqlite.connect("/tmp/old_test.db"); await old.execute("DROP TABLE IF EXISTS users")
        await old.execute("CREATE TABLE users (uid TEXT PRIMARY KEY, age INTEGER, privacy_accepted INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)")
        await old.execute("INSERT INTO users VALUES ('tg:1', 20, 1, 0)"); await old.commit(); await old.close()
        db2 = DB("/tmp/old_test.db"); await db2.connect()
        assert (await db2.get_user("tg:1"))["verified"] == 0; await db2.conn.close()
        print("VERIFY OK", flush=True)
    await runner.shutdown(); await runner.cleanup(); await db.conn.close()
asyncio.run(main())
