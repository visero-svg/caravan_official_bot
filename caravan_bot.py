import asyncio
import html
import json
import logging
import os
import re
from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import quote_plus, urlencode

import aiohttp
from aiohttp import web
from redis.asyncio import Redis

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    ForceReply,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from calendar_storage import add_hike, get_calendar_file, update_calendar_html

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

_raw_limit = os.getenv("MESSAGE_LIMIT_SECONDS", "86400").strip()
MESSAGE_LIMIT_SECONDS = (
    int(_raw_limit) if _raw_limit.isdigit() and int(_raw_limit) > 0 else 86400
)

# ====================== CONFIG ======================
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("❌ Критическая ошибка: переменная окружения BOT_TOKEN не найдена!")

DEFAULT_WEB_APP_URL = (
    "https://" + "visero-svg.github.io" + "/caravan_official_bot/Caravan_Hikes.html"
)
WEB_APP_URL = os.getenv("WEB_APP_URL", DEFAULT_WEB_APP_URL)

WEBHOOK_BASE_URL = os.getenv("WEBHOOK_URL", "").rstrip("/")
WEBHOOK_PATH = "/webhook"

try:
    ALLOWED_USER_IDS = {
        int(uid.strip())
        for uid in os.getenv("ALLOWED_USER_IDS", "").split(",")
        if uid.strip()
    }
except ValueError:
    logger.error("❌ Ошибка парсинга ALLOWED_USER_IDS.")
    ALLOWED_USER_IDS = set()

CHANNELS = [
    ch.strip()
    for ch in os.getenv("CHANNELS", "").split(",")
    if ch.strip()
]

try:
    FORBIDDEN_USER_IDS = {
        int(uid.strip())
        for uid in os.getenv("FORBIDDEN_USER_IDS", "").split(",")
        if uid.strip()
    }
except ValueError:
    logger.error("❌ Ошибка парсинга FORBIDDEN_USER_IDS.")
    FORBIDDEN_USER_IDS = set()

BLOCKED_USER_IDS = {
    int(uid.strip())
    for uid in os.getenv("BLOCKED_USER_IDS", "").split(",")
    if uid.strip().isdigit()
}

if not ALLOWED_USER_IDS:
    logger.warning("⚠️ ALLOWED_USER_IDS пуст — доступ будет закрыт для всех.")
if not CHANNELS:
    logger.warning("⚠️ CHANNELS пуст — публикация никуда не пойдёт.")

logger.info(f"Загружены FORBIDDEN_USER_IDS: {FORBIDDEN_USER_IDS}")


class HikePublishState(StatesGroup):
    waiting_for_photos = State()


redis_url = os.getenv("REDIS_URL")
if not redis_url:
    raise RuntimeError("Переменная окружения REDIS_URL не задана в настройках Render!")

redis = Redis.from_url(redis_url, decode_responses=True)
storage = RedisStorage(redis=redis)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=storage)
# ====================== HELPERS ======================
def format_user(user: types.User) -> str:
    name = user.full_name or "—"
    uname = f"@{user.username}" if user.username else "без username"
    return f"{name} ({uname}, id={user.id})"


def strip_html(text: str) -> str:
    """Убирает HTML-теги."""
    return re.sub(r"<[^>]+>", "", text or "")


class VisibleHTMLTruncator(HTMLParser):
    """
    Обрезает HTML строго по количеству видимых символов (не считая URL в href)
    и корректно закрывает все открытые теги.
    """

    def __init__(self, max_visible_len: int):
        super().__init__(convert_charrefs=True)
        self.max_len = max_visible_len
        self.visible_len = 0
        self.out = []
        self.open_tags = []
        self.truncated = False

    def handle_starttag(self, tag, attrs):
        if self.truncated:
            return
        attrs_str = "".join(
            f' {k}="{html.escape(v or "", quote=True)}"' for k, v in attrs
        )
        self.out.append(f"<{tag}{attrs_str}>")
        if tag not in ("br", "hr", "img"):
            self.open_tags.append(tag)

    def handle_endtag(self, tag):
        if self.truncated:
            return
        if tag in self.open_tags:
            while self.open_tags:
                t = self.open_tags.pop()
                self.out.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data):
        if self.truncated:
            return
        rem = self.max_len - self.visible_len
        if len(data) <= rem:
            self.out.append(html.escape(data))
            self.visible_len += len(data)
        else:
            cut = max(0, rem - 3)
            self.out.append(html.escape(data[:cut].rstrip()) + "...")
            self.visible_len = self.max_len
            self.truncated = True

    def get_html(self) -> str:
        while self.open_tags:
            self.out.append(f"</{self.open_tags.pop()}>")
        return "".join(self.out)


