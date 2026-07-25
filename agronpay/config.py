"""
agronpay.config

Настройки модуля, читаются из переменных окружения (.env).

.env:
    AGRONPAY_DB_FILE=agronpay.db          # файл SQLite с активными счетами
    AGRONPAY_MAX_RUB_STEP=20              # макс. добавка в рублях при уникализации
    AGRONPAY_INVOICE_TTL_SECONDS=600      # время жизни счёта, сек (10 минут)
    AGRONPAY_POLL_INTERVAL=5              # период фоновой проверки (истечение + оплата), сек
    AGRONPAY_CONSUMED_TTL_SECONDS=172800  # сколько хранить "использованные" транзакции (2 дня)
    AGRONPAY_HEADLESS=true                # headless режим браузера для создания ссылки оплаты
    AGRONPAY_INVOICE_URL=                 # опционально: переопределить URL инвойса Ozon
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


DB_FILE = os.getenv("AGRONPAY_DB_FILE", "agronpay.db")
MAX_RUB_STEP = _get_int("AGRONPAY_MAX_RUB_STEP", 20)
INVOICE_TTL_SECONDS = _get_int("AGRONPAY_INVOICE_TTL_SECONDS", 600)
POLL_INTERVAL = _get_int("AGRONPAY_POLL_INTERVAL", 5)
CONSUMED_TTL_SECONDS = _get_int("AGRONPAY_CONSUMED_TTL_SECONDS", 172_800)
HEADLESS = _get_bool("AGRONPAY_HEADLESS", True)
INVOICE_URL = os.getenv("AGRONPAY_INVOICE_URL") or None
