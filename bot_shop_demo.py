"""
bot_shop_demo.py

Демонстрационный Telegram-бот "интернет-магазина" на aiogram 3,
показывающий, как использовать модуль argonpay.

Сценарий:
    /start -> список товаров (кнопки)
    выбор товара -> выбор способа оплаты: "Ozon Банк" (скидка -1.9%, т.к.
                    у него нулевая комиссия) или "СБП" (универсальная
                    оплата через НСПК — под капотом уходит как Bank.SBER)
    выбор способа -> картинка-капча (библиотека `captcha`), нужно ввести
                    код текстом, иначе счёт не создаётся
    капча пройдена -> argonpay.create_invoice(amount, bank) -> пользователю
                    уходит ссылка на оплату и сумма с комиссией

    Дальше ArgonPay сам следит за счётом в фоне и, когда счёт закрывается
    (оплата найдена в транзакциях Ozon ИЛИ прошло 10 минут), бот получает
    уведомление через argonpay.subscribe(...) и пишет пользователю.

Запуск (важно соблюдать порядок процессов):
    1) python ozon_history_watcher.py     # держим в отдельном терминале
    2) python bot_shop_demo.py

.env (дополнительно к .env самого argonpay/ozon_*):
    TELEGRAM_BOT_TOKEN=...
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from io import BytesIO

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from captcha.image import ImageCaptcha

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from argonpay import ArgonPay, ArgonPayError, Bank, CloseReason

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("argonpay_bot_demo")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

# --------------------------------------------------------------------------- #
# "Каталог" демо-магазина
# --------------------------------------------------------------------------- #

PRODUCTS: list[dict] = [
    {"name": "🎧 Беспроводные наушники", "price": 10},
    {"name": "👟 Кроссовки", "price": 11},
    {"name": "🧴 Термокружка", "price": 100},
    {"name": "🎒 Рюкзак", "price": 200},
]

# Пользователю показываем только 2 способа оплаты. У Ozon Банка комиссия
# 0% против 1.9% у остальных (см. COMMISSION_RATES в ozon_sbp_invoicer) —
# поэтому отдельно подсвечиваем это как скидку. "СБП" — это универсальная
# оплата через НСПК (QR на ПК / выбор банка-приложения на телефоне); на
# странице Ozon Bank Pay за неё технически отвечает карточка "Сбербанк",
# поэтому под капотом уходит именно Bank.SBER.
BANK_OPTIONS: dict[str, dict] = {
    "ozon": {"bank": Bank.OZON, "label": "Ozon Банк (скидка -1.9%)"},
    "sbp": {"bank": Bank.SBER, "label": "Оплата по СБП (QR / банк.приложение)"},
}

CAPTCHA_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # без 0/O/1/I/L
CAPTCHA_LENGTH = 5
CAPTCHA_MAX_ATTEMPTS = 3
CAPTCHA_TTL_SECONDS = 120

_image_captcha = ImageCaptcha(width=260, height=100)


def generate_captcha() -> tuple[str, bytes]:
    code = "".join(random.choices(CAPTCHA_ALPHABET, k=CAPTCHA_LENGTH))
    buf = BytesIO()
    _image_captcha.write(code, buf, format="PNG")
    buf.seek(0)
    return code, buf.read()


# --------------------------------------------------------------------------- #
# FSM
# --------------------------------------------------------------------------- #

class OrderStates(StatesGroup):
    waiting_captcha = State()


# --------------------------------------------------------------------------- #
# Инфраструктура: бот, диспетчер, ArgonPay, роутер
# --------------------------------------------------------------------------- #

router = Router()
argonpay = ArgonPay()

# invoice_id -> chat_id, чтобы фоновые уведомления ArgonPay попадали нужному
# пользователю. Для демо-бота живёт в памяти процесса.
_pending_notifications: dict[str, int] = {}


def _products_keyboard():
    builder = InlineKeyboardBuilder()
    for idx, product in enumerate(PRODUCTS):
        builder.button(
            text=f"{product['name']} — {product['price']} ₽",
            callback_data=f"product:{idx}",
        )
    builder.adjust(1)
    return builder.as_markup()


def _banks_keyboard(product_idx: int):
    builder = InlineKeyboardBuilder()
    for key, option in BANK_OPTIONS.items():
        builder.button(
            text=option["label"],
            callback_data=f"bank:{product_idx}:{key}",
        )
    builder.adjust(1)
    return builder.as_markup()


# --------------------------------------------------------------------------- #
# Хэндлеры
# --------------------------------------------------------------------------- #

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "🛍 <b>Демо-магазин ArgonPay</b>\n\nВыберите товар:",
        reply_markup=_products_keyboard(),
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Заказ отменён. /start — начать заново.")


@router.callback_query(F.data.startswith("product:"))
async def on_product_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    idx = int(callback.data.split(":", 1)[1])
    product = PRODUCTS[idx]
    await callback.message.edit_text(
        f"Товар: <b>{product['name']}</b>\nСумма: <b>{product['price']} ₽</b>\n\n"
        f"Выберите банк для оплаты:",
        reply_markup=_banks_keyboard(idx),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("bank:"))
async def on_bank_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    _, idx_str, option_key = callback.data.split(":", 2)
    idx = int(idx_str)
    product = PRODUCTS[idx]
    option = BANK_OPTIONS[option_key]
    bank: Bank = option["bank"]

    code, png_bytes = generate_captcha()
    await state.set_state(OrderStates.waiting_captcha)
    await state.update_data(
        product_idx=idx,
        amount=product["price"],
        bank=bank.value,
        bank_label=option["label"],
        captcha_code=code,
        attempts_left=CAPTCHA_MAX_ATTEMPTS,
        captcha_expires_at=time.time() + CAPTCHA_TTL_SECONDS,
    )

    await callback.message.answer_photo(
        BufferedInputFile(png_bytes, filename="captcha.png"),
        caption=(
            "Перед созданием счёта введите код с картинки (латинские буквы и цифры).\n"
            f"Осталось попыток: {CAPTCHA_MAX_ATTEMPTS}. /cancel — отменить заказ."
        ),
    )
    await callback.answer()


@router.message(StateFilter(OrderStates.waiting_captcha))
async def on_captcha_answer(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    expected = data.get("captcha_code", "")
    attempts_left = int(data.get("attempts_left", 0))
    expires_at = float(data.get("captcha_expires_at", 0))

    answer = (message.text or "").strip().upper()

    if time.time() > expires_at:
        await state.clear()
        await message.answer("Время на ввод капчи истекло. Начните заново: /start")
        return

    if answer != expected:
        attempts_left -= 1
        if attempts_left <= 0:
            await state.clear()
            await message.answer(
                "Слишком много неверных попыток. Начните заново: /start"
            )
            return

        code, png_bytes = generate_captcha()
        await state.update_data(captcha_code=code, attempts_left=attempts_left)
        await message.answer_photo(
            BufferedInputFile(png_bytes, filename="captcha.png"),
            caption=(
                f"Неверный код. Осталось попыток: {attempts_left}. "
                "Введите код с новой картинки:"
            ),
        )
        return

    # Капча пройдена — создаём счёт
    amount = float(data["amount"])
    bank = Bank(data["bank"])
    bank_label = data.get("bank_label", bank.value)
    await state.clear()

    progress_msg = await message.answer("✅ Капча пройдена. Создаём счёт, подождите…")

    try:
        invoice = await argonpay.create_invoice(amount, bank)
    except ArgonPayError as e:
        logger.warning("Не удалось создать счёт: %s", e)
        await progress_msg.edit_text(
            "😔 Не удалось создать счёт для оплаты. Попробуйте, пожалуйста, позже."
        )
        return

    _pending_notifications[invoice.id] = message.chat.id

    note = ""
    if invoice.unique_amount != invoice.requested_amount:
        note = (
            f"\n\nℹ️ Сумма к оплате уточнена до {invoice.amount_with_commission:.2f} ₽ "
            f"(из-за уникализации суммы счёта — это нормально, оплатите именно "
            f"эту сумму по ссылке)."
        )

    await progress_msg.edit_text(
        f"✅ Счёт создан!\n\n"
        f"Способ оплаты: <b>{bank_label}</b>\n"
        f"К оплате: <b>{invoice.amount_with_commission:.2f} ₽</b>\n"
        f"Ссылка: {invoice.payment_url}\n\n"
        f"⏳ Счёт действителен 10 минут. Как только оплата поступит — "
        f"я пришлю подтверждение."
        f"{note}"
    )


# --------------------------------------------------------------------------- #
# Уведомления от ArgonPay (оплачен / истёк) -> пользователю в чат
# --------------------------------------------------------------------------- #

async def on_invoice_closed(invoice, reason) -> None:
    chat_id = _pending_notifications.pop(invoice.id, None)
    if chat_id is None:
        return  # уведомление не для этого демо-бота (или уже обработано)

    if reason == CloseReason.PAID:
        text = (
            f"🎉 Оплата на {invoice.amount_with_commission:.2f} ₽ получена!\n"
            f"Заказ оформлен, спасибо за покупку."
        )
    else:
        text = (
            f"⌛ Счёт на {invoice.amount_with_commission:.2f} ₽ истёк — "
            f"оплата за 10 минут не поступила. Если товар всё ещё нужен, "
            f"оформите заказ заново: /start"
        )

    try:
        await bot.send_message(chat_id, text)
    except Exception:
        logger.exception("Не удалось отправить уведомление в чат %s", chat_id)


# --------------------------------------------------------------------------- #
# Запуск
# --------------------------------------------------------------------------- #

bot: Bot


async def main() -> None:
    global bot

    if not BOT_TOKEN:
        raise SystemExit(
            "Не задан TELEGRAM_BOT_TOKEN (.env). Получите токен у @BotFather."
        )

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await argonpay.start()
    argonpay.subscribe(on_invoice_closed)

    try:
        logger.info("Бот запущен")
        await dp.start_polling(bot)
    finally:
        await argonpay.stop()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
