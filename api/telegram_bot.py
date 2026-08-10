"""
api.telegram_bot

Админский Telegram-бот для выпуска/отзыва API-ключей сервисов.
Работает независимо от api.app — общается с той же SQLite-базой
(AGRONPAY_API_DB), но НЕ трогает сам AgronPay/браузер напрямую.

Доступ только для user_id из TELEGRAM_ADMIN_IDS — все остальные получают
отказ. Добавьте себя в .env:
    TELEGRAM_ADMIN_BOT_TOKEN=123456:AA...
    TELEGRAM_ADMIN_IDS=123456789

Запуск:
    python -m api.run_bot
"""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from . import config
from .db import ApiDB

logger = logging.getLogger("api.bot")

router = Router()


def _is_admin(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in config.TELEGRAM_ADMIN_IDS


@router.message(Command("start", "help"))
async def cmd_help(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return
    await message.answer(
        "AgronPay — админ-бот управления API-ключами.\n\n"
        "/newkey <имя> — выпустить новый ключ для сервиса\n"
        "/keys — список сервисов и их статус\n"
        "/revoke <service_id> — отозвать ключ\n"
        "/rotate <service_id> — перевыпустить ключ (старый сразу перестаёт работать)\n"
    )


@router.message(Command("newkey"))
async def cmd_newkey(message: Message, command: CommandObject) -> None:
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return

    name = (command.args or "").strip()
    if not name:
        await message.answer("Использование: /newkey <имя сервиса>\nНапример: /newkey my-shop-bot")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    service, raw_key = await api_db.create_service(name)

    await message.answer(
        f"✅ Сервис создан.\n\n"
        f"id: <code>{service.id}</code>\n"
        f"имя: {service.name}\n\n"
        f"API-ключ (сохраните — показывается один раз):\n"
        f"<code>{raw_key}</code>\n\n"
        f"Использование: заголовок <code>X-API-Key: {raw_key}</code>",
        parse_mode="HTML",
    )


@router.message(Command("keys"))
async def cmd_keys(message: Message) -> None:
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    services = await api_db.list_services()
    if not services:
        await message.answer("Сервисов пока нет. Создайте через /newkey <имя>")
        return

    lines = []
    for s in services:
        status = "🚫 отозван" if s.revoked else "✅ активен"
        lines.append(f"<code>{s.id}</code> — {s.name} — {status} — {s.key_prefix}…")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("revoke"))
async def cmd_revoke(message: Message, command: CommandObject) -> None:
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return

    service_id = (command.args or "").strip()
    if not service_id:
        await message.answer("Использование: /revoke <service_id> (см. /keys)")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    ok = await api_db.revoke_service(service_id)
    await message.answer("✅ Ключ отозван." if ok else "Не найден активный сервис с таким id.")


@router.message(Command("rotate"))
async def cmd_rotate(message: Message, command: CommandObject) -> None:
    if not _is_admin(message):
        await message.answer("⛔ Доступ только для админов.")
        return

    service_id = (command.args or "").strip()
    if not service_id:
        await message.answer("Использование: /rotate <service_id> (см. /keys)")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    new_key = await api_db.rotate_key(service_id)
    if new_key is None:
        await message.answer("Не найден активный сервис с таким id.")
        return
    await message.answer(
        f"✅ Новый ключ для <code>{service_id}</code> (старый больше не работает):\n"
        f"<code>{new_key}</code>",
        parse_mode="HTML",
    )


@router.message(F.text)
async def fallback(message: Message) -> None:
    if _is_admin(message):
        await message.answer("Неизвестная команда. /help")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)

    if not config.TELEGRAM_ADMIN_BOT_TOKEN:
        raise SystemExit("TELEGRAM_ADMIN_BOT_TOKEN не задан в .env")
    if not config.TELEGRAM_ADMIN_IDS:
        logger.warning("TELEGRAM_ADMIN_IDS пуст — бот отклонит любые команды от кого угодно")

    api_db = ApiDB(config.API_DB_FILE)
    await api_db.open()

    bot = Bot(token=config.TELEGRAM_ADMIN_BOT_TOKEN)
    bot.api_db = api_db  # type: ignore[attr-defined]
    dp = Dispatcher()
    dp.include_router(router)

    try:
        await dp.start_polling(bot)
    finally:
        await api_db.close()


if __name__ == "__main__":
    asyncio.run(main())
