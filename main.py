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
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove)
from dotenv import load_dotenv
from aiohttp import web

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
    rules = State()
    duration = State()
    winners = State()
    prizes = State()


class Registration(StatesGroup):
    contact = State()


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
            rules TEXT NOT NULL DEFAULT '',
            duration_hours INTEGER NOT NULL,
            winners_count INTEGER NOT NULL,
            prizes TEXT[] NOT NULL,
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','drawing','completed','cancelled')),
            starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ends_at TIMESTAMPTZ NOT NULL,
            post_message_id BIGINT,
            result_post_message_id BIGINT,
            result_posted_at TIMESTAMPTZ,
            expiry_notified_at TIMESTAMPTZ,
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
            phone_number TEXT,
            joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(giveaway_id,user_id)
        );
        ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS rules TEXT NOT NULL DEFAULT '';
        ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS result_post_message_id BIGINT;
        ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS result_posted_at TIMESTAMPTZ;
        ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS expiry_notified_at TIMESTAMPTZ;
        ALTER TABLE participants ADD COLUMN IF NOT EXISTS phone_number TEXT;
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


async def list_user_giveaways(message: Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id,title,ends_at,winners_count FROM giveaways
            WHERE status='active' AND ends_at>NOW() ORDER BY ends_at LIMIT 20
        """)
    if not rows:
        await message.answer("Hozircha faol tanlovlar mavjud emas. Yangi tanlovlar e’lon qilinishini kuting.")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🎁 {row['title'][:45]} · #{row['id']}", callback_data=f"join:{row['id']}")]
        for row in rows
    ])
    await message.answer("🎉 <b>Faol tanlovlar</b>\nQatnashmoqchi bo‘lgan tanlovingizni tanlang:", reply_markup=keyboard)


async def join_giveaway(target, gid: int, user, state: FSMContext) -> None:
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
    await state.update_data(giveaway_id=gid)
    await state.set_state(Registration.contact)
    rules = html.escape(giveaway["rules"] or "Qo‘shimcha shartlar belgilanmagan.")
    keyboard = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Telefon raqamimni yuborish", request_contact=True)]], resize_keyboard=True, one_time_keyboard=True)
    await target.answer(
        f"🎁 <b>{html.escape(giveaway['title'])}</b>\n\n📋 <b>Tanlov shartlari:</b>\n{rules}\n\n"
        f"🏆 G‘oliblar soni: <b>{giveaway['winners_count']}</b>\n"
        "🎲 Muddat tugagach, kanalga obunasi tasdiqlangan qatnashchilar orasidan g‘oliblar tasodifiy tanlanadi.\n\n"
        "Ishtirokni yakunlash uchun o‘zingizning telefon raqamingizni yuboring.",
        reply_markup=keyboard
    )


@dp.message(CommandStart())
async def start(message: Message, command: CommandObject, state: FSMContext):
    arg = (command.args or "").strip()
    if arg.startswith("join_"):
        try:
            await join_giveaway(message, int(arg[5:]), message.from_user, state)
        except ValueError:
            await message.answer("Noto‘g‘ri tanlov havolasi.")
        return
    if admin(message.from_user.id):
        await message.answer("👋 <b>Giveawaybot admin paneli</b>", reply_markup=panel())
    else:
        await list_user_giveaways(message)


@dp.callback_query(F.data.startswith("join:"))
async def check_join(callback: CallbackQuery, state: FSMContext):
    try:
        await join_giveaway(callback.message, int(callback.data.split(":")[1]), callback.from_user, state)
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
            "/participants ID — CSV ro‘yxat\n/draw ID — random qur'a\n/publish ID — natijani qayta yuborish\n/cancel ID — bekor qilish"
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
    await state.set_state(NewGiveaway.rules)
    await message.answer("📋 Tanlov shartlarini yuboring. Bir nechta shart bo‘lsa, har birini yangi qatordan yozing:")


@dp.message(NewGiveaway.rules)
async def set_rules(message: Message, state: FSMContext):
    rules = (message.text or "").strip()
    if not rules or len(rules) > 2500:
        await message.answer("Shartlar 1–2500 belgidan iborat bo‘lsin. Qayta yuboring:")
        return
    await state.update_data(rules=rules)
    await state.set_state(NewGiveaway.duration)
    await message.answer("⏱ Tanlov davomiyligini soatlarda yuboring. Masalan, 3 kun = 72 soat.")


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
                INSERT INTO giveaways(title,channel_id,channel_url,rules,duration_hours,winners_count,prizes,ends_at,created_by)
                VALUES($1,$2,$3,$4,$5::INTEGER,$6,$7,NOW()+($5::INTEGER * INTERVAL '1 hour'),$8) RETURNING id
            """, data["title"], data["channel_id"], data["channel_url"], data["rules"], data["hours"], data["winners"], prizes, message.from_user.id)
            row = await conn.fetchrow("SELECT ends_at FROM giveaways WHERE id=$1", gid)
        bot_link = f"https://t.me/{bot_username}?start=join_{gid}"
        await message.answer(
            f"✅ <b>Tanlov yaratildi!</b>\nID: <code>{gid}</code>\n"
            f"👥 G‘oliblar: {data['winners']}\n⏳ Muddat: {data['hours']} soat\n"
            f"📅 Tugash vaqti: {row['ends_at'].astimezone().strftime('%d.%m.%Y %H:%M')}\n\n"
            f"📢 Kanalga e’lonni o‘zingiz joylashingiz mumkin. Ishtirok havolasi:\n{bot_link}\n\n"
            f"Qur'a: <code>/draw {gid}</code>\nRo‘yxat: <code>/participants {gid}</code>",
            reply_markup=panel(), disable_web_page_preview=True
        )
    except Exception:
        log.exception("Giveaway creation failed")
        await message.answer("❌ Tanlov yaratilmadi. Kanal ID, bot admin huquqlari va post yuborish ruxsatini tekshiring.")
    finally:
        await state.clear()


