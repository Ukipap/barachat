"""Адаптер приложения: WebSocket + загрузка/раздача медиа.

Протокол (JSON по WebSocket /ws):

  клиент → сервер
    {"type":"hello", "device_id":"...", "privacy_accepted":true, "age":18}   — первым сообщением
    {"type":"search"} | {"type":"next"} | {"type":"stop"} | {"type":"report"}
    {"type":"message", "text":"привет", "id":"c1", "reply_to":"s5"}   — id свой (для правок), reply_to — ответ
    {"type":"edit", "id":"c1", "text":"привет!"}             — правка своего сообщения
    {"type":"message", "media_id":"...", "text":"подпись"}   — media_id из POST /upload
    {"type":"verify", "media_id":"..."}                      — видео для проверки (POST /upload?purpose=verify)
    {"type":"rate", "dialog_id":12, "value":1}               — оценка 👍 (1) / 👎 (-1) после диалога
    {"type":"report", "dialog_id":12}                        — жалоба на прошлую собеседницу (до 30 мин)
    {"type":"block", "dialog_id":12}                         — больше не соединять (без dialog_id — текущую)
    {"type":"promo", "code":"BARA2026"}                      — активировать промокод
    {"type":"skip_verify"} | {"type":"start_verify"} | {"type":"get_profile"} | {"type":"get_achievements"} | {"type":"get_rating"}
    {"type":"set_only_verified", "value":true}               — «только с проверенными» (нужна проверка)
    {"type":"set_min_rating", "value":50}                     — фильтр по рейтингу: 0 / 50 / 80 (80 — премиум)
    {"type":"set_badge", "value":true}                        — значок 💎 у собеседниц (только с премиумом)

  сервер → клиент
    {"type":"status", "status":"ok|need_privacy|need_age|need_verify|banned", "uid":"app:..."}
    {"type":"system", "event":"matched|partner_left|...", "text":"..."}
    {"type":"message", "id":"s5", "kind":"text|photo|...", "text":"...", "media_url":"/media/...", "reply_to":"c1"}
    {"type":"edit", "id":"s5", "text":"..."}                   — собеседница отредактировала сообщение
    {"type":"rate", "dialog_id":12, "text":"..."}             — предложение оценить собеседницу
    {"type":"rated", "dialog_id":12, "ok":true}
    {"type":"profile", "verified":false, "pending":false, "only_verified":false,
     "min_rating":0, "premium":false, "rating":null}
    {"type":"error", "text":"..."}

TODO (позже): нормальная авторизация вместо device_id (SMS или вход через Telegram).
"""

import itertools
import json
import logging
import re
from pathlib import Path

from aiohttp import WSMsgType, web

from core import config
from core.media import MediaStore
from core.models import Media, Msg, make_uid
from core.service import ChatService
from core.texts import PRIVACY_TEXT

log = logging.getLogger("app")

PLATFORM = "app"
DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
ALLOWED_UPLOAD = ("image/", "video/", "audio/")


def kind_from_mime(mime: str) -> str:
    if mime.startswith("image/gif"):
        return "animation"
    if mime.startswith("image/"):
        return "photo"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "voice" if mime.startswith("audio/ogg") else "audio"
    return "document"


