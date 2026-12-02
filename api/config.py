"""
api.config

Настройки HTTP API и админ-бота. Читаются из тех же .env (или отдельного
api.env — см. load_dotenv ниже), не пересекаются по именам с argonpay/config.py.

.env:
    ARGONPAY_API_DB=api_keys.db            # файл SQLite с ключами сервисов и привязкой счетов
    ARGONPAY_API_HOST=0.0.0.0
    ARGONPAY_API_PORT=8000

    TELEGRAM_ADMIN_BOT_TOKEN=              # токен бота от @BotFather
    TELEGRAM_ADMIN_IDS=123456789,987654321 # telegram user_id админов через запятую
"""

from __future__ import annotations

import os

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _get_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    try:
        return int(val)
    except ValueError:
        return default


API_DB_FILE = os.getenv("ARGONPAY_API_DB", "api_keys.db")
API_HOST = os.getenv("ARGONPAY_API_HOST", "0.0.0.0")
API_PORT = _get_int("ARGONPAY_API_PORT", 8000)

TELEGRAM_ADMIN_BOT_TOKEN = os.getenv("TELEGRAM_ADMIN_BOT_TOKEN") or None

_raw_admins = os.getenv("TELEGRAM_ADMIN_IDS", "")
TELEGRAM_ADMIN_IDS: set[int] = {
    int(x) for x in _raw_admins.replace(" ", "").split(",") if x.strip().isdigit()
}
