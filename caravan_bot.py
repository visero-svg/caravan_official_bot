import asyncio
import json
import logging
import os
from datetime import date, timedelta
from typing import Optional
from urllib.parse import quote_plus

import aiohttp
from aiohttp import web

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)


# ====================== ЛОГИРОВАНИЕ ======================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


# ====================== CONFIG ======================
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("❌ Критическая ошибка: переменная окружения BOT_TOKEN не найдена!")

WEB_APP_URL = os.getenv(
    "WEB_APP_URL",
    "https://visero-svg.github.io/caravan_official_bot/Caravan_Hikes.html",
)

# Пример: https://caravan-hikes-bot.onrender.com  (без слэша в конце)
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_URL", "").rstrip("/")
WEBHOOK_PATH = "/webhook"

try:
    ALLOWED_USER_IDS = {
        int(uid.strip())
        for uid in os.getenv("ALLOWED_USER_IDS", "").split(",")
        if uid.strip()
    }
except ValueError:
    logger.error("❌ Ошибка парсинга ALLOWED_USER_IDS. Используйте числа через запятую.")
    ALLOWED_USER_IDS = set()

CHANNELS = [
    ch.strip()
    for ch in os.getenv("CHANNELS", "").split(",")
    if ch.strip()
]

if not ALLOWED_USER_IDS:
    logger.warning("⚠️ ALLOWED_USER_IDS пуст — доступ будет закрыт для всех.")
if not CHANNELS:
    logger.warning("⚠️ CHANNELS пуст — публикация никуда не пойдёт.")


# ====================== ИНИЦИАЛИЗАЦИЯ ======================
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ====================== STATES ======================
class HikePublishState(StatesGroup):
    waiting_for_photos = State()


# ====================== HELPERS ======================
def create_google_calendar_link(
    title: str,
    start_date: str,
    n_days: int,
    description: str = "",
) -> str:
    try:
        start = date.today()
        if start_date and str(start_date).strip():
            try:
                start = date.fromisoformat(str(start_date).strip())
            except ValueError:
                logger.warning(f"⚠️ Неверный формат даты: {start_date}, используем сегодня")

        try:
            n_days = max(1, int(n_days) if str(n_days).strip() else 1)
        except (ValueError, TypeError):
            n_days = 1

        end = start + timedelta(days=n_days)
        start_str = start.strftime("%Y%m%d")
        end_str = end.strftime("%Y%m%d")

        # Убираем HTML-теги из названия для календаря
        clean_title = title
        for tag in ("<b>", "</b>", "<i>", "</i>", "<u>", "</u>"):
            clean_title = clean_title.replace(tag, "")
        clean_title = clean_title.split("\n")[0][:100].strip() or "Поход"
        event_title = f"Поход: {clean_title}"

        link = (
            f"https://www.google.com/calendar/render?action=TEMPLATE"
            f"&text={quote_plus(event_title)}"
            f"&dates={start_str}/{end_str}"
        )
        if description:
            # Для details тоже лучше без HTML
            plain_desc = description
            for tag in ("<b>", "</b>", "<i>", "</i>", "<u>", "</u>"):
                plain_desc = plain_desc.replace(tag, "")
            # Упрощаем ссылки: оставляем только текст
            import re
            plain_desc = re.sub(r'<a\s+href=["\'][^"\']*["\'][^>]*>(.*?)</a>', r'\1', plain_desc, flags=re.I)
            link += f"&details={quote_plus(plain_desc[:500])}"

        return link
    except Exception as e:
        logger.error(f"❌ Ошибка генерации ссылки календаря: {e}", exp_info=True)
        return "https://calendar.google.com"