class AppTransport:
    platform = PLATFORM

    def __init__(self, media: MediaStore):
        self.media = media
        self.conns: dict[str, web.WebSocketResponse] = {}
        self._ids = itertools.count(1)      # id доставленных сообщений (s1, s2, ...)

    async def _send(self, ext_id: str, payload: dict) -> bool:
        ws = self.conns.get(ext_id)
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_json(payload)
            return True
        except (ConnectionResetError, RuntimeError):
            return False

    async def deliver(self, ext_id: str, msg: Msg):
        if ext_id not in self.conns:
            return False
        msg_id = f"s{next(self._ids)}"
        payload = {"type": "message", "id": msg_id, "kind": msg.kind, "text": msg.text, "reply_to": msg.reply_to}
        if msg.media:
            try:
                ok = await self.media.ensure_local(msg.media)
            except Exception:
                log.exception("media fetch failed")
                ok = False
            if ok:
                payload["media_url"] = f"/media/{msg.media.media_id}"
                payload["mime"] = msg.media.mime
            else:
                payload["text"] = (msg.text or "") + " [медиафайл недоступен]"
        return msg_id if await self._send(ext_id, payload) else False

    async def edit(self, ext_id: str, msg_id: str, text: str, kind: str) -> bool:
        return await self._send(ext_id, {"type": "edit", "id": msg_id, "text": text})

    async def system(self, ext_id: str, event: str, text: str) -> bool:
        return await self._send(ext_id, {"type": "system", "event": event, "text": text})

    async def ask_rating(self, ext_id: str, dialog_id: int, text: str) -> bool:
        return await self._send(ext_id, {"type": "rate", "dialog_id": dialog_id, "text": text})


