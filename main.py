import asyncio
import csv
import html
import io
import logging
import os
import random
from datetime import datetime, timezone

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("giveawaybot")

if not BOT_TOKEN or not DATABASE_URL or not ADMIN_IDS:
    raise RuntimeError("BOT_TOKEN, DATABASE_URL va ADMIN_IDS environment variables majburiy.")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
pool: asyncpg.Pool | None = None
bot_username = ""


class NewGiveaway(StatesGroup):
    title = State()
    channel = State()
    channel_url = State()
    duration = State()
    winners = State()
    prizes = State()


def admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def panel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Yangi tanlov", callback_data="admin:new")],
        [InlineKeyboardButton(text="📊 Faol tanlovlar", callback_data="admin:active")],
        [InlineKeyboardButton(text="ℹ️ Yordam", callback_data="admin:help")],
    ])


def remaining(end_at: datetime) -> str:
    seconds = max(0, int((end_at - datetime.now(timezone.utc)).total_seconds()))
    hours, rem = divmod(seconds, 3600)
    return f"{hours} soat {rem // 60} daqiqa"


async def init_db() -> None:
    global pool
    pool = await asyncpg.create_pool(
        DATABASE_URL, min_size=1, max_size=5, command_timeout=30,
        ssl="require" if "localhost" not in DATABASE_URL and "127.0.0.1" not in DATABASE_URL else None,
    )
    async with pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS giveaways (
            id BIGSERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            channel_url TEXT NOT NULL,
            duration_hours INTEGER NOT NULL,
            winners_count INTEGER NOT NULL,
            prizes TEXT[] NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','drawing','completed','cancelled')),
            starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ends_at TIMESTAMPTZ NOT NULL,
            post_message_id BIGINT,
            created_by BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ
        );
        CREATE TABLE IF NOT EXISTS participants (
            id BIGSERIAL PRIMARY KEY,
            giveaway_id BIGINT NOT NULL REFERENCES giveaways(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            username TEXT,
            first_name TEXT NOT NULL,
            joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(giveaway_id,user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_participants_giveaway ON participants(giveaway_id);
        CREATE TABLE IF NOT EXISTS giveaway_winners (
            id BIGSERIAL PRIMARY KEY,
            giveaway_id BIGINT NOT NULL REFERENCES giveaways(id) ON DELETE CASCADE,
            place INTEGER NOT NULL,
            user_id BIGINT NOT NULL,
            username TEXT,
            first_name TEXT NOT NULL,
            prize TEXT NOT NULL,
            selected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(giveaway_id,place),
            UNIQUE(giveaway_id,user_id)
        );
        """)
    log.info("PostgreSQL schema is ready")


async def get_giveaway(gid: int):
    async with pool.acquire() as conn:
        return await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1", gid)


async def is_subscribed(channel_id: str, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(channel_id, user_id)
        if member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER):
            return True
        return bool(getattr(member, "is_member", False))
    except TelegramAPIError as exc:
        log.warning("Membership check failed for %s: %s", user_id, exc)
        return False


async def join_giveaway(target, gid: int, user) -> None:
    giveaway = await get_giveaway(gid)
    if not giveaway:
        await target.answer("❌ Tanlov topilmadi.")
        return
    if giveaway["status"] != "active" or giveaway["ends_at"] <= datetime.now(timezone.utc):
        await target.answer("⏳ Bu tanlovga ro‘yxatdan o‘tish yopilgan.")
        return
    if not await is_subscribed(giveaway["channel_id"], user.id):
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📢 Kanalga obuna bo‘lish", url=giveaway["channel_url"])],
            [InlineKeyboardButton(text="🔄 Qayta tekshirish", callback_data=f"join:{gid}")],
        ])
        await target.answer("Avval kanalga obuna bo‘ling, keyin qayta tekshiring.", reply_markup=keyboard)
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            current = await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1 FOR UPDATE", gid)
            if not current or current["status"] != "active" or current["ends_at"] <= datetime.now(timezone.utc):
                await target.answer("⏳ Tanlov yakunlangan.")
                return
            await conn.execute("""
                INSERT INTO participants(giveaway_id,user_id,username,first_name)
                VALUES($1,$2,$3,$4) ON CONFLICT(giveaway_id,user_id) DO NOTHING
            """, gid, user.id, user.username, user.first_name or "Telegram foydalanuvchisi")
            count = await conn.fetchval("SELECT COUNT(*) FROM participants WHERE giveaway_id=$1", gid)
    await target.answer(f"🎉 Siz tanlov ishtirokchilari ro‘yxatidasiz!\n👥 Ishtirokchilar: <b>{count}</b>")


@dp.message(CommandStart())
async def start(message: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg.startswith("join_"):
        try:
            await join_giveaway(message, int(arg[5:]), message.from_user)
        except ValueError:
            await message.answer("Noto‘g‘ri tanlov havolasi.")
        return
    if admin(message.from_user.id):
        await message.answer("👋 <b>Giveawaybot admin paneli</b>", reply_markup=panel())
    else:
        await message.answer("Assalomu alaykum! Tanlovda qatnashish uchun kanal postidagi «Ishtirok etish» tugmasini bosing.")


@dp.callback_query(F.data.startswith("join:"))
async def check_join(callback: CallbackQuery):
    try:
        await join_giveaway(callback.message, int(callback.data.split(":")[1]), callback.from_user)
        await callback.answer()
    except (ValueError, IndexError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)


@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if admin(message.from_user.id):
        await message.answer("⚙️ <b>Boshqaruv paneli</b>", reply_markup=panel())


@dp.callback_query(F.data == "admin:new")
async def new_button(callback: CallbackQuery, state: FSMContext):
    if not admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    await state.clear()
    await state.set_state(NewGiveaway.title)
    await callback.message.answer("📝 Tanlov nomini yuboring:")
    await callback.answer()


@dp.callback_query(F.data == "admin:active")
async def active_button(callback: CallbackQuery):
    if not admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    await list_active(callback.message)
    await callback.answer()


@dp.callback_query(F.data == "admin:help")
async def help_button(callback: CallbackQuery):
    if admin(callback.from_user.id):
        await callback.message.answer(
            "<b>Buyruqlar</b>\n/new — tanlov yaratish\n/active — faol tanlovlar\n"
            "/participants ID — CSV ro‘yxat\n/draw ID — random qur'a\n/cancel ID — bekor qilish"
        )
    await callback.answer()


@dp.message(Command("new"))
async def new_command(message: Message, state: FSMContext):
    if not admin(message.from_user.id):
        return
    await state.clear()
    await state.set_state(NewGiveaway.title)
    await message.answer("📝 Tanlov nomini yuboring:")


@dp.message(NewGiveaway.title)
async def set_title(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value or len(value) > 180:
        await message.answer("Nom 1–180 belgidan iborat bo‘lsin. Qayta yuboring:")
        return
    await state.update_data(title=value)
    await state.set_state(NewGiveaway.channel)
    await message.answer("📢 Kanalning @username yoki -100... ID raqamini yuboring. Bot kanal administratori bo‘lishi shart.")


@dp.message(NewGiveaway.channel)
async def set_channel(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    try:
        chat = await bot.get_chat(value)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            await message.answer("❌ Bot kanal administratori emas. Uni admin qilib, qayta yuboring:")
            return
    except TelegramAPIError as exc:
        await message.answer(f"❌ Kanalni aniqlab bo‘lmadi. ID/username ni tekshiring.\n<code>{html.escape(str(exc)[:180])}</code>")
        return
    await state.update_data(channel_id=str(chat.id), channel_username=chat.username)
    await state.set_state(NewGiveaway.channel_url)
    suggested = f"https://t.me/{chat.username}" if chat.username else ""
    await message.answer("🔗 Kanal havolasini yuboring (maxfiy kanal uchun invite link):" + (f"\nTavsiya: {suggested}" if suggested else ""))


@dp.message(NewGiveaway.channel_url)
async def set_channel_url(message: Message, state: FSMContext):
    url = (message.text or "").strip()
    data = await state.get_data()
    if not url and data.get("channel_username"):
        url = f"https://t.me/{data['channel_username']}"
    if not (url.startswith("https://t.me/") or url.startswith("https://telegram.me/")):
        await message.answer("Havola https://t.me/... ko‘rinishida bo‘lishi kerak:")
        return
    await state.update_data(channel_url=url)
    await state.set_state(NewGiveaway.duration)
    await message.answer("⏱ Tanlov davomiyligini soatlarda yuboring. 3 kun = 72 soat.")


@dp.message(NewGiveaway.duration)
async def set_duration(message: Message, state: FSMContext):
    try:
        hours = int((message.text or "").strip())
    except ValueError:
        hours = 0
    if not 1 <= hours <= 720:
        await message.answer("1 dan 720 soatgacha kiriting:")
        return
    await state.update_data(hours=hours)
    await state.set_state(NewGiveaway.winners)
    await message.answer("🏆 Nechta g‘olib bo‘lsin? (1–20)")


@dp.message(NewGiveaway.winners)
async def set_winners(message: Message, state: FSMContext):
    try:
        count = int((message.text or "").strip())
    except ValueError:
        count = 0
    if not 1 <= count <= 20:
        await message.answer("1 dan 20 gacha son kiriting:")
        return
    await state.update_data(winners=count)
    await state.set_state(NewGiveaway.prizes)
    await message.answer(f"🎁 Aynan {count} ta sovrin nomini yuboring, har birini yangi qatordan yozing:")


@dp.message(NewGiveaway.prizes)
async def set_prizes(message: Message, state: FSMContext):
    data = await state.get_data()
    prizes = [x.strip() for x in (message.text or "").splitlines() if x.strip()]
    if len(prizes) != data["winners"] or any(len(x) > 160 for x in prizes):
        await message.answer(f"Aynan {data['winners']} ta sovrin kerak. Har birini alohida qatorda yuboring:")
        return
    try:
        chat = await bot.get_chat(data["channel_id"])
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            raise RuntimeError("Bot kanal administratori emas.")
        async with pool.acquire() as conn:
            gid = await conn.fetchval("""
                INSERT INTO giveaways(title,channel_id,channel_url,duration_hours,winners_count,prizes,ends_at,created_by)
                VALUES($1,$2,$3,$4,$5,$6,NOW()+($4 * INTERVAL '1 hour'),$7) RETURNING id
            """, data["title"], data["channel_id"], data["channel_url"], data["hours"], data["winners"], prizes, message.from_user.id)
            row = await conn.fetchrow("SELECT ends_at FROM giveaways WHERE id=$1", gid)
        bot_link = f"https://t.me/{bot_username}?start=join_{gid}"
        text = (
            f"🎁 <b>{html.escape(data['title'])}</b>\n\n🏆 <b>Sovrinlar:</b>\n"
            + "\n".join(f"{i}. {html.escape(prize)}" for i, prize in enumerate(prizes, 1))
            + f"\n\n👥 G‘oliblar: <b>{data['winners']}</b>"
            + f"\n⏳ Davomiyligi: <b>{data['hours']} soat</b>"
            + "\n\nQatnashish uchun tugmani bosing. Bot kanalga obunangizni tekshiradi."
        )
        post = await bot.send_message(
            data["channel_id"], text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🎉 Tanlovda ishtirok etish", url=bot_link)]
            ])
        )
        async with pool.acquire() as conn:
            await conn.execute("UPDATE giveaways SET post_message_id=$1 WHERE id=$2", post.message_id, gid)
        await message.answer(
            f"✅ <b>Tanlov yaratildi!</b>\nID: <code>{gid}</code>\n"
            f"👥 G‘oliblar: {data['winners']}\n⏳ Muddat: {data['hours']} soat\n"
            f"📅 Tugash vaqti: {row['ends_at'].astimezone().strftime('%d.%m.%Y %H:%M')}\n\n"
            f"Qur'a: <code>/draw {gid}</code>\nRo‘yxat: <code>/participants {gid}</code>",
            reply_markup=panel()
        )
    except Exception:
        log.exception("Giveaway creation failed")
        await message.answer("❌ Tanlov yaratilmadi. Kanal ID, bot admin huquqlari va post yuborish ruxsatini tekshiring.")
    finally:
        await state.clear()


async def list_active(message: Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT g.id,g.title,g.ends_at,g.winners_count,COUNT(p.id)::INT AS total
            FROM giveaways g LEFT JOIN participants p ON p.giveaway_id=g.id
            WHERE g.status='active' GROUP BY g.id ORDER BY g.created_at DESC LIMIT 25
        """)
    if not rows:
        await message.answer("Faol tanlovlar yo‘q.")
        return
    lines = ["📊 <b>Faol tanlovlar</b>"]
    for row in rows:
        lines.append(
            f"\n<b>#{row['id']} — {html.escape(row['title'])}</b>\n"
            f"👥 {row['total']} ishtirokchi · 🏆 {row['winners_count']} g‘olib\n"
            f"⏳ {remaining(row['ends_at'])}\n<code>/draw {row['id']}</code>"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("active"))
async def active_command(message: Message):
    if admin(message.from_user.id):
        await list_active(message)


@dp.message(Command("participants"))
async def participants_command(message: Message, command: CommandObject):
    if not admin(message.from_user.id):
        return
    try:
        gid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Foydalanish: /participants 12")
        return
    async with pool.acquire() as conn:
        giveaway = await conn.fetchrow("SELECT title FROM giveaways WHERE id=$1", gid)
        rows = await conn.fetch("SELECT user_id,username,first_name,joined_at FROM participants WHERE giveaway_id=$1 ORDER BY joined_at", gid)
    if not giveaway:
        await message.answer("Tanlov topilmadi.")
        return
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["telegram_id", "username", "first_name", "joined_at_utc"])
    for row in rows:
        writer.writerow([row["user_id"], row["username"] or "", row["first_name"], row["joined_at"].astimezone(timezone.utc).isoformat()])
    file = BufferedInputFile(output.getvalue().encode("utf-8-sig"), filename=f"giveaway_{gid}_participants.csv")
    await message.answer_document(file, caption=f"📋 {html.escape(giveaway['title'])}\nIshtirokchilar: {len(rows)}")


@dp.message(Command("draw"))
async def draw_command(message: Message, command: CommandObject):
    if not admin(message.from_user.id):
        return
    try:
        gid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Foydalanish: /draw 12")
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            giveaway = await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1 FOR UPDATE", gid)
            if not giveaway:
                await message.answer("Tanlov topilmadi.")
                return
            if giveaway["status"] != "active":
                await message.answer("Tanlov faol emas yoki qur'a allaqachon o‘tkazilgan.")
                return
            if giveaway["ends_at"] > datetime.now(timezone.utc):
                await message.answer(f"⏳ Tanlov hali tugamagan. Qolgan vaqt: {remaining(giveaway['ends_at'])}")
                return
            await conn.execute("UPDATE giveaways SET status='drawing' WHERE id=$1", gid)
            participants = await conn.fetch("SELECT user_id,username,first_name FROM participants WHERE giveaway_id=$1 ORDER BY joined_at", gid)

    eligible = []
    for person in participants:
        if await is_subscribed(giveaway["channel_id"], person["user_id"]):
            eligible.append(person)

    if not eligible:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE giveaways SET status='completed',completed_at=NOW() WHERE id=$1", gid)
        await message.answer("⚠️ Obunasi tasdiqlangan ishtirokchi topilmadi. Tanlov yakunlandi.")
        return

    chosen = random.SystemRandom().sample(eligible, min(giveaway["winners_count"], len(eligible)))
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                for place, person in enumerate(chosen, 1):
                    await conn.execute("""
                        INSERT INTO giveaway_winners(giveaway_id,place,user_id,username,first_name,prize)
                        VALUES($1,$2,$3,$4,$5,$6)
                    """, gid, place, person["user_id"], person["username"], person["first_name"], giveaway["prizes"][place - 1])
                await conn.execute("UPDATE giveaways SET status='completed',completed_at=NOW() WHERE id=$1", gid)
    except Exception:
        log.exception("Saving winners failed for giveaway %s", gid)
        async with pool.acquire() as conn:
            await conn.execute("UPDATE giveaways SET status='active' WHERE id=$1 AND status='drawing'", gid)
        await message.answer("❌ Natijani saqlashda xatolik. Qur'ani qayta boshlash mumkin.")
        return

    lines = [
        f"🎉 <b>{html.escape(giveaway['title'])} — G‘OLIBLAR!</b>",
        f"👥 Ro‘yxat: {len(participants)} · ✅ Obunasi tasdiqlandi: {len(eligible)}",
        ""
    ]
    for place, person in enumerate(chosen, 1):
        name = html.escape(person["first_name"])
        username = f" (@{html.escape(person['username'])})" if person["username"] else ""
        lines.append(f"<b>{place}-o‘rin:</b> {name}{username}\n🎁 {html.escape(giveaway['prizes'][place - 1])}")
    lines.append("\nRandom qur'a yakunlandi. Barcha g‘oliblarni tabriklaymiz! 🥳")
    result = "\n".join(lines)
    try:
        await bot.send_message(giveaway["channel_id"], result)
    except TelegramAPIError:
        log.exception("Could not publish draw result to channel")
        await message.answer("G‘oliblar saqlandi, ammo kanalga natija yuborilmadi.\n\n" + result)
        return
    await message.answer("✅ Qur'a yakunlandi va kanalga yuborildi.\n\n" + result)


@dp.message(Command("cancel"))
async def cancel_command(message: Message, command: CommandObject):
    if not admin(message.from_user.id):
        return
    try:
        gid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Foydalanish: /cancel 12")
        return
    async with pool.acquire() as conn:
        result = await conn.execute("UPDATE giveaways SET status='cancelled' WHERE id=$1 AND status='active'", gid)
    await message.answer("⛔ Tanlov bekor qilindi." if result.endswith("1") else "Faol tanlov topilmadi.")


@dp.message(Command("help"))
async def help_command(message: Message):
    if admin(message.from_user.id):
        await message.answer("<b>Buyruqlar</b>\n/admin — panel\n/new — tanlov yaratish\n/active — faol tanlovlar\n/participants ID — CSV\n/draw ID — random qur'a\n/cancel ID — bekor qilish")
    else:
        await message.answer("Tanlovda qatnashish uchun kanal postidagi tugmani bosing.")


async def main():
    global bot_username
    await init_db()
    me = await bot.get_me()
    bot_username = me.username or ""
    if not bot_username:
        raise RuntimeError("Bot username topilmadi.")
    log.info("Bot ishga tushdi: @%s", bot_username)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if pool:
            await pool.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
