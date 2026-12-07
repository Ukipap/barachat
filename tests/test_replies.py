"""Ответы, правки, задержка фото, канал: python tests/test_replies.py ."""
import asyncio, itertools, os, sys
sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else "."); os.environ.update(BOT_TOKEN="", REQUIRE_VERIFICATION="0")
from core.db import DB; from core.media import MediaStore; from core.service import ChatService
from core.models import Msg, Media
import core.config as cfg

class Fake:
    """Транспорт, который выдаёт id доставленным сообщениям и запоминает правки."""
    def __init__(s, platform, prefix):
        s.platform = platform; s.got = []; s.ids = itertools.count(100); s.prefix = prefix
    async def deliver(s, ext, msg):
        mid = f"{s.prefix}{next(s.ids)}"; s.got.append(("msg", ext, mid, msg.text, msg.reply_to)); return mid
    async def system(s, ext, ev, text): s.got.append(("sys", ext, ev, text)); return True
    async def ask_rating(s, *a): return True
    async def edit(s, ext, mid, text, kind): s.got.append(("edit", ext, mid, text, kind)); return True

async def main():
    db = DB(":memory:"); await db.connect(); svc = ChatService(db, MediaStore())
    tg = Fake("tg", "t"); app = Fake("app", "s"); svc.register(tg); svc.register(app)
    for u in ("tg:1", "app:a", "tg:2"):
        await db.accept_privacy(u); await db.set_age(u, 20)
    last = lambda t, kind: [g for g in t.got if g[0] == kind][-1]

    # --- TG ↔ приложение: ответы в обе стороны
    await svc.search("tg:1"); assert await svc.search("app:a") == "matched"
    await svc.relay("tg:1", Msg("text", "привет", ref="11"))              # у tg:1 id 11 → у app:a s100
    s_id = last(app, "msg")[2]
    await svc.relay("app:a", Msg("text", "и тебе", ref="c1", reply_to=s_id))   # ответ на полученное
    m = last(tg, "msg"); assert m[3] == "и тебе" and m[4] == "11", m      # у tg:1 ответ на его же 11
    t_id = m[2]
    await svc.relay("tg:1", Msg("text", "😊", ref="12", reply_to=t_id))     # tg:1 отвечает на ответ
    assert last(app, "msg")[4] == "c1"                                   # у app:a — на её c1
    await svc.relay("tg:1", Msg("text", "своё", ref="13", reply_to="11"))  # ответ на своё сообщение
    assert last(app, "msg")[4] == s_id
    await svc.relay("tg:1", Msg("text", "x", ref="14", reply_to="999"))    # неизвестное — без цитаты
    assert last(app, "msg")[4] is None

    # --- правки: только своих сообщений, видны в истории для жалоб
    assert await svc.edit_message("tg:1", "11", "привет!!")
    e = last(app, "edit"); assert e[2] == s_id and e[3] == "привет!!" and e[4] == "text"
    assert not await svc.edit_message("app:a", s_id, "чужое")            # чужое сообщение править нельзя
    assert await svc.edit_message("app:a", "c1", "и тебе привет")
    assert last(tg, "edit")[2] == t_id
    buf = svc.matcher.buffers[svc.matcher._key("tg:1", "app:a")]
    assert any(x["kind"] == "edit" and "привет!!" in x["text"] for x in buf)

    # --- фото: первые 60 секунд нельзя, потом можно
    photo = lambda: Msg("photo", None, Media("photo", tg_file_id="P"), ref="20")
    assert not await svc.relay("tg:1", photo())
    assert "через" in last(tg, "sys")[3]
    await svc.relay("tg:1", Msg("voice", None, Media("voice", tg_file_id="V"), ref="21"))   # голосовые можно
    assert last(app, "msg")[0] == "msg"
    svc.matcher.started[svc.matcher._key("tg:1", "app:a")] -= 61
    assert await svc.relay("tg:1", photo())
    await svc.stop("tg:1")
    assert svc.matcher.linked("tg:1", "11") is None                     # связи очищены после диалога

    # --- канал: напоминание после каждого 5-го диалога
    cfg.CHANNEL = "@barachat_news"
    for _ in range(5):
        await svc.search("tg:1"); await svc.search("tg:2"); await svc.stop("tg:1")
    promos = [g for g in tg.got if g[0] == "sys" and g[2] == "channel_promo"]
    assert {g[1] for g in promos} == {"1", "2"} and "@barachat_news" in promos[0][3], promos
    print("REPLIES OK"); await db.conn.close()
asyncio.run(main())
