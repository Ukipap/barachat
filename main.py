"""Точка входа: запускает ядро, Telegram-бота и сервер приложения в одном процессе."""

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiohttp import web

from adapters.admin_web import register_admin
from adapters.app_ws import AppTransport, build_app
from adapters.telegram_bot import (TelegramTransport, build_reports_router, build_router, build_verify_router,
                                   make_admin_notify, make_moderator_notify)
from core import config
from core.db import DB
from core.media import MediaStore
from core.service import ChatService

log = logging.getLogger("main")


async def cleanup_loop(db: DB):
    while True:
        try:
            removed = await db.cleanup_reports()
            if removed:
                log.info("Удалено старых жалоб: %s", removed)
        except Exception:
            log.exception("Ошибка очистки жалоб")
        await asyncio.sleep(6 * 3600)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")

    db = DB(config.DB_PATH)
    await db.connect()
    if not config.REPORTS_CHAT_ID:                       # чат жалоб, заданный командой /setreports
        saved = await db.get_setting("reports_chat_id")
        config.REPORTS_CHAT_ID = int(saved) if saved else None
    media = MediaStore()
    service = ChatService(db, media)

    # --- приложение (WebSocket)
    app_transport = AppTransport(media)
    service.register(app_transport)
    webapp = build_app(service, app_transport, media)
    register_admin(webapp, service)           # веб-панель админа: /admin
    runner = web.AppRunner(webapp)
    await runner.setup()
    await web.TCPSite(runner, config.WEB_HOST, config.WEB_PORT).start()
    log.info("Сервер приложения: http://localhost:%s", config.WEB_PORT)

    cleanup_task = asyncio.create_task(cleanup_loop(db))
    try:
        if config.BOT_TOKEN:
            bot = Bot(config.BOT_TOKEN)
            tg = TelegramTransport(bot, media)
            service.register(tg)
            media.tg_fetcher = tg.fetch
            dp = Dispatcher()
            dp.include_router(build_router(service, tg))

            # служебные боты: кружки — @bara_verifbot, жалобы — @bara_reportbot (если токены заданы)
            helpers = []
            verify_bot = reports_bot = bot
            if config.VERIFY_BOT_TOKEN:
                verify_bot = Bot(config.VERIFY_BOT_TOKEN)
                vdp = Dispatcher()
                vdp.include_router(build_verify_router(service, bot, verify_bot))
                helpers.append((vdp, verify_bot))
            if config.REPORTS_BOT_TOKEN:
                reports_bot = Bot(config.REPORTS_BOT_TOKEN)
                rdp = Dispatcher()
                rdp.include_router(build_reports_router(service))
                helpers.append((rdp, reports_bot))
            service.moderator_notify = make_moderator_notify(tg, verify_bot)
            service.admin_notify = make_admin_notify(reports_bot, media, tg)
            helper_tasks = [asyncio.create_task(hdp.start_polling(hbot, handle_signals=False)) for hdp, hbot in helpers]
            log.info("Telegram-бот запущен%s", f" (+ служебных ботов: {len(helpers)})" if helpers else "")
            try:
                # возвращается, когда бот остановлен (Ctrl+C)
                await dp.start_polling(bot)
            finally:
                for hdp, _ in helpers:
                    try:
                        await hdp.stop_polling()
                    except RuntimeError:
                        pass
                for t in helper_tasks:
                    t.cancel()
                for hbot in {bot, verify_bot, reports_bot}:
                    await hbot.session.close()
        else:
            log.warning("BOT_TOKEN не задан — работает только приложение")
            if config.REQUIRE_VERIFICATION:
                log.warning("Без бота некому проверять кружки. Для тестов: REQUIRE_VERIFICATION=0")
            await asyncio.Event().wait()
    finally:
        cleanup_task.cancel()
        # закрываем подключения приложения, иначе сервер ждёт их до минуты
        for ws in list(app_transport.conns.values()):
            await ws.close()
        await runner.cleanup()
        await db.conn.close()
        log.info("Остановлено")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
