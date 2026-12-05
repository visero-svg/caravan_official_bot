# calendar_storage.py
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

import aiohttp

logger = logging.getLogger(__name__)

# ====================== НАСТРОЙКИ ======================
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPO = os.getenv("GITHUB_REPO", "visero-svg/caravan_official_bot")  # owner/repo
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main")

HISTORY_FILENAME = "hikes_history.json"
CALENDAR_FILENAME = "calendar.html"

GITHUB_API = "https://api.github.com"


# ====================== РАБОТА С GITHUB ======================
async def _github_request(method: str, url: str, json_data: dict = None) -> Optional[dict]:
    if not GITHUB_TOKEN:
        logger.error("GITHUB_TOKEN не задан")
        return None

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.request(method, url, json=json_data) as resp:
            if resp.status in (200, 201):
                return await resp.json()
            text = await resp.text()
            logger.error(f"GitHub API error {resp.status}: {text}")
            return None


async def get_file_sha(filename: str) -> Optional[str]:
    """Получает SHA файла (нужно для обновления)"""
    url = f"{GITHUB_API}/repos/{GITHUB_REPO}/contents/{filename}?ref={GITHUB_BRANCH}"
    data = await _github_request("GET", url)
    return data.get("sha") if data else None


async def upload_file(filename: str, content: str, message: str) -> bool:
    """Загружает/обновляет файл в корень репозитория"""
    import base64

    sha = await get_file_sha(filename)
    content_b64 = base64.b64encode(content.encode("utf-8")).decode("utf-8")

    url = f"{GITHUB_API}/repos/{GITHUB_REPO}/contents/{filename}"
    payload = {
        "message": message,
        "content": content_b64,
        "branch": GITHUB_BRANCH,
    }
    if sha:
        payload["sha"] = sha

    result = await _github_request("PUT", url, payload)
    return result is not None


# ====================== ИСТОРИЯ ПОХОДОВ ======================
async def load_hikes() -> List[Dict[str, Any]]:
    """Загружает историю из GitHub"""
    url = f"{GITHUB_API}/repos/{GITHUB_REPO}/contents/{HISTORY_FILENAME}?ref={GITHUB_BRANCH}"
    data = await _github_request("GET", url)
    if not data or "content" not in data:
        return []

    import base64
    try:
        content = base64.b64decode(data["content"]).decode("utf-8")
        return json.loads(content)
    except Exception as e:
        logger.error(f"Ошибка чтения истории: {e}")
        return []


async def save_hikes(hikes: List[Dict[str, Any]]) -> bool:
    """Сохраняет историю в GitHub"""
    content = json.dumps(hikes, ensure_ascii=False, indent=2)
    return await upload_file(
        HISTORY_FILENAME,
        content,
        f"Обновление истории походов ({datetime.now().strftime('%d.%m.%Y %H:%M')})"
    )


async def add_hike(
    date_str: str,
    title: str,
    description: str = "",
    meeting: str = "",
    leader: str = "",
    distance_km: str = "",
    days: int = 1,
) -> bool:
    """Добавляет поход в историю и обновляет файл на GitHub"""
    hikes = await load_hikes()

    new_hike = {
        "id": int(datetime.now().timestamp()),
        "date": date_str,
        "days": days,
        "distance_km": distance_km or "",
        "title": title,
        "description": description,
        "meeting": meeting,
        "leader": leader,
        "created_at": datetime.now().isoformat(),
    }

    hikes.append(new_hike)
    hikes.sort(key=lambda x: x.get("date", ""))

    success = await save_hikes(hikes)
    if success:
        # Сразу обновляем HTML
        await update_calendar_html(hikes)
    return success


# ====================== ГЕНЕРАЦИЯ HTML ======================
def generate_html(hikes: List[Dict[str, Any]]) -> str:
    rows = ""
    for hike in hikes:
        date = hike.get("date", "—")
        km = hike.get("distance_km") or "—"
        title = hike.get("title", "")
        description = hike.get("description", "")
        route = f"<strong>{title}</strong>"
        if description:
            route += f"<br>{description}"

        meeting = hike.get("meeting", "—")
        leader = hike.get("leader", "")
        meeting_leader = meeting
        if leader:
            meeting_leader += f"<br><em>{leader}</em>"

        rows += f"""
        <tr>
            <td>{date}</td>
            <td style="text-align:center">{km}</td>
            <td>{route}</td>
            <td>{meeting_leader}</td>
        </tr>
        """

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Календарь походов — Караван</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            margin: 20px;
            background: #f4f6f8;
            color: #222;
        }}
        h1 {{
            text-align: center;
            margin-bottom: 24px;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            background: white;
            box-shadow: 0 2px 10px rgba(0,0,0,0.06);
            border-radius: 12px;
            overflow: hidden;
        }}
        th, td {{
            padding: 14px 16px;
            text-align: left;
            border-bottom: 1px solid #eee;
            vertical-align: top;
        }}
        th {{
            background: #1a5276;
            color: white;
            font-weight: 600;
        }}
        tr:hover {{
            background: #f8f9fa;
        }}
        tr:last-child td {{
            border-bottom: none;
        }}
        .footer {{
            text-align: center;
            margin-top: 30px;
            color: #777;
            font-size: 14px;
        }}
    </style>
</head>
<body>
    <h1>Календарь походов</h1>
    <table>
        <thead>
            <tr>
                <th>Дата</th>
                <th>Км</th>
                <th>Маршрут / Описание мероприятия</th>
                <th>Место и время встречи, руководитель</th>
            </tr>
        </thead>
        <tbody>
            {rows if rows else '<tr><td colspan="4" style="text-align:center;padding:40px">Походов пока нет</td></tr>'}
        </tbody>
    </table>
    <div class="footer">
        Обновлено: {datetime.now().strftime("%d.%m.%Y %H:%M")}
    </div>
</body>
</html>
"""
    return html


async def update_calendar_html(hikes: List[Dict[str, Any]] = None) -> bool:
    """Генерирует и загружает calendar.html на GitHub"""
    if hikes is None:
        hikes = await load_hikes()
    html = generate_html(hikes)
    return await upload_file(
        CALENDAR_FILENAME,
        html,
        f"Обновление календаря походов ({datetime.now().strftime('%d.%m.%Y %H:%M')})"
    )


async def get_calendar_file() -> Optional[bytes]:
    """Скачивает актуальный calendar.html как bytes (для отправки в Telegram)"""
    url = f"{GITHUB_API}/repos/{GITHUB_REPO}/contents/{CALENDAR_FILENAME}?ref={GITHUB_BRANCH}"
    data = await _github_request("GET", url)
    if not data or "content" not in data:
        return None

    import base64
    try:
        return base64.b64decode(data["content"])
    except Exception:
        return None