@dp.message(Registration.contact)
async def receive_contact(message: Message, state: FSMContext):
    contact = message.contact
    if not contact:
        await message.answer("Iltimos, pastdagi tugma orqali telefon raqamingizni yuboring.")
        return
    if contact.user_id != message.from_user.id:
        await message.answer("❌ Faqat o‘zingizga tegishli telefon raqamini yuborishingiz mumkin.")
        return
    data = await state.get_data()
    gid = data.get("giveaway_id")
    if not gid:
        await state.clear()
        await message.answer("Ro‘yxatdan o‘tish sessiyasi topilmadi. /start buyrug‘ini bosing.", reply_markup=ReplyKeyboardRemove())
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            current = await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1 FOR UPDATE", gid)
            if not current or current["status"] != "active" or current["ends_at"] <= datetime.now(timezone.utc):
                await state.clear()
                await message.answer("⏳ Bu tanlov yakunlangan.", reply_markup=ReplyKeyboardRemove())
                return
            await conn.execute("""
                INSERT INTO participants(giveaway_id,user_id,username,first_name,phone_number)
                VALUES($1,$2,$3,$4,$5)
                ON CONFLICT(giveaway_id,user_id) DO UPDATE SET phone_number=COALESCE(participants.phone_number,EXCLUDED.phone_number)
            """, gid, message.from_user.id, message.from_user.username, message.from_user.first_name or "Telegram foydalanuvchisi", contact.phone_number)
    await state.clear()
    await message.answer("✅ Siz tanlovda muvaffaqiyatli ro‘yxatdan o‘tdingiz! Agar g‘olib bo‘lsangiz, adminlarimiz siz bilan bog‘lanishadi.", reply_markup=ReplyKeyboardRemove())


