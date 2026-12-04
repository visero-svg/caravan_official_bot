import asyncio
import json
import logging
import os
import re
from datetime import date, timedelta
from urllib.parse import quote_plus

import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
    BotCommand,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    ForceReply,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from dotenv import load_dotenv

# ====================== ЛОГИРОВАНИЕ ======================
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ====================== CONFIG ======================
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("❌ BOT_TOKEN не найден в переменных окружения / .env")

WEB_APP_URL = os.getenv(
    "WEB_APP_URL",
    "https://visero-svg.github.io/caravan_hikes_bot/Caravan_Hikes.html",
)

try:
    ALLOWED_USER_IDS = {
        int(uid) for uid in os.getenv("ALLOWED_USER_IDS", "").split(",") if uid.strip()
    }
except ValueError:
    logger.error("❌ Ошибка парсинга ALLOWED_USER_IDS")
    ALLOWED_USER_IDS = set()

CHANNELS = [ch.strip() for ch in os.getenv("CHANNELS", "").split(",") if ch.strip()]

FORBIDDEN_USER_IDS = {int(uid) for uid in os.getenv("FORBIDDEN_USER_IDS", "").split(",") if uid.strip()}

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

# ====================== STATES ======================
class HikePublishState(StatesGroup):
    waiting_for_photos = State()

# ====================== HELPERS ======================
def escape_html(text: str) -> str:
    """Экранирование только «сырого» пользовательского текста (без HTML-тегов)."""
    if not text:
        return ""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )

def create_google_calendar_link(
    title: str, start_date: str, n_days: int, description: str = ""
) -> str:
    try:
        start = date.today()
        if start_date and str(start_date).strip():
            try:
                start = date.fromisoformat(str(start_date).strip())
            except ValueError:
                logger.warning(f"⚠️ Неверная дата: {start_date}, берём сегодня")

        try:
            n_days = max(1, int(n_days) if str(n_days).strip() else 1)
        except ValueError:
            n_days = 1

        end = start + timedelta(days=n_days)
        start_str = start.strftime("%Y%m%d")
        end_str = end.strftime("%Y%m%d")

        clean_title = (title or "Поход").split("\n")[0][:100]
        event_title = f"Поход: {clean_title}"

        link = (
            "https://www.google.com/calendar/render?action=TEMPLATE"
            f"&text={quote_plus(event_title)}"
            f"&dates={start_str}/{end_str}"
        )
        return link
    except Exception as e:
        logger.error(f"❌ Ошибка ссылки календаря: {e}", exc_info=True)
        return "https://calendar.google.com"

# ====================== КОМАНДЫ ======================
BOT_COMMANDS = [
    BotCommand(command="start", description="Запустить бота"),
    BotCommand(command="form", description="Открыть форму создания похода"),
    BotCommand(command="testpublish", description="Проверить права публикации"),
    BotCommand(command="weather", description="Прогноз погоды"),
]

async def on_startup():
    try:
        await bot.set_my_commands(BOT_COMMANDS)
        logger.info("✅ Команды установлены")
    except Exception as e:
        logger.error(f"❌ Ошибка set_my_commands: {e}")

# ====================== /start /form ======================
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Я бот для публикации походов.\n\n"
        "Нажми кнопку ниже или используй /form",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Открыть форму 🚀",
                        web_app=WebAppInfo(url=WEB_APP_URL),
                    )
                ]
            ]
        ),
    )

@dp.message(Command("form"))
async def cmd_form(message: types.Message, state: FSMContext):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.")
        return
    await state.clear()
    await message.answer(
        "Нажмите кнопку ниже для открытия формы.",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[
                [
                    KeyboardButton(
                        text="Открыть форму 🚀",
                        web_app=WebAppInfo(url=WEB_APP_URL),
                    )
                ]
            ],
            resize_keyboard=True,
        ),
    )

# ====================== ПОГОДА ======================
WEATHER_CODES = {
    0: "Ясно ☀",
    1: "Преимущественно ясно 🌤",
    2: "Переменная облачность ⛅",
    3: "Пасмурно ☁",
    45: "Туман 🌫",
    48: "Иней 🌫",
    51: "Лёгкая морось 🌦",
    53: "Морось 🌧",
    55: "Сильная морось 🌧",
    61: "Небольшой дождь 🌦",
    63: "Дождь 🌧",
    65: "Сильный дождь 🌧",
    71: "Небольшой снег ❄",
    73: "Снег ❄",
    75: "Сильный снег ❄",
    95: "Гроза ⛈",
    96: "Гроза с градом ⛈",
    99: "Гроза с сильным градом ⛈",
}

LOCATION_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Отправить местоположение 📍", request_location=True)]
    ],
    resize_keyboard=True,
    one_time_keyboard=True,
)

@dp.message(Command("weather"))
async def cmd_weather(message: types.Message):
    await message.answer(
        "Отправьте ваше местоположение, чтобы получить прогноз погоды на 5 дней.",
        reply_markup=LOCATION_KEYBOARD,
    )

