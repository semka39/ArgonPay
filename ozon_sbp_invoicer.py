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

.env (опционально):
    OZON_INVOICE_URL=...   # URL страницы инвойса
    OZON_DEBUG_DIR=debug   # куда сохранять скриншот + HTML при ошибке

    # Антибот (страница "Похоже, нет соединения"):
    OZON_BROWSER_CHANNEL=           # пусто — встроенный Chromium; chromium (новый headless) / chrome / msedge
    OZON_STORAGE_STATE=ozon_state.json  # куки/localStorage: грузятся при старте, сохраняются после успеха
    OZON_PROXY=                     # http://user:pass@host:port (если IP сервера режется)
    OZON_BLOCK_RESOURCES=false      # true — блокировать картинки/шрифты/метрики (может ломать антибот)
    OZON_STEALTH=false              # true — старый init-скрипт подмены navigator.*
    OZON_USER_AGENT=                # пусто — родной UA браузера
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Coroutine, Optional

from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    Route,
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

DEFAULT_INVOICE_URL = os.getenv("OZON_INVOICE_URL")

# Куда складывать скриншот и HTML страницы, если сценарий упал
DEBUG_DIR = os.getenv("OZON_DEBUG_DIR", "debug")


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# По умолчанию — встроенный Chromium, как и раньше. Опционально: chromium (новый headless) / chrome / msedge.
BROWSER_CHANNEL = os.getenv("OZON_BROWSER_CHANNEL") or None
STORAGE_STATE = os.getenv("OZON_STORAGE_STATE") or None
PROXY = os.getenv("OZON_PROXY") or None
BLOCK_RESOURCES = _env_bool("OZON_BLOCK_RESOURCES", False)
STEALTH = _env_bool("OZON_STEALTH", False)
USER_AGENT = os.getenv("OZON_USER_AGENT") or None

# Признаки страницы антибот-челленджа
_CHALLENGE_MARKERS = ("Похоже, нет соединения", "fab_chlg")


class Bank(str, Enum):
    OZON = "ozon"
    SBER = "sber"
    TBANK = "tbank"
    VTB = "vtb"
    ALFA = "alfa"
    OTHER = "other"


# Текст, который отображается в карточке банка (используется для поиска элемента).
# В верстке между словами стоит неразрывный пробел (Ozon&nbsp;Банк) — поиск идёт
# по регулярке, где любой пробел заменён на [\s\u00a0]+, так что тут можно писать обычный.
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

OZON_BROWSER_OPTION_TEXT = "В Ozon Банк через браузер"

# Новый дизайн: поле суммы (money-input) приходит с классом "hide" и невидимо,
# пока не активировать блок ввода. Эти контейнеры кликаем по очереди.
_AMOUNT_ACTIVATORS = [
    ".editor .movableInputRoot",
    ".editor .label-absolute",
    ".editor",
]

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

# Типы ресурсов и URL, которые блокируем для ускорения
_BLOCKED_RESOURCES = {"image", "media", "font"}
_BLOCKED_URL_PATTERNS = [
    "analytics", "metrika", "sentry", "tracking",
    "google-analytics", "mc.yandex", "favicon"
]


class OzonSbpError(Exception):
    """Базовая ошибка модуля."""


@dataclass
class InvoiceResult:
    amount: float                  # исходная сумма
    amount_with_commission: float  # сумма с учётом комиссии банка
    bank: Bank
    payment_url: str               # итоговая ссылка на оплату