# ====================== КОМАНДЫ ======================
BOT_COMMANDS = [
    BotCommand(command="start", description="Запустить бота"),
    BotCommand(command="form", description="Открыть форму создания похода"),
    BotCommand(command="testpublish", description="Проверить права публикации"),
    BotCommand(command="weather", description="Прогноз погоды"),
]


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
    keyboard=[[KeyboardButton(text="Отправить местоположение 📍", request_location=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


# ====================== ХЭНДЛЕРЫ ======================

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Я бот для публикации походов.\n\n"
        "Нажми кнопку ниже или используй /form",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(
                    text="Открыть форму 🚀",
                    web_app=WebAppInfo(url=WEB_APP_URL),
                )
            ]]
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
            keyboard=[[
                KeyboardButton(
                    text="Открыть форму 🚀",
                    web_app=WebAppInfo(url=WEB_APP_URL),
                )
            ]],
            resize_keyboard=True,
        ),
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
            f"&current=temperature_2m,apparent_temperature,weather_code,"
            f"cloud_cover,precipitation,wind_speed_10m"
            f"&daily=weather_code,temperature_2m_max,temperature_2m_min,"
            f"precipitation_sum,precipitation_probability_max,cloud_cover_mean"
            f"&timezone=auto"
        )
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    await message.answer("❌ Не удалось получить данные о погоде.")
                    return
                data = await resp.json()
        except Exception as e:
            logger.error(f"Ошибка запроса погоды: {e}")
            await message.answer("❌ Произошла ошибка при подключении к сервису погоды.")
            return

    current = data["current"]
    temp = current["temperature_2m"]
    feels_like = current["apparent_temperature"]
    description = WEATHER_CODES.get(current["weather_code"], "Неизвестно")
    cloud_cover = current["cloud_cover"]
    precipitation = current["precipitation"]
    wind = current["wind_speed_10m"]

    weather_text = (
        f"🌍 <b>Погода по вашим координатам сейчас:</b>\n\n"
        f"🌡 Температура: {temp}°C (ощущается как {feels_like}°C)\n"
        f"📝 Описание: {description}\n"
        f"☁ Облачность: {cloud_cover}%\n"
        f"🌧 Осадки: {precipitation} мм/ч\n"
        f"💨 Ветер: {wind} м/с\n\n"
        f"📅 <b>Прогноз на 5 дней:</b>\n\n"
    )

    daily = data["daily"]
    for i in range(min(5, len(daily["time"]))):
        day_date = daily["time"][i]
        day_temp = daily["temperature_2m_max"][i]
        night_temp = daily["temperature_2m_min"][i]
        code = daily["weather_code"][i]
        desc = WEATHER_CODES.get(code, "Неизвестно")
        precip_sum = daily["precipitation_sum"][i]
        precip_prob = daily["precipitation_probability_max"][i]
        cloud_mean = daily["cloud_cover_mean"][i]

        weather_text += (
            f"📅 <b>{day_date}</b>:\n"
            f" 🌤 {desc}\n"
            f" 🌡 Днём: {day_temp}°C | Ночью: {night_temp}°C\n"
            f" ☁ Облачность: {cloud_mean}%\n"
            f" 💧 Осадки: {precip_sum} мм (вероятность {precip_prob}%)\n\n"
        )

    await message.answer(
        weather_text,
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(Command("testpublish"))
async def cmd_testpublish(message: types.Message):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.")
        return

    if not CHANNELS:
        await message.answer("⚠️ Список каналов пуст (CHANNELS).")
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
                    test_msg = await bot.send_message(
                        chat.id,
                        "🧪 Тест прав бота",
                        parse_mode="HTML",
                    )
                    await test_msg.delete()
                    report += "✅ Тест отправка + удаление — ОК!\n"
            else:
                report += f"❌ Статус: {member.status} (не админ)\n"
        except Exception as e:
            err = str(e).lower()
            if "not found" in err or "forbidden" in err:
                report += "❌ Бот не добавлен в канал или указан неверный ID/username\n"
            else:
                report += f"❌ Ошибка API: {str(e)[:120]}\n"

        results.append(report)
        await asyncio.sleep(0.25)

    final_report = "\n".join(results)
    await message.answer(
        f"📋 <b>Проверка завершена</b>\n\n{final_report}",
        parse_mode="HTML",
    )


# ====================== ПУБЛИКАЦИЯ ======================

async def send_post(
    chat_id: str,
    text: str,
    photo_file_id: Optional[str] = None,
) -> bool:
    """Отправляет пост в канал. Возвращает True при успехе."""
    try:
        if photo_file_id:
            await bot.send_photo(
                chat_id=chat_id,
                photo=photo_file_id,
                caption=text,
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        return True
    except Exception as e:
        logger.error(f"❌ Ошибка отправки в {chat_id}: {e}")
        return False


@dp.message(F.web_app_data)
async def handle_web_app(message: types.Message, state: FSMContext):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.")
        return

    try:
        payload = json.loads(message.web_app_data.data)
    except (json.JSONDecodeError, TypeError, ValueError):
        await message.answer("❌ Ошибка данных формы.")
        return

    raw_text = (payload.get("text") or "").strip()
    if not raw_text:
        await message.answer("❌ Текст пустой.")
        return

    # Ограничиваем длину под лимит подписи Telegram (~1024 символа с HTML)
    if len(raw_text) > 900:
        raw_text = raw_text[:897] + "..."

    # ВАЖНО:
    # Текст из Web App уже содержит HTML (<b>, <a href="..."> и т.д.).
    # Его НЕЛЬЗЯ пропускать через escape_html — иначе форматирование слетит.
    post_body = raw_text

    calendar_title = raw_text.split("\n")[0][:80]
    calendar_link = create_google_calendar_link(
        title=calendar_title,
        start_date=payload.get("startDate"),
        n_days=payload.get("nDays", 1),
        description=raw_text,
    )

    footer = (
        '\n\n<a href="https://t.me/KARAVAN_Velo">Официальный чат велоклуба "Караван"</a>'
        "\n#veloclubcaravan"
    )
    cal_button = f'\n\n<a href="{calendar_link}">📅 Добавить в Google Calendar</a>'

    post_html = post_body + footer + cal_button

    # Сохраняем готовый HTML-пост в FSM
    await state.update_data(post_html=post_html)
    await state.set_state(HikePublishState.waiting_for_photos)

    await message.answer(
        f"📝 <b>Макет вашего поста:</b>\n"
        f"=========================\n\n"
        f"{post_html}\n\n"
        f"=========================\n"
        f"▲ <b>КАК ОПУБЛИКОВАТЬ:</b> ▲\n"
        f"1. Прикрепите <b>одно фото</b> (ответом на это сообщение)\n"
        f"   или отправьте любой текст — пост уйдёт без фото.\n"
        f"2. Можно просто написать «ок» или «публикуем».",
        reply_markup=ForceReply(selective=True),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@dp.message(HikePublishState.waiting_for_photos)
async def handle_publish(message: types.Message, state: FSMContext):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.")
        await state.clear()
        return

    data = await state.get_data()
    post_html = data.get("post_html")

    if not post_html:
        await message.answer(
            "❌ Данные поста потеряны. Откройте форму заново через /form"
        )
        await state.clear()
        return

    photo_file_id = None
    if message.photo:
        photo_file_id = message.photo[-1].file_id

    if not CHANNELS:
        await message.answer("⚠️ Список каналов пуст. Публикация невозможна.")
        await state.clear()
        return

    success_count = 0
    fail_count = 0

    for channel_id in CHANNELS:
        ok = await send_post(channel_id, post_html, photo_file_id)
        if ok:
            success_count += 1
        else:
            fail_count += 1
        await asyncio.sleep(0.15)

    status = f"🚀 Успешно опубликовано в {success_count} канал(ах)!"
    if fail_count:
        status += f"\n⚠️ Ошибок: {fail_count}"

    await message.answer(status, reply_markup=ReplyKeyboardRemove())
    await state.clear()


# ====================== STARTUP / SHUTDOWN ======================

async def on_startup(app: web.Application = None):
    """Выполняется один раз при старте приложения"""
    try:
        await bot.set_my_commands(BOT_COMMANDS)
        logger.info("✅ Команды бота установлены")
    except Exception as e:
        logger.error(f"❌ Не удалось установить команды: {e}")

    if WEBHOOK_BASE_URL:
        webhook_url = f"{WEBHOOK_BASE_URL}{WEBHOOK_PATH}"
        try:
            await bot.set_webhook(
                url=webhook_url,
                drop_pending_updates=True,
            )
            logger.info(f"✅ Webhook установлен: {webhook_url}")
        except Exception as e:
            logger.error(f"❌ Ошибка установки webhook: {e}")
    else:
        logger.warning(
            "⚠️ WEBHOOK_URL не задан. "
            "Установите переменную окружения WEBHOOK_URL "
            "(например https://your-app.onrender.com)"
        )

    logger.info("🤖 Бот успешно запущен")


async def on_shutdown(app: web.Application = None):
    """Корректное завершение"""
    logger.info("🛑 Останавливаем бота...")
    try:
        await bot.session.close()
    except Exception as e:
        logger.error(f"Ошибка при закрытии сессии: {e}")


# ====================== AIOHTTP ======================

async def telegram_webhook_handler(request: web.Request) -> web.Response:
    """Принимает обновления от Telegram"""
    try:
        data = await request.json()
    except Exception:
        return web.Response(text="Bad request", status=400)

    try:
        update = types.Update.model_validate(data, context={"bot": bot})
        await dp.feed_update(bot=bot, update=update)
    except Exception as e:
        logger.error(f"🔥 Ошибка обработки обновления: {e}", exc_info=True)
        return web.Response(text="ok", status=200)

    return web.Response(text="ok", status=200)


async def health_check(request: web.Request) -> web.Response:
    """Health-check для Render"""
    return web.Response(text="Bot is alive", status=200)


def create_app() -> web.Application:
    app = web.Application()

    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    app.router.add_post(WEBHOOK_PATH, telegram_webhook_handler)
    app.router.add_post("/", telegram_webhook_handler)

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    return app


def main():
    port = int(os.environ.get("PORT", 8080))
    app = create_app()
    logger.info(f"🚀 Запуск сервера на 0.0.0.0:{port}")
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()


