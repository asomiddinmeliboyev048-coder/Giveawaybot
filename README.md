# Giveawaybot

Professional Telegram giveaway manager built with Python, aiogram 3 and PostgreSQL.

## Features
- Admin-only giveaway creation and management
- Telegram channel membership verification
- One entry per Telegram account
- Persistent PostgreSQL storage
- Re-check channel membership before drawing
- Cryptographically secure random winner selection without duplicates
- Public draw announcement and CSV participant export
- Render Background Worker deployment

## Requirements
- Python 3.11+
- Telegram bot token from @BotFather
- Telegram numeric admin user ID
- Channel where the bot is an administrator
- PostgreSQL connection URL (`DATABASE_URL`)

See `.env.example` and `DEPLOY_RENDER.md` for setup and deployment instructions.
