"""
ozon_sbp_invoicer.py

Асинхронный модуль для получения ссылки на оплату (SBP) через страницу
Ozon Bank Pay с помощью Playwright.

Использование:

    import asyncio
    from ozon_sbp_invoicer import OzonSbpInvoicer, Bank, create_invoice

    # Вариант 1: разовый вызов (сам открывает и закрывает браузер)
    async def main():
        result = await create_invoice(500, Bank.SBER)
        print(result.payment_url, result.amount_with_commission)

    asyncio.run(main())

    # Вариант 2: держим браузер открытым и делаем несколько запросов подряд
    # (быстрее, если счетов много)
    async def main():
        async with OzonSbpInvoicer() as invoicer:
            r1 = await invoicer.create_invoice(500, Bank.OZON)
            r2 = await invoicer.create_invoice(1000, Bank.TBANK)
            print(r1, r2)

    asyncio.run(main())

Требования:
    pip install playwright
    playwright install chromium
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Coroutine, Optional

from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
)

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger("ozon_sbp_invoicer")


# --------------------------------------------------------------------------- #
# Константы / справочники
# --------------------------------------------------------------------------- #

# URL инвойса — персональная ссылка вашего Ozon Банк аккаунта, читается из
# .env (OZON_INVOICE_URL). Не хардкодьте её в коде — если репозиторий
# публичный, эта ссылка позволяет любому создавать переводы вам на счёт.
# Как получить свою ссылку — см. README.md.
DEFAULT_INVOICE_URL = os.getenv("OZON_INVOICE_URL")


class Bank(str, Enum):
    OZON = "ozon"
    SBER = "sber"
    TBANK = "tbank"
    VTB = "vtb"
    ALFA = "alfa"
    OTHER = "other"


# Текст, который отображается в карточке банка (используется для поиска элемента)
BANK_TITLES: dict[Bank, str] = {
    Bank.OZON: "Ozon Банк",
    Bank.SBER: "Сбербанк",
    Bank.TBANK: "Т-Банк",
    Bank.VTB: "Банк ВТБ",
    Bank.ALFA: "АЛЬФА-БАНК",
    Bank.OTHER: "Другой банк",
}

# Комиссия по банкам: у Ozon Банка — 0%, у остальных — 1.9%
COMMISSION_RATES: dict[Bank, float] = {
    Bank.OZON: 0.0,
    Bank.SBER: 0.019,
    Bank.TBANK: 0.019,
    Bank.VTB: 0.019,
    Bank.ALFA: 0.019,
    Bank.OTHER: 0.019,
}

# При выборе Ozon Банка иногда появляется доп. экран с выбором способа
# открытия (приложение / браузер). Нужно кликнуть именно этот пункт.
OZON_BROWSER_OPTION_TEXT = "В Ozon Банк через браузер"

# Ozon детектит headless-Chromium и в этом режиме может не отдавать нормальный
# редирект. Этот скрипт маскирует типичные признаки автоматизации.
_STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
window.chrome = window.chrome || { runtime: {} };
Object.defineProperty(navigator, 'languages', { get: () => ['ru-RU', 'ru'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
"""

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class OzonSbpError(Exception):
    """Базовая ошибка модуля."""


@dataclass
class InvoiceResult:
    amount: float                  # исходная сумма
    amount_with_commission: float  # сумма с учётом комиссии банка
    bank: Bank
    payment_url: str               # итоговая ссылка на оплату


# --------------------------------------------------------------------------- #
# Основной класс
# --------------------------------------------------------------------------- #

