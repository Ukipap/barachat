import asyncio, sys, os
sys.path.insert(0, sys.argv[1]); os.chdir(sys.argv[1])
os.environ["BOT_TOKEN"] = ""
os.environ["REQUIRE_VERIFICATION"] = "0"   # этот тест — про чат; проверка — в test_verify.py
from aiohttp import web, ClientSession
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg, Media
from adapters.app_ws import AppTransport, build_app
import core.config as cfg
cfg.PHOTO_DELAY_SEC = 0          # в этом тесте фото шлём сразу (задержка проверяется в test_replies.py)

class FakeTG:
    platform = "tg"
    def __init__(s): s.got = []
    async def deliver(s, ext, msg): s.got.append(("msg", ext, msg.kind, msg.text, msg.media and msg.media.media_id)); return True
    async def system(s, ext, ev, text): s.got.append(("sys", ext, ev)); return True

async def recv_until(ws, pred, n=20):
    for _ in range(n):
        d = await asyncio.wait_for(ws.receive_json(), 3)
        if pred(d): return d
    raise AssertionError("not received")

async def main():
    db = DB(":memory:"); await db.connect(); media = MediaStore(); svc = ChatService(db, media)
    app_t = AppTransport(media); svc.register(app_t); tg = FakeTG(); svc.register(tg)
    async def fetch(fid): return b"JPEGDATA", "image/jpeg"
    media.tg_fetcher = fetch
    reports = []
    async def an(*a): reports.append(a)
    svc.admin_notify = an
    runner = web.AppRunner(build_app(svc, app_t, media)); await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8765).start()
    base = "http://127.0.0.1:8765"
    async with ClientSession() as s:
        assert (await (await s.get(base + "/")).text()).startswith("<!doctype html>")
        a = await s.ws_connect(base + "/ws"); b = await s.ws_connect(base + "/ws")
        await a.send_json({"type":"hello","device_id":"deviceAAAA1","privacy_accepted":True,"age":20})
        assert (await a.receive_json())["status"] == "ok"
        await b.send_json({"type":"hello","device_id":"deviceBBBB1"})
        assert (await b.receive_json())["status"] == "need_privacy"
        await b.close()
        b = await s.ws_connect(base + "/ws")
        await b.send_json({"type":"hello","device_id":"deviceBBBB1","privacy_accepted":True,"age":14})
        assert (await b.receive_json())["status"] == "ok"
        # возраст 20 и 14 не соединяются
        await a.send_json({"type":"search"}); await recv_until(a, lambda d: d.get("event")=="searching")
        await b.send_json({"type":"search"}); await recv_until(b, lambda d: d.get("event")=="searching")
        assert not svc.in_chat("app:deviceAAAA1")
        # TG-пользователь 21 год → соединяется с app A (кто дольше ждёт)
        await db.accept_privacy("tg:111"); await db.set_age("tg:111", 21)
        assert await svc.search("tg:111") == "matched"
        assert svc.matcher.partner["tg:111"] == "app:deviceAAAA1"
        await recv_until(a, lambda d: d.get("event")=="matched")
        # TG → app: текст и фото (скачивается и отдаётся ссылкой)
        await svc.relay("tg:111", Msg("text","привет из тг"))
        d = await recv_until(a, lambda d: d["type"]=="message"); assert d["text"]=="привет из тг"
        await svc.relay("tg:111", Msg("photo", "фотка", Media("photo", tg_file_id="FILE1", mime="image/jpeg")))
        d = await recv_until(a, lambda d: d["type"]=="message")
        assert d["kind"]=="photo" and d["media_url"].startswith("/media/")
        assert await (await s.get(base + d["media_url"])).read() == b"JPEGDATA"
        # app → TG: текст и загруженное фото
        await a.send_json({"type":"message","text":"привет из приложения"})
        r = await s.post(base + "/upload?device_id=deviceAAAA1", data=b"PNGDATA", headers={"Content-Type":"image/png"})
        mid = (await r.json())["media_id"]
        await a.send_json({"type":"message","media_id":mid})
        await asyncio.sleep(0.2)
        msgs = [g for g in tg.got if g[0]=="msg"]
        assert msgs[0][3]=="привет из приложения" and msgs[1][2]=="photo" and msgs[1][4]==mid, msgs
        # загрузка чужим устройством запрещена
        assert (await s.post(base + "/upload?device_id=nobody123", data=b"x", headers={"Content-Type":"image/png"})).status == 403
        # жалоба из приложения
        await a.send_json({"type":"report"}); await recv_until(a, lambda d: d.get("event")=="reported")
        await asyncio.sleep(0.1)
        assert reports and reports[0][2]=="tg:111" and len(reports[0][3])==4
        assert ("sys","111","partner_left") in tg.got
        # app ↔ app: B(14) ищет, новый C(15) → соединяются
        c = await s.ws_connect(base + "/ws")
        await c.send_json({"type":"hello","device_id":"deviceCCCC1","privacy_accepted":True,"age":15}); await c.receive_json()
        await c.send_json({"type":"search"})
        await recv_until(c, lambda d: d.get("event")=="matched"); await recv_until(b, lambda d: d.get("event")=="matched")
        await c.send_json({"type":"message","text":"хай"})
        assert (await recv_until(b, lambda d: d["type"]=="message"))["text"]=="хай"
        # закрытие приложения → собеседница получает partner_left
        await c.close()
        await recv_until(b, lambda d: d.get("event")=="partner_left")
        # бан
        await svc.ban("app:deviceBBBB1"); await recv_until(b, lambda d: d.get("event")=="banned")
        assert await svc.search("app:deviceBBBB1") == "banned"
        print("ALL OK", svc.stats(), flush=True)
    await runner.shutdown(); await runner.cleanup(); await db.conn.close()
asyncio.run(main())