def _bank_title_regex(title: str) -> "re.Pattern[str]":
    """Регулярка для поиска названия банка: любой пробел == обычный или неразрывный."""
    parts = [re.escape(p) for p in title.split()]
    return re.compile(r"[\s\u00a0]+".join(parts), re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Основной класс
# --------------------------------------------------------------------------- #

class OzonSbpInvoicer:
    """
    Клиент для получения платёжной ссылки через страницу Ozon Bank Pay.
    """

    def __init__(
        self,
        invoice_url: str = DEFAULT_INVOICE_URL,
        headless: bool = False,
        timeout_ms: int = 30_000,
    ):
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

        launch_kwargs = {}
        if PROXY:
            launch_kwargs["proxy"] = {"server": PROXY}

        # Исходные флаги запуска (оптимизирующие флаги возвращены как были)
        args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--mute-audio",
            "--no-first-run",
            "--disable-background-networking",
            "--disable-component-update",
        ]

        if BROWSER_CHANNEL:
            launch_kwargs["channel"] = BROWSER_CHANNEL
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless, args=args, **launch_kwargs
            )
        except PlaywrightError as e:
            if not BROWSER_CHANNEL:
                raise
            logger.warning(
                "Не удалось запустить channel=%r (%s), запускаю встроенный Chromium без channel",
                BROWSER_CHANNEL,
                str(e).splitlines()[0] if str(e) else e,
            )
            launch_kwargs.pop("channel", None)
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless, args=args, **launch_kwargs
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
                "или передайте invoice_url явно."
            )
        if bank not in BANK_TITLES:
            raise OzonSbpError(f"Неизвестный банк: {bank!r}")
        if amount <= 0:
            raise OzonSbpError("Сумма должна быть положительной")

        ctx_kwargs = dict(
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
            # qr.nspk.ru может отдавать сертификат российского УЦ, которому Chromium не доверяет;
            # нам нужен только сам URL, поэтому ошибки TLS игнорируем.
            ignore_https_errors=True,
        )
        if USER_AGENT:
            ctx_kwargs["user_agent"] = USER_AGENT
        if STORAGE_STATE and os.path.exists(STORAGE_STATE):
            ctx_kwargs["storage_state"] = STORAGE_STATE
        context: BrowserContext = await self._browser.new_context(**ctx_kwargs)

        # Блокировка графики/метрик (по умолчанию выключена: ломает антибот-проверку)
        async def _route_filter(route: Route):
            req = route.request
            if req.resource_type in _BLOCKED_RESOURCES or any(b in req.url for b in _BLOCKED_URL_PATTERNS):
                await route.abort()
            else:
                await route.continue_()

        if BLOCK_RESOURCES:
            await context.route("**/*", _route_filter)
        if STEALTH:
            await context.add_init_script(_STEALTH_INIT_SCRIPT)
        page: Page = await context.new_page()

        try:
            payment_url = await self._run_flow(page, amount, bank)
            if STORAGE_STATE:
                try:
                    await context.storage_state(path=STORAGE_STATE)
                except Exception:
                    logger.exception("Не удалось сохранить storage_state")
        except OzonSbpError:
            await self._dump_debug(page, "error")
            raise
        except PlaywrightError as e:
            # Таймауты и прочие ошибки Playwright превращаем в OzonSbpError,
            # чтобы AgronPay.create_invoice их корректно перехватывал.
            await self._dump_debug(page, "playwright")
            raise OzonSbpError(f"Ошибка Playwright при создании счёта: {e}") from e
        finally:
            await context.close()

        return InvoiceResult(
            amount=amount,
            amount_with_commission=self.calc_commission(amount, bank),
            bank=bank,
            payment_url=payment_url,
        )

    # ------------------------------------------------------------------- #
    # Отладка
    # ------------------------------------------------------------------- #

    async def _dump_debug(self, page: Page, tag: str) -> None:
        """Сохраняет скриншот и HTML страницы, чтобы видеть, где застряли."""
        try:
            os.makedirs(DEBUG_DIR, exist_ok=True)
            base = os.path.join(DEBUG_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}")
            url = page.url
            await page.screenshot(path=base + ".png", full_page=True, timeout=5000)
            html = await page.content()
            with open(base + ".html", "w", encoding="utf-8") as f:
                f.write(html)
            logger.error("Сценарий упал. URL: %s | debug-файлы: %s.png/.html", url, base)
        except Exception:
            logger.exception("Не удалось сохранить debug-дамп страницы")

    # ------------------------------------------------------------------- #
    # Внутренняя логика взаимодействия со страницей
    # ------------------------------------------------------------------- #

    async def _run_flow(self, page: Page, amount: float, bank: Bank) -> str:
        logger.info("Открываю страницу инвойса: %s", self.invoice_url)
        # Заменено на domcontentloaded для ускорения загрузки
        await page.goto(self.invoice_url, wait_until="domcontentloaded", timeout=self.timeout_ms)

        # --- ввод суммы ---
        await self._wait_amount_input_ready(page)
        await self._enter_amount(page, _format_amount(amount))

        # --- чекбокс "компенсировать комиссию" ---
        await self._ensure_commission_checkbox(page, bank)
        await self._log_commission_text(page, amount, bank)

        # --- выбор банка ---
        bank_title = BANK_TITLES[bank]
        bank_item = page.get_by_test_id("bank-item").filter(has_text=_bank_title_regex(bank_title))
        await bank_item.first.wait_for(state="visible", timeout=self.timeout_ms)

        initial_url = page.url
        logger.info("Кликаю по банку: %s", bank_title)

        if bank == Bank.OZON:
            await self._click_bank_item(bank_item, page, initial_url)
            payment_url = await self._handle_ozon_browser_choice(page, initial_url)
        else:
            payment_url = await self._click_and_capture_first_url(
                page, initial_url, click_fn=lambda: bank_item.first.click()
            )

        logger.info("Получена ссылка на оплату (первый редирект): %s", payment_url)
        return payment_url

    async def _is_challenge_page(self, page: Page) -> bool:
        try:
            text = await page.locator("body").inner_text(timeout=2000)
        except PlaywrightError:
            return False
        return any(m in text for m in _CHALLENGE_MARKERS)

    async def _wait_amount_input_ready(self, page: Page) -> None:
        """
        Ждёт, пока страница прогрузится после редиректов и поле суммы
        появится в DOM (и, если получится, будет гидрировано).
        Если вместо формы показали антибот-страницу ("Похоже, нет соединения"),
        даёт ей шанс отработать и открывает ссылку инвойса заново до 3 раз.
        """
        for attempt in range(1, 4):
            try:
                await page.wait_for_selector(
                    '[data-testid="money-input"][data-hydrated]',
                    state="attached",
                    timeout=20_000,
                )
                return
            except PlaywrightTimeoutError:
                pass

            if await self._is_challenge_page(page):
                logger.warning("Антибот-страница Ozon (попытка %d/3), url=%s", attempt, page.url)
                await self._dump_debug(page, f"challenge{attempt}")
                # Перезагрузка sso.ozon.ru/redirect повторяет тот же зависший handshake,
                # поэтому открываем исходную ссылку инвойса заново.
                await asyncio.sleep(2)
                try:
                    await page.goto(self.invoice_url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                except PlaywrightError:
                    logger.warning("Повторный goto на инвойс не удался", exc_info=True)
                continue

            logger.warning("money-input без data-hydrated за 20с, продолжаю без него")
            break

        if await self._is_challenge_page(page):
            raise OzonSbpError(
                "Ozon показывает антибот-страницу ('Похоже, нет соединения'): "
                "не пройден челлендж. Смотри OZON_BROWSER_CHANNEL / OZON_STORAGE_STATE / OZON_PROXY"
            )
        await page.wait_for_selector(
            '[data-testid="money-input"]',
            state="attached",
            timeout=self.timeout_ms,
        )

    async def _enter_amount(self, page: Page, amount_str: str) -> None:
        """
        Вводит сумму. В новом дизайне input имеет класс "hide", поэтому:
          1) если он невидим — кликаем по блоку ввода, чтобы его показать;
          2) если всё равно невидим — фокусируем программно;
          3) печатаем через page.keyboard (работает и без видимости элемента).
        """
        amount_input = page.get_by_test_id("money-input")

        if not await amount_input.is_visible():
            for selector in _AMOUNT_ACTIVATORS:
                try:
                    await page.locator(selector).first.click(timeout=3000)
                except PlaywrightTimeoutError:
                    continue
                try:
                    await amount_input.wait_for(state="visible", timeout=2000)
                    break
                except PlaywrightTimeoutError:
                    continue

        if await amount_input.is_visible():
            await amount_input.click()
        else:
            logger.warning("money-input остался скрытым (class=hide), фокусирую программно")
            await amount_input.evaluate("el => el.focus()")

        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.type(amount_str, delay=20)

        value = await amount_input.evaluate("el => el.value")
        logger.info("В поле суммы значение: %r (ввели %r)", value, amount_str)

        got_digits = re.sub(r"\D", "", value or "")
        want_digits = re.sub(r"\D", "", amount_str)
        if not got_digits:
            raise OzonSbpError("Не удалось ввести сумму: поле осталось пустым")
        if got_digits != want_digits:
            logger.warning("Значение поля (%r) отличается от введённой суммы (%r)", value, amount_str)

    async def _ensure_commission_checkbox(self, page: Page, bank: Bank) -> None:
        """
        Отмечает "Я хочу компенсировать комиссию", чтобы получатель получил
        ровно unique_amount (иначе AgronPay не найдёт платёж в истории).
        Кликаем по label: сам input в новой верстке перекрыт .box.
        """
        label = page.get_by_test_id("obi-test-id-checkbox").first
        checkbox = label.locator('input[type="checkbox"]')

        try:
            await label.wait_for(state="visible", timeout=10_000)
        except PlaywrightTimeoutError:
            if bank == Bank.OZON:
                logger.warning("Чекбокс комиссии не найден (для Ozon Банка комиссии нет)")
                return
            raise OzonSbpError(
                "Не найден чекбокс компенсации комиссии — получатель получит сумму "
                "меньше unique_amount, и оплата не сопоставится"
            )

        if not await checkbox.is_checked():
            await label.click()
            if not await checkbox.is_checked():
                await checkbox.check(force=True)

        if not await checkbox.is_checked():
            raise OzonSbpError("Не удалось отметить чекбокс компенсации комиссии")

    async def _log_commission_text(self, page: Page, amount: float, bank: Bank) -> None:
        """Сверяет комиссию на странице с расчётной (только лог, на результат не влияет)."""
        try:
            text = await page.locator(".commission-text").first.inner_text(timeout=2000)
        except PlaywrightError:
            return
        m = re.search(r"(\d[\d\s\u00a0]*[,.]\d+)\s*₽", text)
        if not m:
            return
        page_commission = float(re.sub(r"[\s\u00a0]", "", m.group(1)).replace(",", "."))
        expected = round(amount * COMMISSION_RATES[bank], 2)
        if bank != Bank.OZON and abs(page_commission - expected) > 0.02:
            logger.warning(
                "Комиссия на странице (%.2f ₽) не совпадает с расчётной (%.2f ₽) — "
                "возможно, изменился тариф, проверь COMMISSION_RATES",
                page_commission,
                expected,
            )

    async def _click_bank_item(self, bank_item, page: Page, initial_url: str) -> None:
        """Клик по карточке банка с ретраем, если ничего не произошло за 0.5с."""
        await bank_item.first.click()
        # Ждём реакцию до 1.5с (уход со страницы или доп. экран), выходим сразу как только она есть
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if page.url != initial_url or await self._ozon_choice_visible(page):
                return
            await asyncio.sleep(0.1)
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
        # Редирект мог случиться ещё во время клика/ожидания в _click_bank_item,
        # поэтому смотрим на текущий URL, а не только ждём новое событие навигации.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if page.url != initial_url and not _is_bad_url(page.url):
                logger.info("Редирект уже произошёл, доп. экран не понадобился")
                return page.url
            if await self._ozon_choice_visible(page):
                option = page.get_by_text(OZON_BROWSER_OPTION_TEXT, exact=False)
                logger.info("Появился доп. экран выбора способа, кликаю '%s'", OZON_BROWSER_OPTION_TEXT)
                return await self._click_and_capture_first_url(
                    page, initial_url, click_fn=lambda: option.first.click()
                )
            await asyncio.sleep(0.1)

        logger.info("Доп. экран выбора способа не появился, жду редирект напрямую")
        return await self._click_and_capture_first_url(page, initial_url, click_fn=None)

    async def _click_and_capture_first_url(
        self,
        page: Page,
        initial_url: str,
        click_fn: Optional[Callable[[], Coroutine]] = None,
    ) -> str:
        loop = asyncio.get_event_loop()
        result: "asyncio.Future[str]" = loop.create_future()

        # Последний «настоящий» URL навигации главного фрейма (включая хопы редиректа
        # и заголовки Location). Нужен, потому что если цепочка заканчивается на
        # диплинке (sberbankonline://, bank100000000111:// и т.п.), Chromium не может
        # его открыть и коммитит chrome-error://chromewebdata/ — а реальный URL теряется.
        last_real: dict[str, Optional[str]] = {"url": None}

        def _remember(url: Optional[str]) -> None:
            if url and url != initial_url and not _is_bad_url(url):
                last_real["url"] = url

        def on_request(req) -> None:
            try:
                if req.is_navigation_request() and req.frame == page.main_frame:
                    _remember(req.url)
            except Exception:
                pass

        def on_response(resp) -> None:
            try:
                if 300 <= resp.status < 400:
                    _remember(resp.headers.get("location"))
            except Exception:
                pass

        def on_frame_navigated(frame) -> None:
            if frame != page.main_frame or frame.url == initial_url or result.done():
                return
            if _is_bad_url(frame.url):
                if last_real["url"]:
                    logger.info(
                        "Навигация закончилась на %s, беру последний реальный URL: %s",
                        frame.url, last_real["url"],
                    )
                    result.set_result(last_real["url"])
                return
            result.set_result(frame.url)

        def on_popup(popup_page: Page) -> None:
            if not result.done() and not _is_bad_url(popup_page.url):
                result.set_result(popup_page.url)

        context = page.context
        page.on("request", on_request)
        page.on("response", on_response)
        page.on("framenavigated", on_frame_navigated)
        context.on("page", on_popup)

        try:
            if click_fn is not None:
                await click_fn()
            elif page.url != initial_url and not _is_bad_url(page.url):
                # Навигация успела пройти до подписки на события
                return page.url

            try:
                return await asyncio.wait_for(asyncio.shield(result), timeout=0.5)
            except asyncio.TimeoutError:
                pass

            if not result.done() and click_fn is not None:
                logger.info("Реакции на клик не было за 0.5с, кликаю ещё раз")
                await click_fn()

            try:
                return await asyncio.wait_for(result, timeout=self.timeout_ms / 1000)
            except asyncio.TimeoutError:
                raise OzonSbpError("Не дождались редиректа на страницу оплаты (timeout)")
        finally:
            page.remove_listener("request", on_request)
            page.remove_listener("response", on_response)
            page.remove_listener("framenavigated", on_frame_navigated)
            context.remove_listener("page", on_popup)


def _is_bad_url(url: str) -> bool:
    """URL, который не является результатом (страница ошибки Chromium / пустая)."""
    return url.startswith("chrome-error://") or url in ("about:blank", "")


def _format_amount(amount: float) -> str:
    """Форматирует сумму в строку без лишних нулей после запятой."""
    if float(amount).is_integer():
        return str(int(amount))
    return f"{amount:.2f}".rstrip("0").rstrip(".")


# --------------------------------------------------------------------------- #
# Функция-обёртка для разового вызова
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


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    async def _demo():
        result = await create_invoice(500, Bank.SBER, headless=False)
        print(result)

    asyncio.run(_demo())