@dp.message(F.location)
async def handle_location(message: types.Message):
    lat = message.location.latitude
    lon = message.location.longitude

    async with aiohttp.ClientSession() as session:
        url = (
            f"https://api.open-meteo.com/v1/forecast?"
            f"latitude={lat}&longitude={lon}"
            f"&current=temperature_2m,apparent_temperature,weather_code,cloud_cover,precipitation,wind_speed_10m"
            f"&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,cloud_cover_mean"
            f"&timezone=auto"
        )
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status != 200:
                    await message.answer("❌ Не удалось получить данные о погоде.")
                    return
                data = await resp.json()
        except Exception as e:
            logger.error(f"Ошибка погоды: {e}")
            await message.answer("❌ Ошибка подключения к сервису погоды.")
            return

    current = data["current"]
    description = WEATHER_CODES.get(current["weather_code"], "Неизвестно")

    weather_text = (
        f"🌍 <b>Погода сейчас:</b>\n\n"
        f"🌡 Температура: {current['temperature_2m']}°C "
        f"(ощущается как {current['apparent_temperature']}°C)\n"
        f"📝 Описание: {description}\n"
        f"☁ Облачность: {current['cloud_cover']}%\n"
        f"🌧 Осадки: {current['precipitation']} мм/ч\n"
        f"💨 Ветер: {current['wind_speed_10m']} м/с\n\n"
        f"📅 <b>Прогноз на 5 дней:</b>\n\n"
    )

    daily = data["daily"]
    for i in range(min(5, len(daily["time"]))):
        desc = WEATHER_CODES.get(daily["weather_code"][i], "Неизвестно")
        weather_text += (
            f"📅 <b>{daily['time'][i]}</b>:\n"
            f" 🌤 {desc}\n"
            f" 🌡 Днём: {daily['temperature_2m_max'][i]}°C | "
            f"Ночью: {daily['temperature_2m_min'][i]}°C\n"
            f" ☁ Облачность: {daily['cloud_cover_mean'][i]}%\n"
            f" 💧 Осадки: {daily['precipitation_sum'][i]} мм "
            f"(вероятность {daily['precipitation_probability_max'][i]}%)\n\n"
        )

    await message.answer(weather_text, reply_markup=ReplyKeyboardRemove())

# ====================== /testpublish ======================
@dp.message(Command("testpublish"))
async def cmd_testpublish(message: types.Message):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.")
        return

    await message.answer("🔍 Проверяю права публикации в каналах...")
    bot_me = await bot.get_me()
    results = []

    for ch in CHANNELS:
        report = f"📢 <b>Канал</b>: <code>{ch}</code>\n"
        try:
            chat = await bot.get_chat(ch)
            report += f"✅ Чат: {chat.title or chat.username or '—'}\n"

            member = await bot.get_chat_member(chat.id, bot_me.id)
            if member.status == "administrator":
                report += "✅ Бот — администратор\n"
                can_post = getattr(member, "can_post_messages", False)
                can_media = getattr(member, "can_send_media_messages", True)
                can_delete = getattr(member, "can_delete_messages", False)

                report += f" • Публиковать: {'✅' if can_post else '❌'}\n"
                report += f" • Медиа: {'✅' if can_media else '❌'}\n"
                report += f" • Удалять: {'✅' if can_delete else '⚠️'}\n"

                if can_post:
                    test_msg = await bot.send_message(chat.id, "🧪 Тест прав бота")
                    await test_msg.delete()
                    report += "✅ Тест отправка+удаление — ОК!\n"
            else:
                report += f"❌ Статус: {member.status} (не админ)\n"
        except Exception as e:
            err = str(e).lower()
            if "not found" in err or "forbidden" in err:
                report += "❌ Бот не добавлен в канал или неверный ID/username\n"
            else:
                report += f"❌ Ошибка API: {str(e)[:120]}\n"

        results.append(report)
        await asyncio.sleep(0.2)

    await message.answer("📋 <b>Проверка завершена</b>\n\n" + "\n".join(results))

# ====================== ПУБЛИКАЦИЯ ======================

def truncate_html(text: str, max_len: int = 900) -> str:
    """
    Обрезает текст, не ломая HTML-теги.
    Если после обрезки теги не сбалансированы — отрезает до последнего
    полного закрывающего тега.
    """
    if len(text) <= max_len:
        return text

    cut = text[:max_len]

    # Убираем незакрытый хвост вида <a href="... или <b
    cut = re.sub(r"<[^>]*$", "", cut)

    # Подсчёт открытых/закрытых простых тегов, которые мы используем
    for tag in ("a", "b", "i", "u", "s", "code", "pre"):
        opens = len(re.findall(rf"<{tag}(?:\s[^>]*)?>", cut, flags=re.I))
        closes = len(re.findall(rf"</{tag}>", cut, flags=re.I))
        # Добавляем недостающие закрывающие теги в конец
        if opens > closes:
            cut += ("</" + tag + ">") * (opens - closes)

    return cut.rstrip() + "…"

