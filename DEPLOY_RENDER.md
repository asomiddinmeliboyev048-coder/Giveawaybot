# Render deployment guide

## 1. Create the Telegram bot

1. Open [@BotFather](https://t.me/BotFather).
2. Send `/newbot` and follow the instructions.
3. Copy the token. Never commit it to GitHub or share it publicly.
4. Find your numeric Telegram user ID using a trusted ID bot or Telegram Bot API `getUpdates` after messaging your new bot.

## 2. Prepare the channel

1. Add the bot to the giveaway channel.
2. Promote it to administrator and allow it to post messages.
3. The bot uses `getChatMember` to verify membership. Administrator status is recommended and required by this setup.

## 3. Create PostgreSQL

Create a PostgreSQL database in Render or use an existing managed PostgreSQL provider. Use the Internal Database URL when the worker and database are in the same Render region; otherwise use the external connection URL. Keep it private.

The bot uses PostgreSQL so participant records survive restarts and redeployments. Do not use a local SQLite file on Render's ephemeral filesystem.

## 4. Deploy the worker

1. In Render, choose **New → Blueprint** and connect `asomiddinmeliboyev048-coder/Giveawaybot`.
2. Render reads `render.yaml` and creates a Background Worker.
3. Enter the requested environment values:
   - `BOT_TOKEN`: token from BotFather.
   - `ADMIN_IDS`: your numeric Telegram user ID. Multiple admins can be comma-separated.
   - `DATABASE_URL`: PostgreSQL connection URL.
4. Deploy and check logs for `PostgreSQL schema is ready` and `Bot ishga tushdi`.

A Background Worker is the right Render service type for this long-running polling process. It does not need a public URL or webhook. Worker compute is billed according to the selected Render plan; check current pricing before confirming deployment.

## 5. Create a giveaway

1. Open the bot and send `/start`.
2. Send `/admin`, then press **Yangi tanlov** (or send `/new`).
3. Enter the giveaway title.
4. Enter the channel username (`@channel`) or numeric channel ID.
5. Enter its public URL or private invite link.
6. Enter duration in hours. For three days, enter `72`.
7. Enter the number of winners, for example `5`.
8. Enter exactly five prize names, one per line.
9. The bot checks its admin access and publishes the giveaway post.
10. Participants open the post button, start the bot, and complete membership verification.

## 6. Close and draw

After the deadline:
- `/active` lists active giveaways.
- `/participants ID` sends an Excel-compatible UTF-8 CSV export.
- `/draw ID` re-checks every participant's channel membership and selects distinct winners using Python's system random source.
- `/cancel ID` cancels an active giveaway.

The draw is admin-triggered. Review the participant count and run `/draw ID` after the deadline. Winners and prizes are saved in PostgreSQL before the result is posted to the channel.

## Important notes

- Each Telegram user ID can enter a giveaway only once.
- Membership is checked at entry and immediately before the draw; users who leave before the draw are excluded.
- If the bot loses channel admin permissions, membership checks and posting will fail.
- Run only one copy of the bot with this token. Telegram polling supports one active polling process.
- Never commit `.env`, bot tokens, or database passwords.
