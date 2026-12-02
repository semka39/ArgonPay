"""
argonpay.config

Настройки модуля, читаются из переменных окружения (.env).

.env:
    ARGONPAY_DB_FILE=argonpay.db          # файл SQLite с активными счетами
    ARGONPAY_MAX_RUB_STEP=20              # макс. добавка в рублях при уникализации
    ARGONPAY_INVOICE_TTL_SECONDS=600      # время жизни счёта, сек (10 минут)
    ARGONPAY_POLL_INTERVAL=5              # период фоновой проверки (истечение + оплата), сек
    ARGONPAY_CONSUMED_TTL_SECONDS=172800  # сколько хранить "использованные" транзакции (2 дня)
    ARGONPAY_HEADLESS=true                # headless режим браузера для создания ссылки оплаты
    ARGONPAY_INVOICE_URL=                 # опционально: переопределить URL инвойса Ozon
"""

from __future__ import annotations

import os

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _get_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    try:
        return int(val)
    except ValueError:
        return default


DB_FILE = os.getenv("ARGONPAY_DB_FILE", "argonpay.db")
MAX_RUB_STEP = _get_int("ARGONPAY_MAX_RUB_STEP", 20)
INVOICE_TTL_SECONDS = _get_int("ARGONPAY_INVOICE_TTL_SECONDS", 600)
POLL_INTERVAL = _get_int("ARGONPAY_POLL_INTERVAL", 5)
CONSUMED_TTL_SECONDS = _get_int("ARGONPAY_CONSUMED_TTL_SECONDS", 172_800)
HEADLESS = _get_bool("ARGONPAY_HEADLESS", True)
INVOICE_URL = os.getenv("ARGONPAY_INVOICE_URL") or None