def truncate_visible_html(raw_html: str, max_visible_len: int) -> str:
    parser = VisibleHTMLTruncator(max_visible_len)
    parser.feed(raw_html)
    return parser.get_html()


def create_google_calendar_link(
    title: str,
    start_date: str,
    n_days: int,
    description: str = "",
) -> str:
    """
    Генерирует ссылку на создание события в Google Calendar (title + dates).
    """
    try:
        start = date.today()
        if start_date and str(start_date).strip():
            try:
                start = date.fromisoformat(str(start_date).strip())
            except ValueError:
                logger.warning(f"⚠️ Неверный формат даты: {start_date}")

        try:
            n_days = max(1, int(n_days) if str(n_days).strip() else 1)
        except (ValueError, TypeError):
            n_days = 1

        end = start + timedelta(days=n_days)
        start_str = start.strftime("%Y%m%d")
        end_str = end.strftime("%Y%m%d")

        clean_title = strip_html(title)
        clean_title = clean_title.split("\n")[0][:80].strip() or "Поход"
        event_title = f"Поход: {clean_title}"

        base_url = "https://" + "https://google.com" + "/calendar/render?action=TEMPLATE"
        return (
            f"{base_url}"
            f"&text={quote_plus(event_title)}"
            f"&dates={start_str}/{end_str}"
        )
    except Exception as e:
        logger.error(f"❌ Ошибка генерации ссылки календаря: {e}", exc_info=True)
        return "https://" + "https://google.com"


# ====================== REPLY-КЛАВИАТУРА ======================
BTN_FORM = "Открыть форму 🚀"
BTN_WEATHER = "Погода 🌤"
BTN_CALENDAR = "Календарь 📅"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_FORM, web_app=WebAppInfo(url=WEB_APP_URL))],
        [
            KeyboardButton(text=BTN_WEATHER),
            KeyboardButton(text=BTN_CALENDAR),
        ],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

LOCATION_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Отправить местоположение 📍", request_location=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


