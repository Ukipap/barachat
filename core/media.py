"""Временное хранилище медиа, чтобы файлы ходили между Telegram и приложением.

TG → приложение: файл скачивается у Telegram и отдаётся приложению по ссылке /media/<id>.
Приложение → TG: файл загружается на /upload и отправляется в Telegram байтами.
Файлы живут в памяти MEDIA_TTL_SEC секунд, на диск ничего не пишется.
"""

import secrets
import time
from typing import Awaitable, Callable

from . import config
from .models import Media


class MediaStore:
    def __init__(self):
        self.items: dict[str, tuple[bytes, str, float]] = {}
        # функция скачивания из Telegram: file_id -> (bytes, mime). Задаёт адаптер Telegram.
        self.tg_fetcher: Callable[[str], Awaitable[tuple[bytes, str]]] | None = None

    def _cleanup(self):
        now = time.time()
        for k in [k for k, (_, _, exp) in self.items.items() if exp < now]:
            del self.items[k]

    def put(self, data: bytes, mime: str) -> str:
        self._cleanup()
        media_id = secrets.token_urlsafe(16)
        self.items[media_id] = (data, mime, time.time() + config.MEDIA_TTL_SEC)
        return media_id

    def get(self, media_id: str) -> tuple[bytes, str] | None:
        item = self.items.get(media_id)
        if not item or item[2] < time.time():
            return None
        return item[0], item[1]

    async def ensure_local(self, media: Media) -> bool:
        """Гарантирует, что файл есть в хранилище (скачивает из TG при необходимости)."""
        if media.media_id and self.get(media.media_id):
            return True
        if media.tg_file_id and self.tg_fetcher:
            data, mime = await self.tg_fetcher(media.tg_file_id)
            media.mime = media.mime or mime
            media.media_id = self.put(data, media.mime)
            return True
        return False
