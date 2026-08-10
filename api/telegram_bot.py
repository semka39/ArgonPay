"""
api.telegram_bot

Админский Telegram-бот для выпуска/отзыва API-ключей сервисов, на inline-
кнопках (без запоминания команд). Работает независимо от api.app —
общается с той же SQLite-базой (AGRONPAY_API_DB), но НЕ трогает сам
AgronPay/браузер напрямую.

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
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import config
from .db import ApiDB, Service

logger = logging.getLogger("api.bot")

router = Router()


class NewKeyStates(StatesGroup):
    waiting_name = State()


class KeyCB(CallbackData, prefix="key"):
    action: str  # menu | new | cancel_new | list | view | revoke | revoke_confirm | rotate | rotate_confirm
    id: str = ""


def _is_admin_id(user_id: int | None) -> bool:
    return user_id is not None and user_id in config.TELEGRAM_ADMIN_IDS


def _main_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Новый ключ", callback_data=KeyCB(action="new"))
    kb.button(text="📋 Список ключей", callback_data=KeyCB(action="list"))
    kb.adjust(1)
    return kb.as_markup()


def _service_row_kb(services: list[Service]):
    kb = InlineKeyboardBuilder()
    for s in services:
        icon = "🚫" if s.revoked else "✅"
        kb.button(text=f"{icon} {s.name}", callback_data=KeyCB(action="view", id=s.id))
    kb.button(text="➕ Новый ключ", callback_data=KeyCB(action="new"))
    kb.button(text="⬅️ Меню", callback_data=KeyCB(action="menu"))
    kb.adjust(1)
    return kb.as_markup()


def _service_detail_kb(service: Service):
    kb = InlineKeyboardBuilder()
    if not service.revoked:
        kb.button(text="🔁 Перевыпустить ключ", callback_data=KeyCB(action="rotate", id=service.id))
        kb.button(text="🚫 Отозвать ключ", callback_data=KeyCB(action="revoke", id=service.id))
    kb.button(text="⬅️ К списку", callback_data=KeyCB(action="list"))
    kb.adjust(1)
    return kb.as_markup()


def _confirm_kb(action: str, service_id: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=KeyCB(action=f"{action}_confirm", id=service_id))
    kb.button(text="✖️ Отмена", callback_data=KeyCB(action="view", id=service_id))
    kb.adjust(2)
    return kb.as_markup()


def _back_kb(text: str, action: str, service_id: str = ""):
    kb = InlineKeyboardBuilder()
    kb.button(text=text, callback_data=KeyCB(action=action, id=service_id))
    return kb.as_markup()


def _service_card_text(service: Service) -> str:
    status = "🚫 отозван" if service.revoked else "✅ активен"
    return (
        f"<b>{service.name}</b>\n"
        f"id: <code>{service.id}</code>\n"
        f"статус: {status}\n"
        f"ключ: <code>{service.key_prefix}…</code>"
    )


# ------------------------------------------------------------------ #
# Точки входа: /start и главное меню
# ------------------------------------------------------------------ #


@router.message(Command("start", "help"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    if not _is_admin_id(message.from_user.id if message.from_user else None):
        await message.answer("⛔ Доступ только для админов.")
        return
    await message.answer(
        "AgronPay — управление API-ключами сервисов.",
        reply_markup=_main_menu_kb(),
    )


@router.callback_query(KeyCB.filter(F.action == "menu"))
async def cb_menu(query: CallbackQuery, callback_data: KeyCB, state: FSMContext) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return
    await state.clear()
    await query.message.edit_text("AgronPay — управление API-ключами сервисов.", reply_markup=_main_menu_kb())
    await query.answer()


# ------------------------------------------------------------------ #
# Список / карточка сервиса
# ------------------------------------------------------------------ #


@router.callback_query(KeyCB.filter(F.action == "list"))
async def cb_list(query: CallbackQuery, callback_data: KeyCB) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    api_db: ApiDB = query.bot.api_db  # type: ignore[attr-defined]
    services = await api_db.list_services()
    if not services:
        await query.message.edit_text(
            "Сервисов пока нет.", reply_markup=_back_kb("➕ Новый ключ", "new")
        )
        await query.answer()
        return

    await query.message.edit_text("Выберите сервис:", reply_markup=_service_row_kb(services))
    await query.answer()


@router.callback_query(KeyCB.filter(F.action == "view"))
async def cb_view(query: CallbackQuery, callback_data: KeyCB) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    api_db: ApiDB = query.bot.api_db  # type: ignore[attr-defined]
    services = await api_db.list_services()
    service = next((s for s in services if s.id == callback_data.id), None)
    if service is None:
        await query.answer("Сервис не найден (возможно, удалён).", show_alert=True)
        return

    await query.message.edit_text(
        _service_card_text(service), reply_markup=_service_detail_kb(service), parse_mode="HTML"
    )
    await query.answer()


# ------------------------------------------------------------------ #
# Создание ключа (FSM: ждём имя сервиса)
# ------------------------------------------------------------------ #


@router.callback_query(KeyCB.filter(F.action == "new"))
async def cb_new(query: CallbackQuery, callback_data: KeyCB, state: FSMContext) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    await state.set_state(NewKeyStates.waiting_name)
    await query.message.edit_text(
        "Введите имя нового сервиса одним сообщением (например: my-shop-bot).",
        reply_markup=_back_kb("✖️ Отмена", "menu"),
    )
    await query.answer()


@router.message(NewKeyStates.waiting_name, F.text)
async def on_new_key_name(message: Message, state: FSMContext) -> None:
    if not _is_admin_id(message.from_user.id if message.from_user else None):
        return

    name = message.text.strip()
    if not name:
        await message.answer("Имя не может быть пустым, введите ещё раз.")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    service, raw_key = await api_db.create_service(name)
    await state.clear()

    await message.answer(
        f"✅ Сервис создан.\n\n"
        f"id: <code>{service.id}</code>\n"
        f"имя: {service.name}\n\n"
        f"API-ключ (сохраните — показывается один раз, из базы больше не достать):\n"
        f"<code>{raw_key}</code>\n\n"
        f"Использование: заголовок <code>X-API-Key: {raw_key}</code>",
        parse_mode="HTML",
        reply_markup=_main_menu_kb(),
    )


# ------------------------------------------------------------------ #
# Отзыв ключа (с подтверждением)
# ------------------------------------------------------------------ #


@router.callback_query(KeyCB.filter(F.action == "revoke"))
async def cb_revoke_ask(query: CallbackQuery, callback_data: KeyCB) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    await query.message.edit_text(
        "Отозвать ключ этого сервиса? Действие необратимо — доступ к API он потеряет сразу.",
        reply_markup=_confirm_kb("revoke", callback_data.id),
    )
    await query.answer()


@router.callback_query(KeyCB.filter(F.action == "revoke_confirm"))
async def cb_revoke_confirm(query: CallbackQuery, callback_data: KeyCB) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    api_db: ApiDB = query.bot.api_db  # type: ignore[attr-defined]
    ok = await api_db.revoke_service(callback_data.id)
    await query.answer("Ключ отозван ✅" if ok else "Не найден активный сервис с таким id.", show_alert=True)
    await cb_list(query, KeyCB(action="list"))


# ------------------------------------------------------------------ #
# Перевыпуск ключа (с подтверждением)
# ------------------------------------------------------------------ #


@router.callback_query(KeyCB.filter(F.action == "rotate"))
async def cb_rotate_ask(query: CallbackQuery, callback_data: KeyCB) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    await query.message.edit_text(
        "Перевыпустить ключ? Старый сразу перестанет работать, новый придёт отдельным сообщением.",
        reply_markup=_confirm_kb("rotate", callback_data.id),
    )
    await query.answer()


@router.callback_query(KeyCB.filter(F.action == "rotate_confirm"))
async def cb_rotate_confirm(query: CallbackQuery, callback_data: KeyCB) -> None:
    if not _is_admin_id(query.from_user.id):
        await query.answer("⛔ Доступ только для админов.", show_alert=True)
        return

    api_db: ApiDB = query.bot.api_db  # type: ignore[attr-defined]
    new_key = await api_db.rotate_key(callback_data.id)
    if new_key is None:
        await query.answer("Не найден активный сервис с таким id.", show_alert=True)
        return

    await query.answer()
    await query.message.answer(
        f"✅ Новый ключ для <code>{callback_data.id}</code> (старый больше не работает):\n"
        f"<code>{new_key}</code>",
        parse_mode="HTML",
    )
    await cb_view(query, KeyCB(action="view", id=callback_data.id))


# ------------------------------------------------------------------ #
# Текстовые команды оставлены как алиасы для скриптов/привычки
# ------------------------------------------------------------------ #


@router.message(Command("newkey"))
async def cmd_newkey(message: Message, command: CommandObject, state: FSMContext) -> None:
    if not _is_admin_id(message.from_user.id if message.from_user else None):
        await message.answer("⛔ Доступ только для админов.")
        return

    name = (command.args or "").strip()
    if not name:
        await state.set_state(NewKeyStates.waiting_name)
        await message.answer("Введите имя сервиса одним сообщением.")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    service, raw_key = await api_db.create_service(name)
    await message.answer(
        f"✅ Сервис создан.\n\nid: <code>{service.id}</code>\nимя: {service.name}\n\n"
        f"API-ключ (сохраните — показывается один раз):\n<code>{raw_key}</code>",
        parse_mode="HTML",
        reply_markup=_main_menu_kb(),
    )


@router.message(Command("keys"))
async def cmd_keys(message: Message) -> None:
    if not _is_admin_id(message.from_user.id if message.from_user else None):
        await message.answer("⛔ Доступ только для админов.")
        return

    api_db: ApiDB = message.bot.api_db  # type: ignore[attr-defined]
    services = await api_db.list_services()
    if not services:
        await message.answer("Сервисов пока нет.", reply_markup=_back_kb("➕ Новый ключ", "new"))
        return
    await message.answer("Выберите сервис:", reply_markup=_service_row_kb(services))


@router.message(F.text)
async def fallback(message: Message, state: FSMContext) -> None:
    if not _is_admin_id(message.from_user.id if message.from_user else None):
        return
    if await state.get_state() is not None:
        return  # ждём ввод в рамках FSM (например, имя нового сервиса)
    await message.answer("Используйте меню:", reply_markup=_main_menu_kb())


async def main() -> None:
    logging.basicConfig(level=logging.INFO)

    if not config.TELEGRAM_ADMIN_BOT_TOKEN:
        raise SystemExit("TELEGRAM_ADMIN_BOT_TOKEN не задан в .env")
    if not config.TELEGRAM_ADMIN_IDS:
        logger.warning("TELEGRAM_ADMIN_IDS пуст — бот отклонит любые действия от кого угодно")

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