# ====================== AUTO-DELETE ======================
class AutoDeleteMiddleware(BaseMiddleware):
    def __init__(self, is_edit: bool = False):
        self.is_edit = is_edit

    async def __call__(
        self,
        handler: Callable[[types.TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: types.TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if not isinstance(event, types.Message) or not event.from_user:
            return await handler(event, data)

        user = event.from_user
        user_id = user.id

        if user_id in BLOCKED_USER_IDS:
            try:
                await event.delete()
                logger.info(f"🚫 [ПОЛНЫЙ БЛОК] Удалено сообщение от {format_user(user)}")
            except Exception as e:
                logger.error(f"❌ Ошибка при полном удалении от {user_id}: {e}")
            return

        if user_id in FORBIDDEN_USER_IDS:
            if self.is_edit:
                try:
                    await event.delete()
                    logger.info(
                        f"✏️ [РЕДАКТИРОВАНИЕ] Удалено сообщение от {format_user(user)}"
                    )
                except Exception as e:
                    logger.error(f"❌ Ошибка удаления редактирования от {user_id}: {e}")
                return

            redis_key = f"msg_limit:{user_id}"
            is_allowed = await redis.set(
                redis_key, "1", ex=MESSAGE_LIMIT_SECONDS, nx=True
            )

            if not is_allowed:
                ttl = await redis.ttl(redis_key)
                try:
                    await event.delete()
                    logger.info(
                        f"⏳ [ЛИМИТ] Удалено сообщение от {format_user(user)}. "
                        f"Осталось ждать: {ttl} сек."
                    )
                except Exception as e:
                    logger.error(f"❌ Ошибка удаления по лимиту от {user_id}: {e}")
                return

            logger.info(
                f"✅ [ПРОПУЩЕНО] Разрешено сообщение от {format_user(user)}. "
                f"Таймер на {MESSAGE_LIMIT_SECONDS}с запущен."
            )

        return await handler(event, data)


dp.message.outer_middleware(AutoDeleteMiddleware(is_edit=False))
dp.edited_message.outer_middleware(AutoDeleteMiddleware(is_edit=True))
BOT_COMMANDS = [
    BotCommand(command="start", description="Запустить бота"),
    BotCommand(command="form", description="Открыть форму создания похода"),
    BotCommand(command="calendar", description="Актуальный календарь походов"),
    BotCommand(command="testpublish", description="Проверить права публикации"),
    BotCommand(command="weather", description="Прогноз погоды"),
]


WEATHER_CODES = {
    0: "Ясно ☀", 1: "Преимущественно ясно 🌤", 2: "Переменная облачность ⛅", 3: "Пасмурно ☁",
    45: "Туман 🌫", 48: "Иней 🌫",
    51: "Лёгкая морось 🌦", 53: "Морось 🌧", 55: "Сильная морось 🌧",
    61: "Небольшой дождь 🌦", 63: "Дождь 🌧", 65: "Сильный дождь 🌧",
    71: "Небольшой снег ❄", 73: "Снег ❄", 75: "Сильный снег ❄",
    95: "Гроза ⛈", 96: "Гроза с градом ⛈", 99: "Гроза с сильным градом ⛈",
}


# ====================== ОБЩАЯ ЛОГИКА ПОГОДЫ / КАЛЕНДАРЯ ======================
async def send_weather_request(message: types.Message):
    if message.chat.type != "private":
        await message.answer(
            "📍 Запрос геолокации доступен только в личном чате с ботом.\n"
            "Напишите боту в личку и нажмите «Погода 🌤».",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    await message.answer(
        "Отправьте ваше местоположение, чтобы получить прогноз погоды на 5 дней.",
        reply_markup=LOCATION_KEYBOARD,
    )


async def send_calendar_file(message: types.Message):
    await message.answer("Формирую календарь, подождите...", reply_markup=MAIN_KEYBOARD)

    file_bytes = await get_calendar_file()
    if not file_bytes:
        await update_calendar_html()
        file_bytes = await get_calendar_file()

    if file_bytes:
        document = BufferedInputFile(file_bytes, filename="calendar.html")
        await message.answer_document(
            document,
            caption="Календарь походов (актуальная версия)",
            reply_markup=MAIN_KEYBOARD,
        )
    else:
        await message.answer(
            "❌ Не удалось получить календарь.",
            reply_markup=MAIN_KEYBOARD,
        )


# ====================== COMMANDS ======================
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет! Я бот для публикации походов.\n\n"
        "Используйте кнопки ниже:",
        reply_markup=MAIN_KEYBOARD,
    )


@dp.message(Command("form"))
async def cmd_form(message: types.Message, state: FSMContext):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.", reply_markup=MAIN_KEYBOARD)
        return

    await state.clear()
    await message.answer(
        "Нажмите кнопку «Открыть форму 🚀» на клавиатуре ниже.",
        reply_markup=MAIN_KEYBOARD,
    )


@dp.message(Command("calendar"))
@dp.message(F.text == BTN_CALENDAR)
async def cmd_calendar(message: types.Message):
    await send_calendar_file(message)


@dp.message(Command("weather"))
@dp.message(F.text == BTN_WEATHER)
async def cmd_weather(message: types.Message):
    await send_weather_request(message)


@dp.message(F.location)
async def handle_location(message: types.Message):
    lat = message.location.latitude
    lon = message.location.longitude

    weather_base = "https://" + "https://open-meteo.com" + "/v1/forecast"
    weather_params = urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "current": (
                "temperature_2m,apparent_temperature,weather_code,"
                "cloud_cover,precipitation,wind_speed_10m"
            ),
            "daily": (
                "weather_code,temperature_2m_max,temperature_2m_min,"
                "precipitation_sum,precipitation_probability_max,cloud_cover_mean"
            ),
            "timezone": "auto",
        }
    )
    url = f"{weather_base}?{weather_params}"

    async with aiohttp.ClientSession() as session:
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    await message.answer(
                        "❌ Не удалось получить данные о погоде.",
                        reply_markup=MAIN_KEYBOARD,
                    )
                    return
                data = await resp.json()
        except Exception as e:
            logger.error(f"Ошибка запроса погоды: {e}")
            await message.answer(
                "❌ Произошла ошибка при подключении к сервису погоды.",
                reply_markup=MAIN_KEYBOARD,
            )
            return

    current = data["current"]
    weather_text = (
        f"🌍 <b>Погода по вашим координатам сейчас:</b>\n\n"
        f"🌡 Температура: {current['temperature_2m']}°C "
        f"(ощущается как {current['apparent_temperature']}°C)\n"
        f"📝 Описание: {WEATHER_CODES.get(current['weather_code'], 'Неизвестно')}\n"
        f"☁ Облачность: {current['cloud_cover']}%\n"
        f"🌧 Осадки: {current['precipitation']} мм/ч\n"
        f"💨 Ветер: {current['wind_speed_10m']} м/с\n\n"
        f"📅 <b>Прогноз на 5 дней:</b>\n\n"
    )

    daily = data["daily"]
    for i in range(min(5, len(daily["time"]))):
        weather_text += (
            f"📅 <b>{daily['time'][i]}</b>:\n"
            f" 🌤 {WEATHER_CODES.get(daily['weather_code'][i], 'Неизвестно')}\n"
            f" 🌡 Днём: {daily['temperature_2m_max'][i]}°C | "
            f"Ночью: {daily['temperature_2m_min'][i]}°C\n"
            f" ☁ Облачность: {daily['cloud_cover_mean'][i]}%\n"
            f" 💧 Осадки: {daily['precipitation_sum'][i]} мм "
            f"(вероятность {daily['precipitation_probability_max'][i]}%)\n\n"
        )

    await message.answer(
        weather_text,
        parse_mode="HTML",
        reply_markup=MAIN_KEYBOARD,
    )


@dp.message(Command("testpublish"))
async def cmd_testpublish(message: types.Message):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.", reply_markup=MAIN_KEYBOARD)
        return

    if not CHANNELS:
        await message.answer(
            "⚠️ Список чатов пуст (CHANNELS).",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    await message.answer("🔍 Проверяю права бота в чатах...")
    bot_me = await bot.get_me()
    results = []

    for ch in CHANNELS:
        report = f"📢 <b>Чат</b>: <code>{ch}</code>\n"
        try:
            chat = await bot.get_chat(ch)
            report += (
                f"✅ Название: {chat.title or chat.username or '—'} "
                f"(тип: <code>{chat.type}</code>)\n"
            )
            member = await bot.get_chat_member(chat.id, bot_me.id)

            if member.status == "administrator":
                report += "✅ Бот — администратор\n"
                can_delete = getattr(member, "can_delete_messages", False)
                report += f" • Право на удаление (API): {'✅' if can_delete else '❌'}\n"

                if chat.type == "channel":
                    can_post = getattr(member, "can_post_messages", False)
                    report += f" • Публиковать посты: {'✅' if can_post else '❌'}\n"
                    can_send = can_post
                else:
                    if chat.type == "supergroup" and can_delete:
                        report += " • Удаление чужих сообщений: ✅ Доступно (супергруппа)\n"
                    elif chat.type == "group":
                        report += (
                            " • Удаление чужих сообщений: ❌ Недоступно "
                            "(обычная группа, нужна супергруппа)\n"
                        )
                    else:
                        report += " • Удаление чужих сообщений: ❌ Нет права can_delete_messages\n"
                    can_send = True

                if can_send:
                    test_msg = await bot.send_message(
                        chat.id, "🧪 Тест прав бота", parse_mode="HTML"
                    )
                    if can_delete:
                        await test_msg.delete()
                        report += "✅ Тест отправка + удаление — ОК!\n"
                    else:
                        report += (
                            "⚠️ Сообщение отправлено, но удалить его бот не смог (нет прав).\n"
                        )
            else:
                report += f"❌ Статус: {member.status} (не админ)\n"
        except Exception as e:
            err = str(e).lower()
            if "not found" in err or "forbidden" in err:
                report += "❌ Бот не добавлен в чат или указан неверный ID\n"
            else:
                report += f"❌ Ошибка API: {str(e)[:120]}\n"
        results.append(report)
        await asyncio.sleep(0.25)

    await message.answer(
        "📋 <b>Проверка завершена</b>\n\n" + "\n".join(results),
        parse_mode="HTML",
        reply_markup=MAIN_KEYBOARD,
    )
# ====================== PUBLICATION ======================
async def send_post(
    chat_id: str,
    text: str,
    photo_file_id: Optional[str] = None,
) -> bool:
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
        await message.answer("❌ Доступ запрещён.", reply_markup=MAIN_KEYBOARD)
        return

    try:
        payload = json.loads(message.web_app_data.data)
    except (json.JSONDecodeError, TypeError, ValueError):
        await message.answer("❌ Ошибка данных формы.", reply_markup=MAIN_KEYBOARD)
        return

    raw_text = (payload.get("text") or "").strip()
    if not raw_text:
        await message.answer("❌ Текст пустой.", reply_markup=MAIN_KEYBOARD)
        return

    full_text_for_calendar = strip_html(raw_text)
    calendar_title = (
        strip_html(payload.get("title") or raw_text.split("\n")[0])[:80].strip()
        or "Поход"
    )
    start_date = payload.get("startDate") or date.today().isoformat()
    n_days = payload.get("nDays", 1)

    calendar_link = create_google_calendar_link(
        title=calendar_title,
        start_date=start_date,
        n_days=n_days,
    )
    safe_calendar_link = calendar_link.replace("&", "&amp;")

    chat_url = "https://" + "t.me" + "/KARAVAN_Velo"
    footer = (
        f'\n\n<a href="{chat_url}">Официальный чат велоклуба "Караван"</a>'
        "\n#veloclubcaravan"
    )
    cal_button = f'\n\n<a href="{safe_calendar_link}">📅 Добавить в Google Calendar</a>'

    # Видимая длина footer + cal_button = ~88 символов (длина URL в href не считается).
    # Для единого поста с фото (лимит Telegram 1024) оставляем 920 символов под текст:
    caption_body = truncate_visible_html(raw_text, max_visible_len=920)
    caption_html = caption_body + footer + cal_button

    # Для публикации без фото сохраняем полный текст без обрезки (лимит 4096):
    full_body = truncate_visible_html(raw_text, max_visible_len=3950)
    full_post_html = full_body + footer + cal_button

    await state.update_data(
        caption_html=caption_html,
        full_post_html=full_post_html,
        hike_title=calendar_title,
        hike_start_date=start_date,
        hike_days=n_days,
        hike_description=full_text_for_calendar,
        hike_meeting=strip_html(payload.get("meeting") or ""),
        hike_leader=strip_html(payload.get("leader") or ""),
        hike_distance=str(payload.get("distance") or ""),
    )
    await state.set_state(HikePublishState.waiting_for_photos)

    await message.answer(
        f"📝 <b>Макет вашего поста (версия с фото):</b>\n"
        f"=========================\n\n"
        f"{caption_html}\n\n"
        f"=========================\n"
        f"▲ <b>КАК ОПУБЛИКОВАТЬ:</b> ▲\n"
        f"1. Прикрепите <b>одно фото</b> — пост уйдёт единым сообщением с картинкой.\n"
        f"2. Или напишите «ок» — пост уйдёт без фото (полный текст без сокращений).",
        reply_markup=ForceReply(selective=True),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@dp.message(HikePublishState.waiting_for_photos)
async def handle_publish(message: types.Message, state: FSMContext):
    if message.from_user.id not in ALLOWED_USER_IDS:
        await message.answer("❌ Доступ запрещён.", reply_markup=MAIN_KEYBOARD)
        await state.clear()
        return

    data = await state.get_data()
    photo_file_id = message.photo[-1].file_id if message.photo else None
    post_html = (
        data.get("caption_html") if photo_file_id else data.get("full_post_html")
    )

    if not post_html:
        await message.answer(
            "❌ Данные поста потеряны. Откройте форму заново.",
            reply_markup=MAIN_KEYBOARD,
        )
        await state.clear()
        return

    if not CHANNELS:
        await message.answer(
            "⚠️ Список каналов пуст. Публикация невозможна.",
            reply_markup=MAIN_KEYBOARD,
        )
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

    if success_count > 0:
        try:
            await add_hike(
                date_str=data.get("hike_start_date") or date.today().isoformat(),
                title=data.get("hike_title") or "Поход",
                description=data.get("hike_description") or "",
                meeting=data.get("hike_meeting") or "",
                leader=data.get("hike_leader") or "",
                distance_km=data.get("hike_distance") or "",
                days=int(data.get("hike_days") or 1),
            )
        except Exception as e:
            logger.error(f"Ошибка сохранения похода в историю: {e}")

    status = f"🚀 Успешно опубликовано в {success_count} канал(ах)!"
    if fail_count:
        status += f"\n⚠️ Ошибок: {fail_count}"

    await message.answer(status, reply_markup=MAIN_KEYBOARD)
    await state.clear()


# ====================== WEBHOOK ======================
async def on_startup(app: web.Application = None):
    try:
        await bot.set_my_commands(BOT_COMMANDS)
        logger.info("✅ Команды бота установлены")
    except Exception as e:
        logger.error(f"❌ Не удалось установить команды: {e}")

    if WEBHOOK_BASE_URL:
        webhook_url = f"{WEBHOOK_BASE_URL}{WEBHOOK_PATH}"
        try:
            await bot.set_webhook(url=webhook_url, drop_pending_updates=True)
            logger.info(f"✅ Webhook установлен: {webhook_url}")
        except Exception as e:
            logger.error(f"❌ Ошибка установки webhook: {e}")
    else:
        logger.warning("⚠️ WEBHOOK_URL не задан")

    logger.info("🤖 Бот успешно запущен")


async def on_shutdown(app: web.Application = None):
    logger.info("🛑 Останавливаем бота...")
    try:
        await bot.session.close()
        await redis.aclose()
    except Exception as e:
        logger.error(f"Ошибка при закрытии: {e}")


async def telegram_webhook_handler(request: web.Request) -> web.Response:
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


async def health_check(request: web.Request) -> web.Response:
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


