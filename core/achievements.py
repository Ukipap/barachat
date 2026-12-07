"""Достижения: список и проверка. Метрики считает БД (см. DB.metrics)."""

ACHIEVEMENTS = [
    # code, значок и название, описание, метрика, порог
    ("dialogs_1", "👋 Первое знакомство", "первый диалог", "dialogs", 1),
    ("dialogs_10", "💬 Болтушка", "10 диалогов", "dialogs", 10),
    ("dialogs_50", "🗣 Душа компании", "50 диалогов", "dialogs", 50),
    ("dialogs_100", "🏆 Легенда чата", "100 диалогов", "dialogs", 100),
    ("likes_1", "💜 Первая симпатия", "первый 👍 от собеседницы", "likes", 1),
    ("likes_10", "🌟 Любимица", "10 👍 от собеседниц", "likes", 10),
    ("likes_50", "👑 Королева чата", "50 👍 от собеседниц", "likes", 50),
    ("messages_100", "✍️ Писательница", "100 сообщений", "messages", 100),
    ("days_7", "📅 Своя в доску", "7 разных дней в чате", "days", 7),
    ("verified", "✅ Настоящая", "прошла проверку", "verified", 1),
]

BY_CODE = {a[0]: a for a in ACHIEVEMENTS}


def due(metrics: dict, have: set) -> list[tuple]:
    """Какие достижения уже заработаны по метрикам, но ещё не выданы."""
    return [a for a in ACHIEVEMENTS if a[0] not in have and metrics.get(a[3], 0) >= a[4]]


def render(metrics: dict, have: set) -> str:
    """Текст «мои достижения»: полученные и прогресс по остальным."""
    got = [f"{a[1]} — {a[2]}" for a in ACHIEVEMENTS if a[0] in have]
    todo = [f"🔒 {a[1].split(' ', 1)[1]} — {a[2]} ({min(metrics.get(a[3], 0), a[4])}/{a[4]})"
            for a in ACHIEVEMENTS if a[0] not in have]
    out = f"🏅 Достижения: {len(got)} из {len(ACHIEVEMENTS)}\n"
    if got:
        out += "\n" + "\n".join(got) + "\n"
    if todo:
        out += "\nЕщё впереди:\n" + "\n".join(todo)
    return out