async def send_post(chat_id: str, text: str, photo_id: str | None = None):
    try:
        target = str(chat_id).strip()
        if not photo_id:
            await bot.send_message(
                chat_id=target,
                text=text,
                disable_web_page_preview=True,
            )
        else:
            caption = text if len(text) <= 1024 else truncate_html(text, 1000)
            await bot.send_photo(
                chat_id=target,
                photo=photo_id,
                caption=caption,
            )
        logger.info(f"✅ Отправлено в {target}")
    except Exception as e:
        logger.error(f"❌ Ошибка отправки в {chat_id}: {e}", exc_info=True)

@dp.message(F.web_app_data)
async def handle_web_app(message: types.Message, state: FSMContext):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.")
        return

    try:
        payload = json.loads(message.web_app_data.data)
    except (Exception, ValueError):
        await message.answer("❌ Ошибка данных формы.")
        return

    # HTML из формы — не экранируем целиком
    raw_text = (payload.get("text") or "").strip()
    if not raw_text:
        await message.answer("❌ Текст пустой.")
        return

    # Безопасная обрезка (не режет теги посередине)
    raw_text = truncate_html(raw_text, max_len=700)

    # Заголовок для календаря без HTML
    first_line = re.sub(r"<[^>]+>", "", raw_text.split("\n")[0])[:50].strip() or "Поход"

    calendar_link = create_google_calendar_link(
        title=first_line,
        start_date=payload.get("startDate"),
        n_days=payload.get("nDays", 1),
        description=re.sub(r"<[^>]+>", "", raw_text)[:200],
    )

    # href в кавычках, теги закрыты
    footer = (
        '\n\n<a href="https://t.me/KARAVAN_Velo">Официальный чат велоклуба "Караван"</a>'
        "\n#veloclubcaravan"
    )
    cal_button = f'\n\n<a href="{calendar_link}">📅 Добавить в Google Calendar</a>'

    post_html = raw_text + footer + cal_button

    await state.update_data(saved_post_html=post_html)

    preview = (
        "📝 <b>Макет вашего поста:</b>\n"
        "=========================\n\n"
        f"{post_html}\n\n"
        "=========================\n"
        "▲ <b>ПРАВИЛА ПУБЛИКАЦИИ:</b> ▲\n"
        "1. Нажмите на текст выше → <b>«Ответить» (Reply)</b>.\n"
        "2. Прикрепите <b>одно фото</b> или отправьте любой текст — без фото."
    )

    try:
        await message.answer(
            preview,
            reply_markup=ForceReply(selective=True),
            disable_web_page_preview=True,
        )
    except Exception as e:
        # Если HTML из формы всё ещё битый — шлём как обычный текст
        logger.error(f"HTML parse error: {e}")
        plain = re.sub(r"<[^>]+>", "", post_html)
        await message.answer(
            "📝 Макет (без оформления — в форме битый HTML):\n"
            "=========================\n\n"
            f"{plain}\n\n"
            "=========================\n"
            "Ответьте на это сообщение с фото или текстом для публикации.",
            reply_markup=ForceReply(selective=True),
            parse_mode=None,
            disable_web_page_preview=True,
        )
        await state.update_data(saved_post_html=plain)

    await state.set_state(HikePublishState.waiting_for_photos)

@dp.message(HikePublishState.waiting_for_photos)
async def handle_publish(message: types.Message, state: FSMContext):
    if not message.reply_to_message:
        await message.answer(
            "⚠️ Ответьте <b>«Ответить»</b> на сообщение с макетом поста."
        )
        return

    data = await state.get_data()
    post_html = data.get("saved_post_html")
    if not post_html:
        await message.answer("❌ Макет не найден. Откройте форму заново (/form).")
        await state.clear()
        return

    photo_id = message.photo[-1].file_id if message.photo else None

    success = 0
    for channel_id in CHANNELS:
        await send_post(channel_id, post_html, photo_id)
        success += 1
        await asyncio.sleep(0.3)

    await message.answer(
        f"🚀 Опубликовано в {success} канал(ах)!",
        reply_markup=ReplyKeyboardRemove(),
    )
    await state.clear()

# ====================== УДАЛЕНИЕ СООБЩЕНИЙ ======================
@dp.message()
async def auto_delete_forbidden_messages(message: types.Message):
    if not message.from_user:
        return

    # Не удаляем сообщения, в которых есть фото
    if message.photo:
        return

    if message.from_user.id in FORBIDDEN_USER_IDS:
        try:
            await message.delete()
        except Exception:
            pass

# ====================== ЗАПУСК ======================
async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("🗑️ Webhook сброшен, pending updates очищены")

    await on_startup()

    logger.info("🚀 Бот запущен (Long Polling)")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        logger.info("🛑 Сессия закрыта")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("🛑 Остановлено пользователем")