def build_app(service: ChatService, transport: AppTransport, media: MediaStore) -> web.Application:
    app = web.Application(client_max_size=config.MAX_UPLOAD_MB * 1024 * 1024)

    async def index(_):
        return web.FileResponse(WEB_DIR / "index.html")

    async def privacy(_):
        body = PRIVACY_TEXT.replace("\n", "<br>")
        return web.Response(text=f"<!doctype html><meta charset=utf-8><body style='font-family:sans-serif;"
                                 f"max-width:640px;margin:2em auto;line-height:1.5'>{body}</body>",
                            content_type="text/html")

    async def get_media(request: web.Request):
        item = media.get(request.match_info["media_id"])
        if not item:
            raise web.HTTPNotFound()
        data, mime = item
        return web.Response(body=data, content_type=mime.split(";")[0],
                            headers={"Cache-Control": "private, max-age=3600"})

    async def upload(request: web.Request):
        device = request.query.get("device_id", "")
        if device not in transport.conns:
            raise web.HTTPForbidden(text="not connected")
        uid = make_uid(PLATFORM, device)
        mime = (request.content_type or "").lower()
        if request.query.get("purpose") == "verify":
            if service.in_chat(uid) or not await service.can_submit_verification(uid):
                raise web.HTTPBadRequest(text="verification not expected")
            if not mime.startswith("video/"):
                raise web.HTTPUnsupportedMediaType(text="only video")
        else:
            if not service.in_chat(uid):
                raise web.HTTPBadRequest(text="not in chat")
            if not mime.startswith(ALLOWED_UPLOAD):
                raise web.HTTPUnsupportedMediaType(text="only image/video/audio")
        data = await request.read()
        if not data:
            raise web.HTTPBadRequest(text="empty")
        return web.json_response({"media_id": media.put(data, mime)})

    async def ws_handler(request: web.Request):
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        device = None
        uid = None
        try:
            async for raw in ws:
                if raw.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(raw.data)
                except ValueError:
                    continue
                t = data.get("type")

                if device is None:
                    if t != "hello" or not DEVICE_RE.match(str(data.get("device_id", ""))):
                        await ws.send_json({"type": "error", "text": "first message must be hello with device_id"})
                        continue
                    device = data["device_id"]
                    uid = make_uid(PLATFORM, device)
                    old = transport.conns.get(device)
                    if old is not None and not old.closed:
                        await old.close()           # то же устройство открыло вторую вкладку
                        await service.disconnect(uid)
                    transport.conns[device] = ws
                    await service.db.ensure_user(uid)
                    if data.get("privacy_accepted"):
                        await service.db.accept_privacy(uid)
                    age = data.get("age")
                    user = await service.db.get_user(uid)
                    if isinstance(age, int) and user["age"] is None:
                        err = await service.set_age(uid, age)
                        if err:
                            await ws.send_json({"type": "error", "text": err})
                    st = await service.status(uid)
                    await ws.send_json({"type": "status", "status": st, "uid": uid})
                    await ws.send_json({"type": "profile", **await service.profile(uid)})
                    if st == "need_verify":
                        await service.notify(uid, "need_verify")    # пришлёт задание
                    continue

                if t == "search":
                    await service.search(uid)
                elif t == "next":
                    await service.next(uid)
                elif t == "stop":
                    await service.stop(uid)
                elif t == "report":
                    did = data.get("dialog_id")
                    await service.report(uid, int(did) if isinstance(did, int) else None)
                elif t == "skip_verify":
                    await service.skip_verification(uid)
                    await ws.send_json({"type": "status", "status": await service.status(uid), "uid": uid})
                elif t == "start_verify":
                    await service.start_verification(uid)
                elif t == "set_only_verified":
                    await service.set_only_verified(uid, bool(data.get("value")))
                    await ws.send_json({"type": "profile", **await service.profile(uid)})
                elif t == "set_min_rating":
                    try:
                        await service.set_min_rating(uid, int(data.get("value", 0)))
                    except (TypeError, ValueError):
                        pass
                    await ws.send_json({"type": "profile", **await service.profile(uid)})
                elif t == "block":
                    did = data.get("dialog_id")
                    await service.block(uid, int(did) if isinstance(did, int) else None)
                elif t == "promo":
                    await service.redeem_promo(uid, str(data.get("code", ""))[:32])
                    await ws.send_json({"type": "profile", **await service.profile(uid)})
                elif t == "set_badge":
                    await service.set_badge(uid, bool(data.get("value")))
                    await ws.send_json({"type": "profile", **await service.profile(uid)})
                elif t == "get_rating":
                    await ws.send_json({"type": "rating", "text": re.sub(r"<[^>]+>", "", await service.rating_info(uid))})
                elif t == "get_achievements":
                    await ws.send_json({"type": "achievements", "text": await service.achievements_text(uid)})
                elif t == "get_profile":
                    await ws.send_json({"type": "profile", **await service.profile(uid)})
                elif t == "rate":
                    try:
                        ok = await service.rate(uid, int(data.get("dialog_id")), int(data.get("value")))
                    except (TypeError, ValueError):
                        continue
                    await ws.send_json({"type": "rated", "dialog_id": data.get("dialog_id"), "ok": ok})
                elif t == "verify":
                    item = media.get(str(data.get("media_id", "")))
                    if not item:
                        await ws.send_json({"type": "error", "text": "видео не найдено, загрузи заново"})
                        continue
                    await service.submit_verification(
                        uid, Media("video", media_id=str(data["media_id"]), mime=item[1]))
                elif t == "edit":
                    if data.get("id") and data.get("text"):
                        await service.edit_message(uid, str(data["id"])[:40], str(data["text"])[:4000])
                elif t == "message":
                    text = data.get("text")
                    text = str(text)[:4000] if text else None
                    ref = str(data["id"])[:40] if data.get("id") else None
                    reply_to = str(data["reply_to"])[:40] if data.get("reply_to") else None
                    media_id = data.get("media_id")
                    if media_id:
                        item = media.get(str(media_id))
                        if not item:
                            await ws.send_json({"type": "error", "text": "файл не найден, загрузи заново"})
                            continue
                        kind = kind_from_mime(item[1])
                        msg = Msg(kind, text, Media(kind, media_id=str(media_id), mime=item[1]))
                    elif text:
                        msg = Msg("text", text)
                    else:
                        continue
                    msg.ref, msg.reply_to = ref, reply_to
                    await service.relay(uid, msg)
        finally:
            if device and transport.conns.get(device) is ws:
                del transport.conns[device]
                await service.disconnect(uid)
        return ws

    app.router.add_get("/", index)
    app.router.add_get("/privacy", privacy)
    app.router.add_get("/ws", ws_handler)
    app.router.add_post("/upload", upload)
    app.router.add_get("/media/{media_id}", get_media)
    return app
