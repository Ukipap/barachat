# BaraChat — anonymous chat (Telegram bot + web app)

> 🇷🇺 Русская версия: [README.ru.md](README.ru.md)

BaraChat is an anonymous one-to-one chat for Russian-speaking girls. A single Python server runs
**one matchmaking queue for every platform**: someone on the Telegram bot can be matched with someone
in the web app, and messages, photos, replies and edits go both ways.

The core knows nothing about Telegram or the browser. Each platform is a small adapter, so a new
client (for example a mobile app) can be added without touching the matching logic.

## Features

**Chat**
- Cross-platform matching: Telegram ↔ Telegram, app ↔ app, Telegram ↔ app
- Text, photos, videos, video notes, files, replies to a specific message and message edits, in both directions
- Media unlocks only 60 seconds into a chat, to cut down on unsolicited pictures
- Age rule: two adults can always be matched; if either user is under 18, both must be 19 or younger and at most 3 years apart
- "Never match me with her again" after a chat, or `/block` during one

**Safety and moderation**
- Verification with a Telegram video note, checked by moderators
- Reports go to a moderators' group with **Ban / Close** buttons
- Rating: share of 👍 over the last 50 ratings, with an automatic flag when a user's rating gets very low
- Bans, unbans and data wipe on request

**Monetisation and growth**
- Premium paid with **Telegram Stars**: plans, refunds, gifting premium to a chat partner, promo codes, time-limited sales
- Rating filter: 50%+ for free users, 80%+ for premium users
- Referral rewards and ad-source tracking through deep-link tags (`/start=tiktok`, …) with a `/sources` report
- Broadcasts to all users, posting to the bot's channel, 10 achievements

**Admin**
- Web admin panel at `/admin`: overview, reports, user search, payments, promo codes and sales
- Password login with a 10-minute lockout after 5 wrong attempts, 12-hour sessions, HTTP-only cookie
- Admin commands in Telegram: `/stats`, `/sources`, `/broadcast`, `/user`, `/ban`, `/unban`, `/wipe`, `/givepremium`, `/refund`

## Tech stack

Python 3.11+, [aiogram 3](https://docs.aiogram.dev/) (Telegram), aiohttp (WebSocket server and admin
panel), SQLite through aiosqlite, python-dotenv. The web client is a single vanilla JavaScript page.

## Architecture

```
main.py                  starts the core, the Telegram bot(s) and the web server in one process
core/                    platform-independent logic
  service.py             search, next, stop, report, forwarding, bans, premium, ratings
  matcher.py             queue, pairs and the age rule
  db.py                  SQLite: users, bans, reports, payments, settings
  media.py               temporary media store for Telegram ↔ app transfers
  models.py              shared message model; user ids look like "tg:123" or "app:abc"
  achievements.py, texts.py, config.py
adapters/
  telegram_bot.py        Telegram adapter (aiogram), plus optional verification and reports bots
  app_ws.py              web app adapter: WebSocket /ws, /upload, /media/<id>
  admin_web.py           admin panel at /admin
web/
  index.html             web app client
  admin.html             admin panel UI
tests/                   end-to-end tests of the main flows
```

To add a platform, write an adapter with two methods, `deliver()` and `system()`, and register it in `main.py`.

## Installation

### 1. Requirements

- Python **3.11 or newer**. On Windows, tick **"Add python.exe to PATH"** in the installer.
- A Telegram bot token from [@BotFather](https://t.me/BotFather).
- Your Telegram user ID (send any message to [@userinfobot](https://t.me/userinfobot)).

### 2. Get the code

```bash
git clone https://github.com/Ukipap/barachat.git
cd barachat
```

### 3. Create a virtual environment and install dependencies

Windows (PowerShell):

```powershell
py -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

macOS / Linux:

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 4. Configure

Copy `.env.example` to `.env` and fill it in:

| Variable | Required | What it is |
|---|---|---|
| `BOT_TOKEN` | yes* | Main bot token from @BotFather. Without it only the web app runs. |
| `ADMIN_IDS` | yes | Your Telegram ID (comma-separated for several admins). |
| `MODERATOR_IDS` | no | IDs of people who can check verifications and handle reports. |
| `ADMIN_PANEL_PASSWORD` | no | Password for `/admin`. Empty means the panel is off. Use a long one. |
| `REPORTS_CHAT_ID` | no | Group for reports. Or add the bot to a group and send `/setreports` there as an admin. |
| `CHANNEL` | no | The bot's channel, e.g. `@barachat_news`. The bot must be an admin there. |
| `CONTACT` | no | Contact shown in the privacy policy and `/paysupport`. |
| `VERIFY_BOT_TOKEN`, `REPORTS_BOT_TOKEN` | no | Optional helper bots that deliver verifications and reports. |
| `DB_PATH` | no | SQLite file, default `anonchat.db`. |
| `WEB_HOST`, `WEB_PORT` | no | Web server address, default `0.0.0.0:8080`. |
| `REQUIRE_VERIFICATION` | no | `0` turns verification off (handy for local testing). |

Matching rules, premium prices, rating thresholds and timers are in `core/config.py`.

### 5. Run

```bash
python main.py
```

You should see:

```
Сервер приложения: http://localhost:8080
Telegram-бот запущен
```

### 6. Try it

- **App ↔ app:** open http://localhost:8080 in a normal window and in an incognito window
  (tabs of the same browser count as one device).
- **Bot ↔ bot:** use two Telegram accounts.
- **Bot ↔ app:** one person in Telegram, one in the browser, then send text and photos both ways.
- **From a phone:** connect it to the same Wi-Fi and open `http://<your-PC-IP>:8080` (find the IP with `ipconfig`).
  If it doesn't load, allow Python through Windows Firewall.
- **Admin panel:** set `ADMIN_PANEL_PASSWORD`, restart, open http://localhost:8080/admin.

## Running the tests

Each test file runs on its own:

```bash
python tests/test_flow.py .
python tests/test_rating.py .
python tests/test_premium.py .
```

## Known limitations

- Web app users are identified by a device ID: clearing browser data creates a new account.
- The queue and active chats live in memory, so a restart ends all current chats.
- Telegram stickers show as emoji in the app, and voice messages from the app arrive in Telegram as audio files.
- Premium can be bought only in the Telegram bot for now.
- For a public launch you need a domain and HTTPS (the admin panel especially).
