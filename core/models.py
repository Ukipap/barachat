"""Общие модели: одно сообщение понятно любой платформе."""

from dataclasses import dataclass


@dataclass
class Media:
    kind: str                       # photo, video, animation, voice, audio, video_note, document
    tg_file_id: str | None = None   # если файл пришёл из Telegram
    media_id: str | None = None     # если файл лежит в MediaStore (пришёл из приложения или скачан из TG)
    mime: str | None = None


@dataclass
class Msg:
    kind: str                                   # text, sticker, photo, video, voice, ...
    text: str | None = None                     # текст или подпись
    media: Media | None = None
    tg_copy: tuple[int, int] | None = None      # (chat_id, message_id) — для быстрой пересылки TG→TG
    ref: str | None = None                      # id сообщения у отправительницы (для ответов и правок)
    reply_to: str | None = None                 # ответ на сообщение: id у отправительницы → ядро меняет на id у получательницы


# Пользователь во всей системе — строка "платформа:id", например "tg:12345" или "app:abc123".
def make_uid(platform: str, ext_id) -> str:
    return f"{platform}:{ext_id}"


def split_uid(uid: str) -> tuple[str, str]:
    platform, ext = uid.split(":", 1)
    return platform, ext
