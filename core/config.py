import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# служебные боты (необязательно): кружки на проверку и жалобы приходят от них, а не от основного бота
VERIFY_BOT_TOKEN = os.getenv("VERIFY_BOT_TOKEN", "").strip()
REPORTS_BOT_TOKEN = os.getenv("REPORTS_BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
# пароль веб-панели админа (/admin); пусто — панель выключена
ADMIN_PANEL_PASSWORD = os.getenv("ADMIN_PANEL_PASSWORD", "")

# модераторы проверяют видеокружки (админы тоже могут); через запятую
MODERATOR_IDS = {int(x) for x in os.getenv("MODERATOR_IDS", "").replace(" ", "").split(",") if x} | ADMIN_IDS
# отдельный чат (группа) для жалоб; узнать ID: добавь бота в группу и напиши там /chatid
REPORTS_CHAT_ID = int(os.getenv("REPORTS_CHAT_ID") or 0) or None
DB_PATH = os.getenv("DB_PATH", "anonchat.db")
# куда писать пользователям по вопросам данных и оплаты: @ник, почта или ссылка
CONTACT = os.getenv("CONTACT", "").strip() or "[КОНТАКТ ВЛАДЕЛЬЦА]"

# веб-сервер для приложения
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))

# возраст
MIN_AGE = 13
MAX_AGE = 99
TEEN_MAX_AGE = 19
TEEN_MAX_GAP = 3

# жалобы и медиа
BUFFER_SIZE = 20
REPORT_WINDOW_SEC = 30 * 60   # сколько можно пожаловаться после окончания диалога

# фото, видео и файлы — только через минуту после начала диалога
PHOTO_DELAY_SEC = 60
PHOTO_LOCKED_KINDS = {"photo", "video", "animation", "video_note", "document"}

# рейтинг (% 👍 от всех оценок) и фильтр по нему
RATING_MIN_VOTES = 5          # меньше оценок — «новенькая», фильтр её пропускает
RATING_FILTER_FREE = 50       # фильтр «50%+» — бесплатно
RATING_FILTER_PREMIUM = 80    # фильтр «80%+» — премиум
RATING_WINDOW = 50            # рейтинг считается по последним 50 оценкам — из плохого можно выбраться
RATING_LOW_WARN = 50          # ниже — один раз мягко подсказываем
RATING_FLAG_PCT, RATING_FLAG_VOTES = 20, 20   # ниже 20% при 20+ оценках — в чат жалоб модератору
RATING_REPORTER = "system:rating"             # «автор» автоматической жалобы

# премиум за Telegram Stars: (дней, звёзд)
PREMIUM_PLANS = [(7, 50), (30, 150), (90, 350)]
GIFT_PLANS = [(7, 50), (30, 150)]       # подарок собеседнице

# приглашения: обеим по N дней премиума после первого настоящего диалога приглашённой
REFERRAL_DAYS = 3
REFERRAL_MAX_PER_MONTH = 10   # не больше наград в месяц на одну приглашающую

# канал бота, например @barachat_news (пусто — не показываем)
CHANNEL = os.getenv("CHANNEL", "").strip()
CHANNEL_PROMO_EVERY = 5       # напоминать про канал после каждого 5-го диалога
REPORT_TTL_DAYS = 30
MEDIA_TTL_SEC = 3600          # сколько живёт медиафайл для приложения
MAX_UPLOAD_MB = 15

# проверка девушек видеокружком
REQUIRE_VERIFICATION = os.getenv("REQUIRE_VERIFICATION", "1") != "0"
MAX_VERIFY_ATTEMPTS = 3       # сколько раз можно не пройти проверку