async def list_active(message: Message):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT g.id,g.title,g.ends_at,g.winners_count,g.status,g.result_posted_at,
                   COUNT(p.id)::INT AS total
            FROM giveaways g LEFT JOIN participants p ON p.giveaway_id=g.id
            GROUP BY g.id ORDER BY g.created_at DESC LIMIT 25
        """)
    if not rows:
        await message.answer("Tanlovlar hali mavjud emas.")
        return
    await message.answer("📊 <b>Tanlovlar ro‘yxati</b>\nKerakli tanlovni tanlang:")
    for row in rows:
        text = (
            f"<b>#{row['id']} — {html.escape(row['title'])}</b>\n"
            f"📌 Holat: {row['status']}\n👥 Ishtirokchilar: {row['total']} · 🏆 G‘oliblar: {row['winners_count']}\n"
            f"⏳ {remaining(row['ends_at'])}"
        )
        buttons = []
        if row["status"] == "active":
            if row["ends_at"] <= datetime.now(timezone.utc):
                buttons.append([InlineKeyboardButton(text="🎲 G‘oliblarni aniqlash", callback_data=f"draw:{row['id']}")])
            else:
                text += "\nQur'a tanlov muddati tugagach ochiladi."
        elif row["status"] == "completed":
            if row["result_posted_at"]:
                text += "\n✅ Natija kanalga yuborilgan."
            else:
                buttons.append([InlineKeyboardButton(text="📋 G‘oliblar ro‘yxatini ko‘rish", callback_data=f"draw:{row['id']}")])
                buttons.append([InlineKeyboardButton(text="📢 Kanalga yuborish", callback_data=f"publish:{row['id']}")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        await message.answer(text, reply_markup=keyboard)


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
        rows = await conn.fetch("SELECT user_id,username,first_name,phone_number,joined_at FROM participants WHERE giveaway_id=$1 ORDER BY joined_at", gid)
    if not giveaway:
        await message.answer("Tanlov topilmadi.")
        return
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["telegram_id", "username", "first_name", "phone_number", "joined_at_utc"])
    for row in rows:
        writer.writerow([row["user_id"], row["username"] or "", row["first_name"], row["phone_number"] or "", row["joined_at"].astimezone(timezone.utc).isoformat()])
    file = BufferedInputFile(output.getvalue().encode("utf-8-sig"), filename=f"giveaway_{gid}_participants.csv")
    await message.answer_document(file, caption=f"📋 {html.escape(giveaway['title'])}\nIshtirokchilar: {len(rows)}")


async def draw_giveaway(message: Message, gid: int):
    async with pool.acquire() as conn:
        async with conn.transaction():
            giveaway = await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1 FOR UPDATE", gid)
            if not giveaway:
                await message.answer("Tanlov topilmadi.")
                return
            if giveaway["status"] == "completed":
                winners = await conn.fetch("SELECT place,user_id,username,first_name,prize FROM giveaway_winners WHERE giveaway_id=$1 ORDER BY place", gid)
                await show_winner_preview(message, giveaway, winners)
                return
            if giveaway["status"] != "active":
                await message.answer("Tanlov faol emas yoki qur'a jarayonida.")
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

    chosen = random.SystemRandom().sample(eligible, min(giveaway["winners_count"], len(eligible))) if eligible else []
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

    winners = []
    if chosen:
        async with pool.acquire() as conn:
            winners = await conn.fetch("SELECT place,user_id,username,first_name,prize FROM giveaway_winners WHERE giveaway_id=$1 ORDER BY place", gid)
    await show_winner_preview(message, giveaway, winners, total=len(participants), eligible_count=len(eligible))


async def show_winner_preview(message: Message, giveaway, winners, total=None, eligible_count=None):
    gid = giveaway["id"]
    posted = giveaway["result_posted_at"]
    if not winners:
        text = (
            f"⚠️ <b>{html.escape(giveaway['title'])}</b>\n\n"
            "Qayta tekshiruvdan so‘ng kanalga obunasi tasdiqlangan ishtirokchi topilmadi. "
            "Shu sababli g‘olib aniqlanmadi.\n\n"
            "Quyidagi tugma orqali ushbu holat haqidagi xabarni kanalga yuborishingiz mumkin."
        )
    else:
        lines = [
            f"🎉 <b>{html.escape(giveaway['title'])} — G‘OLIBLAR!</b>",
            f"👥 Ro‘yxat: {total if total is not None else '—'} · ✅ Obunasi tasdiqlandi: {eligible_count if eligible_count is not None else '—'}",
            ""
        ]
        medals = ["🥇", "🥈", "🥉"]
        for row in winners:
            place = row["place"]
            name = html.escape(row["first_name"])
            username = f" (@{html.escape(row['username'])})" if row["username"] else ""
            medal = medals[place - 1] if place <= len(medals) else "🎁"
            lines.append(f"{medal} <b>{place}-o‘rin:</b> {name}{username}\n🎁 {html.escape(row['prize'])}")
        lines.extend(["", "🥳 Barcha g‘oliblarni chin qalbdan tabriklaymiz!", "", "📩 Sovrinni olish uchun admin bilan bog‘laning: @asomiddinmeliboyev"])
        text = "\n".join(lines)

    if posted:
        await message.answer("ℹ️ Bu tanlov natijalari kanalga avval yuborilgan.\n\n" + text)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Kanalga yuborish", callback_data=f"publish:{gid}")]
    ])
    await message.answer("📋 <b>G‘oliblar ro‘yxati tayyor. Tekshirib chiqing:</b>\n\n" + text, reply_markup=keyboard)


async def publish_giveaway(message: Message, gid: int):
    async with pool.acquire() as conn:
        giveaway = await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1", gid)
        winners = await conn.fetch("SELECT place,username,first_name,prize FROM giveaway_winners WHERE giveaway_id=$1 ORDER BY place", gid)
    if not giveaway or giveaway["status"] != "completed":
        await message.answer("Bu tanlov uchun g‘oliblar hali aniqlanmagan.")
        return
    if giveaway["result_posted_at"]:
        await message.answer("ℹ️ Natijalar kanalga avval yuborilgan.")
        return

    if not winners:
        result = (
            f"⚠️ <b>{html.escape(giveaway['title'])} — TANLOV YAKUNLANDI</b>\n\n"
            "Qayta tekshiruvdan so‘ng kanalga obunasi tasdiqlangan ishtirokchi topilmadi. "
            "Shu sababli ushbu tanlovda g‘olib aniqlanmadi.\n\n"
            "📩 Savollar bo‘yicha admin: @asomiddinmeliboyev"
        )
    else:
        lines = [f"🎉 <b>{html.escape(giveaway['title'])} — G‘OLIBLAR!</b>", "", "🏆 <b>Tanlov g‘oliblari:</b>", ""]
        medals = ["🥇", "🥈", "🥉"]
        for row in winners:
            place = row["place"]
            name = html.escape(row["first_name"])
            username = f" (@{html.escape(row['username'])})" if row["username"] else ""
            medal = medals[place - 1] if place <= len(medals) else "🎁"
            lines.append(f"{medal} <b>{place}-o‘rin:</b> {name}{username}\n🎁 Sovrin: <b>{html.escape(row['prize'])}</b>")
        lines.extend([
            "",
            "━━━━━━━━━━━━━━━━━━",
            "🥳 <b>Barcha g‘oliblarni chin qalbdan tabriklaymiz!</b>",
            "Ishtirok etgan barchaga katta rahmat! Keyingi tanlovlarda ham faol bo‘ling. 🍀",
            "",
            "📩 <b>Sovrinni olish uchun admin bilan bog‘laning:</b> @asomiddinmeliboyev"
        ])
        result = "\n".join(lines)

    try:
        post = await bot.send_message(giveaway["channel_id"], result)
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE giveaways SET result_post_message_id=$1,result_posted_at=NOW() WHERE id=$2 AND result_posted_at IS NULL",
                post.message_id, gid
            )
    except TelegramAPIError:
        log.exception("Could not publish draw result for giveaway %s", gid)
        await message.answer("❌ Kanalga yuborib bo‘lmadi. Botning kanal admin huquqini va post yuborish ruxsatini tekshiring.")
        return
    await message.answer("✅ Natijalar sizning tasdiqingiz bilan kanalga muvaffaqiyatli joylandi! 🎉")


@dp.message(Command("draw"))
async def draw_command(message: Message, command: CommandObject):
    if not admin(message.from_user.id):
        return
    try:
        gid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Foydalanish: /draw 12")
        return
    await draw_giveaway(message, gid)


@dp.callback_query(F.data.startswith("draw:"))
async def draw_button(callback: CallbackQuery):
    if not admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    try:
        gid = int(callback.data.split(":")[1])
        await callback.answer("Qur'a bajarilmoqda...")
        await draw_giveaway(callback.message, gid)
    except (ValueError, IndexError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)


@dp.callback_query(F.data.startswith("publish:"))
async def publish_button(callback: CallbackQuery):
    if not admin(callback.from_user.id):
        await callback.answer("Ruxsat yo‘q", show_alert=True)
        return
    try:
        gid = int(callback.data.split(":")[1])
        await callback.answer("Kanalga yuborilmoqda...")
        await publish_giveaway(callback.message, gid)
    except (ValueError, IndexError):
        await callback.answer("Noto‘g‘ri so‘rov.", show_alert=True)


@dp.message(Command("publish"))
async def publish_command(message: Message, command: CommandObject):
    if not admin(message.from_user.id):
        return
    try:
        gid = int((command.args or "").strip())
    except ValueError:
        await message.answer("Foydalanish: /publish 12")
        return
    await publish_giveaway(message, gid)


async def expiry_notifier():
    while True:
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch("""
                    UPDATE giveaways SET expiry_notified_at=NOW()
                    WHERE id IN (
                        SELECT id FROM giveaways
                        WHERE status='active' AND ends_at<=NOW() AND expiry_notified_at IS NULL
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING id,title
                """)
            for row in rows:
                for admin_id in ADMIN_IDS:
                    try:
                        await bot.send_message(
                            admin_id,
                            f"⏰ <b>Tanlov muddati tugadi!</b>\n{html.escape(row['title'])} · ID: <code>{row['id']}</code>\n"
                            f"Qur'ani boshlash: <code>/draw {row['id']}</code>"
                        )
                    except TelegramAPIError:
                        log.warning("Could not notify admin %s about giveaway %s", admin_id, row["id"])
        except Exception:
            log.exception("Expiry notification loop failed")
        await asyncio.sleep(30)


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
        await message.answer("<b>Buyruqlar</b>\n/admin — panel\n/new — tanlov yaratish\n/active — faol tanlovlar\n/participants ID — CSV\n/draw ID — random qur'a\n/publish ID — natijani qayta yuborish\n/cancel ID — bekor qilish")
    else:
        await message.answer("Tanlovda qatnashish uchun kanal postidagi tugmani bosing.")


async def health_check(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "service": "giveawaybot"})


async def start_http_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)

    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    log.info("HTTP health server listening on 0.0.0.0:%s", port)
    return runner


async def main():
    global bot_username
    await init_db()
    me = await bot.get_me()
    bot_username = me.username or ""
    if not bot_username:
        raise RuntimeError("Bot username topilmadi.")

    http_runner = await start_http_server()
    notifier_task = asyncio.create_task(expiry_notifier())
    log.info("Bot ishga tushdi: @%s", bot_username)

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        notifier_task.cancel()
        try:
            await notifier_task
        except asyncio.CancelledError:
            pass
        await http_runner.cleanup()
        if pool:
            await pool.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
