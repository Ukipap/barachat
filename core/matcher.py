"""Подбор собеседников среди ВСЕХ участников, независимо от платформы."""

import asyncio
import itertools
import time
from collections import deque
from dataclasses import dataclass

from . import config


def ages_compatible(a: int, b: int) -> bool:
    """Оба 18+ → можно. Если кто-то младше 18 → оба не старше 19 и разница ≤ 3 лет."""
    if a >= 18 and b >= 18:
        return True
    if max(a, b) > config.TEEN_MAX_AGE:
        return False
    return abs(a - b) <= config.TEEN_MAX_GAP


@dataclass
class Seeker:
    """Кто ищет собеседницу и с какими условиями."""
    uid: str
    age: int
    verified: bool = False
    only_verified: bool = False     # «только с проверенными»
    rating: int | None = None       # % 👍; None — мало оценок (новенькая)
    min_rating: int = 0             # фильтр «рейтинг от …%»
    blocked: frozenset = frozenset()   # с кем нельзя соединять («больше не соединять» в обе стороны)


def compatible(a: Seeker, b: Seeker) -> bool:
    if b.uid in a.blocked or a.uid in b.blocked:
        return False
    if not ages_compatible(a.age, b.age):
        return False
    if a.only_verified and not b.verified:
        return False
    if b.only_verified and not a.verified:
        return False
    # фильтр по рейтингу; новеньких (rating=None) пропускаем, иначе им не набрать оценок
    if a.min_rating and b.rating is not None and b.rating < a.min_rating:
        return False
    if b.min_rating and a.rating is not None and a.rating < b.min_rating:
        return False
    return True


class Matcher:
    """Очередь — по порядку ожидания: новичка соединяем с тем, кто ждёт дольше всех."""

    def __init__(self):
        self.queue: list[Seeker] = []
        self.partner: dict[str, str] = {}
        self.buffers: dict[tuple[str, str], deque] = {}
        self.last_partner: dict[str, str] = {}
        self.dialog_ids: dict[tuple[str, str], int] = {}     # пара → номер диалога (для оценок)
        self.started: dict[tuple[str, str], float] = {}      # пара → когда начался диалог
        # пара → {(чей чат, id в нём): (у кого копия, id копии, вид, автор)} — для ответов и правок
        self.links: dict[tuple[str, str], dict] = {}
        self._dialog_seq = itertools.count(1)
        self.lock = asyncio.Lock()

    @staticmethod
    def _key(a: str, b: str):
        return (a, b) if a < b else (b, a)

    def in_queue(self, uid: str) -> bool:
        return any(s.uid == uid for s in self.queue)

    async def search(self, me: Seeker) -> str | None:
        uid = me.uid
        async with self.lock:
            if uid in self.partner or self.in_queue(uid):
                return None
            candidates = [i for i, s in enumerate(self.queue) if compatible(me, s)]
            fresh = [i for i in candidates
                     if self.last_partner.get(uid) != self.queue[i].uid
                     and self.last_partner.get(self.queue[i].uid) != uid]
            pick = fresh or candidates
            if pick:
                other = self.queue.pop(pick[0]).uid
                self.partner[uid] = other
                self.partner[other] = uid
                self.buffers[self._key(uid, other)] = deque(maxlen=config.BUFFER_SIZE)
                self.dialog_ids[self._key(uid, other)] = next(self._dialog_seq)
                self.started[self._key(uid, other)] = time.time()
                self.links[self._key(uid, other)] = {}
                return other
            self.queue.append(me)
            return None

    async def leave_queue(self, uid: str) -> bool:
        async with self.lock:
            before = len(self.queue)
            self.queue = [s for s in self.queue if s.uid != uid]
            return len(self.queue) != before

    async def end(self, uid: str) -> tuple[str | None, list, int | None]:
        """Возвращает (собеседник, последние сообщения, номер диалога)."""
        async with self.lock:
            other = self.partner.pop(uid, None)
            if other is None:
                return None, [], None
            self.partner.pop(other, None)
            self.last_partner[uid] = other
            self.last_partner[other] = uid
            key = self._key(uid, other)
            self.started.pop(key, None)
            self.links.pop(key, None)
            return other, list(self.buffers.pop(key, deque())), self.dialog_ids.pop(key, None)

    def seconds_in_dialog(self, uid: str) -> float:
        other = self.partner.get(uid)
        start = self.started.get(self._key(uid, other)) if other else None
        return time.time() - start if start else 0.0

    def link(self, a: str, a_id: str, b: str, b_id: str, kind: str):
        """Сообщение a_id у a и его копия b_id у b — одно и то же сообщение (в обе стороны)."""
        links = self.links.get(self._key(a, b))
        if links is not None:
            links[(a, a_id)] = (b, b_id, kind, a)      # автор — a
            links[(b, b_id)] = (a, a_id, kind, a)

    def linked(self, uid: str, msg_id: str):
        """(у кого копия, id копии, вид, автор) для сообщения msg_id в чате uid — или None."""
        other = self.partner.get(uid)
        links = self.links.get(self._key(uid, other)) if other else None
        return links.get((uid, msg_id)) if links else None

    def record(self, sender: str, receiver: str, entry: dict):
        buf = self.buffers.get(self._key(sender, receiver))
        if buf is not None:
            buf.append(entry)