class OzonSbpInvoicer:
    """
    Клиент для получения платёжной ссылки через страницу Ozon Bank Pay.

    Можно использовать как async context manager (рекомендуется, если нужно
    сделать несколько запросов — браузер переиспользуется), либо вызывать
    start()/close() вручную.
    """

    def __init__(
        self,
        invoice_url: str = DEFAULT_INVOICE_URL,
        headless: bool = False,
        timeout_ms: int = 30_000,
    ):
        # ВАЖНО: Ozon детектит headless-Chromium и в этом режиме редирект
        # после выбора банка может не срабатывать. По умолчанию headless=False.
        # Если нужен headless (например на сервере) — используй Xvfb
        # (виртуальный дисплей) вместо headless=True, это надёжнее.
        self.invoice_url = invoice_url
        self.headless = headless
        self.timeout_ms = timeout_ms

        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None

    async def __aenter__(self) -> "OzonSbpInvoicer":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        if self._browser is not None:
            return
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
            ],
        )

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None

    @staticmethod
    def calc_commission(amount: float, bank: Bank) -> float:
        rate = COMMISSION_RATES[bank]
        return round(amount * (1 + rate), 2)

    async def create_invoice(self, amount: float, bank: Bank) -> InvoiceResult:
        """
        Открывает страницу инвойса, вводит сумму, выбирает банк и возвращает
        ссылку на оплату вместе с суммой, скорректированной на комиссию.
        """
        if self._browser is None:
            raise OzonSbpError(
                "Браузер не запущен. Используйте 'async with OzonSbpInvoicer()' "
                "или вызовите await invoicer.start() перед create_invoice()."
            )
        if not self.invoice_url:
            raise OzonSbpError(
                "Не задан URL инвойса. Укажите его в .env (OZON_INVOICE_URL) "
                "или передайте invoice_url явно — см. README.md, раздел "
                "'Как получить свою ссылку на инвойс'."
            )
        if bank not in BANK_TITLES:
            raise OzonSbpError(f"Неизвестный банк: {bank!r}")
        if amount <= 0:
            raise OzonSbpError("Сумма должна быть положительной")

        context: BrowserContext = await self._browser.new_context(
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
            user_agent=_DEFAULT_USER_AGENT,
        )
        await context.add_init_script(_STEALTH_INIT_SCRIPT)
        page: Page = await context.new_page()

        try:
            payment_url = await self._run_flow(page, amount, bank)
        finally:
            await context.close()

        return InvoiceResult(
            amount=amount,
            amount_with_commission=self.calc_commission(amount, bank),
            bank=bank,
            payment_url=payment_url,
        )

    # ------------------------------------------------------------------- #
    # Внутренняя логика взаимодействия со страницей
    # ------------------------------------------------------------------- #

    async def _run_flow(self, page: Page, amount: float, bank: Bank) -> str:
        logger.info("Открываю страницу инвойса: %s", self.invoice_url)
        await page.goto(self.invoice_url, wait_until="networkidle", timeout=self.timeout_ms)

        # --- ввод суммы ---
        amount_input = page.get_by_test_id("money-input")
        await amount_input.wait_for(state="visible", timeout=self.timeout_ms)
        await amount_input.click()
        # На всякий случай очищаем поле перед вводом
        await amount_input.fill("")
        amount_str = _format_amount(amount)
        await amount_input.type(amount_str, delay=30)

        # --- чекбокс согласия ---
        checkbox = page.locator('[data-testid="obi-test-id-checkbox"] input[type="checkbox"]')
        await checkbox.wait_for(state="visible", timeout=self.timeout_ms)
        if not await checkbox.is_checked():
            await checkbox.check(force=True)

        # --- выбор банка ---
        bank_title = BANK_TITLES[bank]
        bank_item = page.locator('[data-testid="bank-item"]').filter(has_text=bank_title)
        await bank_item.first.wait_for(state="visible", timeout=self.timeout_ms)

        initial_url = page.url
        logger.info("Кликаю по банку: %s", bank_title)

        if bank == Bank.OZON:
            # Клик по Ozon Банку обычно открывает модалку выбора способа,
            # а не сразу редиректит — поэтому здесь просто кликаем с ретраем.
            await self._click_bank_item(bank_item, page, initial_url)
            payment_url = await self._handle_ozon_browser_choice(page, initial_url)
        else:
            # Для остальных банков клик сразу ведёт к редиректу — ловим
            # именно первый переход, не дожидаясь последующей цепочки.
            payment_url = await self._click_and_capture_first_url(
                page, initial_url, click_fn=lambda: bank_item.first.click()
            )

        logger.info("Получена ссылка на оплату (первый редирект): %s", payment_url)
        return payment_url

    async def _click_bank_item(self, bank_item, page: Page, initial_url: str) -> None:
        """Клик по карточке банка с ретраем, если ничего не произошло за 0.5с."""
        await bank_item.first.click()
        await asyncio.sleep(0.5)
        if page.url == initial_url and not await self._ozon_choice_visible(page):
            logger.info("Похоже первый клик по банку не сработал, кликаю ещё раз")
            await bank_item.first.click()

    async def _ozon_choice_visible(self, page: Page) -> bool:
        """Проверяет, появился ли уже доп. экран выбора способа для Ozon Банка."""
        try:
            option = page.get_by_text(OZON_BROWSER_OPTION_TEXT, exact=False)
            return await option.first.is_visible()
        except Exception:
            return False

    async def _handle_ozon_browser_choice(self, page: Page, initial_url: str) -> str:
        """
        После клика по Ozon Банку появляется нижняя шторка с выбором способа
        открытия (в приложении / в браузере). Кликаем "В Ozon Банк через
        браузер" и ловим первый редирект именно от этого клика.
        Если шторка почему-то не появилась — просто ждём редирект напрямую
        (без клика), на случай если он уже начался раньше.
        """
        try:
            option = page.get_by_text(OZON_BROWSER_OPTION_TEXT, exact=False)
            await option.first.wait_for(state="visible", timeout=5000)
            logger.info("Появился доп. экран выбора способа, кликаю '%s'", OZON_BROWSER_OPTION_TEXT)
            return await self._click_and_capture_first_url(
                page, initial_url, click_fn=lambda: option.first.click()
            )
        except PlaywrightTimeoutError:
            logger.info("Доп. экран выбора способа не появился, жду редирект напрямую")
            return await self._click_and_capture_first_url(page, initial_url, click_fn=None)

    async def _click_and_capture_first_url(
        self,
        page: Page,
        initial_url: str,
        click_fn: Optional[Callable[[], Coroutine]] = None,
    ) -> str:
        """
        Кликает (если передан click_fn) и возвращает URL САМОГО ПЕРВОГО
        перехода — не дожидаясь дальнейшей цепочки редиректов, которых
        после этого обычно идёт ещё несколько. Ловит и обычную навигацию
        текущей вкладки, и открытие нового таба (popup), смотря что
        случится раньше.
        """
        loop = asyncio.get_event_loop()
        result: "asyncio.Future[str]" = loop.create_future()

        def on_frame_navigated(frame) -> None:
            if frame == page.main_frame and frame.url != initial_url and not result.done():
                result.set_result(frame.url)

        def on_popup(popup_page: Page) -> None:
            if not result.done():
                result.set_result(popup_page.url)

        context = page.context
        page.on("framenavigated", on_frame_navigated)
        context.on("page", on_popup)

        try:
            if click_fn is not None:
                await click_fn()

            # Первая короткая попытка — вдруг редирект уже произошёл
            try:
                return await asyncio.wait_for(asyncio.shield(result), timeout=0.5)
            except asyncio.TimeoutError:
                pass

            # Реакции не было — если кликали, пробуем кликнуть ещё раз
            if not result.done() and click_fn is not None:
                logger.info("Реакции на клик не было за 0.5с, кликаю ещё раз")
                await click_fn()

            try:
                return await asyncio.wait_for(result, timeout=self.timeout_ms / 1000)
            except asyncio.TimeoutError:
                raise OzonSbpError("Не дождались редиректа на страницу оплаты (timeout)")
        finally:
            page.remove_listener("framenavigated", on_frame_navigated)
            context.remove_listener("page", on_popup)


def _format_amount(amount: float) -> str:
    """Форматирует сумму в строку без лишних нулей после запятой."""
    if float(amount).is_integer():
        return str(int(amount))
    return f"{amount:.2f}".rstrip("0").rstrip(".")


# --------------------------------------------------------------------------- #
# Функция-обёртка для разового вызова без ручного управления браузером
# --------------------------------------------------------------------------- #

async def create_invoice(
    amount: float,
    bank: Bank,
    invoice_url: str = DEFAULT_INVOICE_URL,
    headless: bool = True,
) -> InvoiceResult:
    """Удобная функция для одноразового вызова (сама открывает/закрывает браузер)."""
    async with OzonSbpInvoicer(invoice_url=invoice_url, headless=headless) as invoicer:
        return await invoicer.create_invoice(amount, bank)


# --------------------------------------------------------------------------- #
# Пример использования при прямом запуске
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    async def _demo():
        result = await create_invoice(500, Bank.SBER, headless=False)
        print(result)

    asyncio.run(_demo())