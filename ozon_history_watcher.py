from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence

from playwright.async_api import (
    async_playwright,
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

logger = logging.getLogger("ozon_history_watcher")

FINANCE_URL = "https://finance.ozon.ru/lk/operations"

DEFAULT_SESSION_FILE = os.getenv("OZON_SESSION_FILE", "ozon_session.json")
DEFAULT_PROFILE_DIR = os.getenv("OZON_PROFILE_DIR", "firefox_profile")
DEFAULT_PIN_CODE = os.getenv("OZON_PIN_CODE")
DEFAULT_DB_FILE = os.getenv("OZON_TRANSACTIONS_DB", "ozon_transactions.db")
DEFAULT_GROUPS = ("Сегодня", "Вчера")

# Максимальное время непрерывной работы одного процесса браузера (если счета идут потоком).
BROWSER_MAX_UPTIME = float(os.getenv("OZON_BROWSER_MAX_UPTIME", 6 * 60 * 60))
# Через сколько секунд без активных счетов закрывать браузер.
IDLE_CLOSE_DELAY = float(os.getenv("OZON_IDLE_CLOSE_DELAY", 60.0))
# Пауза перед повтором, если не удалось залогиниться.
LOGIN_RETRY_DELAY = float(os.getenv("OZON_LOGIN_RETRY_DELAY", 60.0))

_BLOCKED_RESOURCES = {"image", "font", "media"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    id          INTEGER PRIMARY KEY,
    "group"     TEXT NOT NULL,
    title       TEXT NOT NULL,
    amount      REAL NOT NULL,
    amount_text TEXT NOT NULL,
    description TEXT NOT NULL,
    is_incoming INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS active_invoices (
    invoice_id TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
"""

_SCRAPE_JS = r"""
() => {
    const root = document.querySelector('[data-testid="mobile-history"] .virtual-list-inner');
    if (!root) return [];

    const nodes = Array.from(root.querySelectorAll('[data-testid="history-wrapper"]'));

    const parsed = nodes.map(node => {
        const style = node.getAttribute('style') || '';
        const dateDiv = node.querySelector('[data-testid="operation-date"]');
        let offset = 0;
        if (dateDiv) {
            const m = style.match(/margin-top:\s*(-?\d+(?:\.\d+)?)px/);
            offset = m ? parseFloat(m[1]) : 0;
        } else {
            const m = style.match(/(?:^|;)\s*top:\s*(-?\d+(?:\.\d+)?)px/);
            offset = m ? parseFloat(m[1]) : 0;
        }
        return { node, offset, isDivider: !!dateDiv };
    });

    parsed.sort((a, b) => a.offset - b.offset);

    const result = [];
    let currentGroup = null;

    for (const { node, isDivider } of parsed) {
        if (isDivider) {
            const dateDiv = node.querySelector('[data-testid="operation-date"]');
            currentGroup = (dateDiv.textContent || '').trim();
            continue;
        }
        const op = node.querySelector('[data-testid="history-operation-item"]');
        if (!op) continue;

        const title = (op.querySelector('[data-testid="title"]')?.textContent || '').trim();
        const amountEl = op.querySelector('.amount');
        const amountText = (amountEl?.textContent || '').trim();
        const incoming = amountEl ? amountEl.classList.contains('incoming') : null;
        const description = (op.querySelector('[data-testid="description"]')?.textContent || '').trim();

        result.push({
            group: currentGroup,
            title,
            amountText,
            incoming,
            description,
        });
    }

    return result;
}
"""


class OzonHistoryWatcherError(Exception):
    """Базовая ошибка модуля."""


@dataclass
class Transaction:
    group: str
    title: str
    amount: float
    amount_text: str
    description: str
    is_incoming: bool

    @property
    def key(self) -> tuple:
        return (self.group, self.title, self.amount_text, self.description)


# --------------------------------------------------------------------------- #
# Функции управления из внешнего кода (argonpay-api)
# --------------------------------------------------------------------------- #

def _connect_db(db_file: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(_SCHEMA)
    return conn


def register_active_invoice(
    invoice_id: str,
    ttl_seconds: float = 1200.0,
    db_file: str = DEFAULT_DB_FILE,
) -> None:
    """Регистрирует активный счёт: воркер поднимет браузер и будет следить за оплатой."""
    conn = _connect_db(db_file)
    try:
        with conn:
            conn.execute(
                "INSERT INTO active_invoices (invoice_id, expires_at) VALUES (?, ?) "
                "ON CONFLICT(invoice_id) DO UPDATE SET expires_at = excluded.expires_at",
                (str(invoice_id), time.time() + ttl_seconds),
            )
    finally:
        conn.close()


def unregister_active_invoice(
    invoice_id: str,
    db_file: str = DEFAULT_DB_FILE,
) -> None:
    """Удаляет счёт после оплаты/отмены. Когда счетов не останется, браузер закроется."""
    if not os.path.exists(db_file):
        return
    conn = _connect_db(db_file)
    try:
        with conn:
            conn.execute(
                "DELETE FROM active_invoices WHERE invoice_id = ?",
                (str(invoice_id),),
            )
    finally:
        conn.close()


def request_manual_check(db_file: str = DEFAULT_DB_FILE) -> None:
    """Просит работающий сервис выполнить разовую проверку истории прямо сейчас."""
    conn = _connect_db(db_file)
    try:
        with conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('manual_check_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(time.time()),),
            )
    finally:
        conn.close()


def read_transactions(
    db_file: str = DEFAULT_DB_FILE,
    groups: Sequence[str] = DEFAULT_GROUPS,
    max_age_seconds: Optional[float] = None,
) -> List[dict]:
    if not os.path.exists(db_file):
        raise OzonHistoryWatcherError(
            f"Файл БД {db_file!r} не найден. Убедись, что ozon_history_watcher.py запущен."
        )

    if not groups:
        return []

    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA busy_timeout=5000")

        if max_age_seconds is not None:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'updated_at'"
            ).fetchone()
            updated_at = float(row[0]) if row else 0.0
            age = time.time() - updated_at
            if age > max_age_seconds:
                raise OzonHistoryWatcherError(f"Данные устарели ({age:.0f}с).")

        placeholders = ",".join("?" for _ in groups)
        rows = conn.execute(
            f'SELECT "group", title, amount, amount_text, description, is_incoming '
            f'FROM transactions WHERE "group" IN ({placeholders})',
            tuple(groups),
        ).fetchall()
    finally:
        conn.close()

    return [
        {
            "group": r[0],
            "title": r[1],
            "amount": r[2],
            "amount_text": r[3],
            "description": r[4],
            "is_incoming": bool(r[5]),
        }
        for r in rows
    ]


# --------------------------------------------------------------------------- #
# Основной класс воркера
# --------------------------------------------------------------------------- #

class OzonHistoryWatcher:
    def __init__(
        self,
        session_file: str = DEFAULT_SESSION_FILE,
        profile_dir: str = DEFAULT_PROFILE_DIR,
        pin_code: Optional[str] = DEFAULT_PIN_CODE,
        groups: Sequence[str] = DEFAULT_GROUPS,
        poll_interval: float = 10.0,
        idle_check_interval: float = 2.0,
        idle_close_delay: float = IDLE_CLOSE_DELAY,
        headless: bool = True,
        timeout_ms: int = 20_000,
        db_file: Optional[str] = DEFAULT_DB_FILE,
    ):
        self.session_file = session_file
        self.profile_dir = profile_dir
        self.pin_code = pin_code
        self.groups = tuple(groups)
        self.poll_interval = poll_interval
        self.idle_check_interval = idle_check_interval
        self.idle_close_delay = idle_close_delay
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.db_file = db_file

        self._playwright: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._db_conn: Optional[sqlite3.Connection] = None

        self._transactions: List[Transaction] = []
        self._lock = asyncio.Lock()
        self._ready_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._manual_signal_pending = False
        self._poll_task: Optional[asyncio.Task] = None
        self._closed = False

        self._browser_started_at = 0.0
        self._last_active_at = 0.0
        self._login_backoff_until = 0.0

    async def __aenter__(self) -> "OzonHistoryWatcher":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        if not os.path.exists(self.profile_dir) and not os.path.exists(self.session_file):
            raise OzonHistoryWatcherError(
                f"Нет ни профиля {self.profile_dir!r}, ни файла сессии {self.session_file!r}."
            )

        self._open_db()
        self._playwright = await async_playwright().start()
        self._ready_event.set()

        logger.info("Воркер запущен в режиме ожидания активных счетов (браузер выключен).")
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def close(self) -> None:
        self._closed = True
        self._wake_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
            self._poll_task = None

        async with self._lock:
            await self._close_browser()

        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
        if self._db_conn is not None:
            self._db_conn.close()
            self._db_conn = None

    async def wait_ready(self, timeout: Optional[float] = None) -> None:
        await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)

    def trigger_manual_check(self) -> None:
        """Немедленно будит воркер для разовой проверки (вызывается по SIGUSR1 или из кода)."""
        self._manual_signal_pending = True
        self._wake_event.set()

    def get_transactions(self, groups: Optional[Sequence[str]] = None) -> List[Transaction]:
        wanted = tuple(groups) if groups is not None else self.groups
        return [t for t in self._transactions if t.group in wanted]

    # ------------------------------------------------------------------- #
    # Жизненный цикл браузера (persistent context)
    # ------------------------------------------------------------------- #

    async def _launch_browser(self) -> None:
        is_first_run = not os.path.exists(self.profile_dir)

        self._context = await self._playwright.firefox.launch_persistent_context(
            user_data_dir=self.profile_dir,
            headless=self.headless,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
            reduced_motion="reduce",
        )
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()

        async def _block_media(route):
            if route.request.resource_type in _BLOCKED_RESOURCES:
                await route.abort()
            else:
                await route.continue_()

        await self._page.route("**/*", _block_media)

        if is_first_run and os.path.exists(self.session_file):
            await self._import_session_from_json()

        self._browser_started_at = time.time()

    async def _import_session_from_json(self) -> None:
        """Один раз переносит куки и localStorage из ozon_session.json в профиль браузера."""
        logger.info("Импортирую сессию из %s в профиль %s...", self.session_file, self.profile_dir)
        with open(self.session_file, "r", encoding="utf-8") as f:
            state = json.load(f)

        cookies = state.get("cookies", [])
        if cookies:
            await self._context.add_cookies(cookies)

        for origin_data in state.get("origins", []):
            origin = origin_data.get("origin")
            ls_items = origin_data.get("localStorage", [])
            if not origin or not ls_items:
                continue
            try:
                await self._page.goto(origin, wait_until="domcontentloaded", timeout=self.timeout_ms)
                await self._page.evaluate(
                    """(items) => {
                        for (const { name, value } of items) {
                            localStorage.setItem(name, value);
                        }
                    }""",
                    ls_items,
                )
            except Exception:
                logger.warning("Не удалось импортировать localStorage для %s", origin)

    async def _close_browser(self) -> None:
        self._page = None
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                logger.debug("Ошибка при закрытии контекста", exc_info=True)
            self._context = None
        self._browser_started_at = 0.0

    async def _ensure_browser_ready(self) -> None:
        now = time.time()
        need_restart = (
            self._context is not None
            and self._browser_started_at > 0
            and (now - self._browser_started_at) >= BROWSER_MAX_UPTIME
        )
        if need_restart:
            logger.info("Достигнут лимит непрерывной работы браузера, перезапускаю...")
            await self._close_browser()

        if self._context is None or self._page is None or self._page.is_closed():
            await self._close_browser()
            await self._launch_browser()
            await self._open_and_ensure_logged_in(already_navigated=False)
            return

        if await self._is_on_signin_screen():
            logger.info("Обнаружен экран ввода пин-кода, вхожу заново...")
            await self._open_and_ensure_logged_in(already_navigated=True)

    # ------------------------------------------------------------------- #
    # Основной цикл
    # ------------------------------------------------------------------- #

    async def _sleep_or_wake(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        self._wake_event.clear()

    async def _poll_loop(self) -> None:
        while not self._closed:
            try:
                active_count = self._get_active_invoices_count()
                manual_requested = self._manual_signal_pending or self._consume_manual_check_flag()
                self._manual_signal_pending = False
                need_check = active_count > 0 or manual_requested

                if need_check:
                    if time.time() < self._login_backoff_until:
                        await self._sleep_or_wake(self.idle_check_interval)
                        continue

                    try:
                        async with self._lock:
                            if self._context is None:
                                reason = (
                                    f"активных счетов: {active_count}"
                                    if active_count > 0
                                    else "ручная проверка"
                                )
                                logger.info("Запускаю браузер (%s)...", reason)
                            await self._ensure_browser_ready()
                            await self._scrape_locked()
                            self._last_active_at = time.time()
                    except Exception:
                        logger.exception(
                            "Ошибка при работе с браузером, пауза %.0f сек",
                            LOGIN_RETRY_DELAY,
                        )
                        self._login_backoff_until = time.time() + LOGIN_RETRY_DELAY
                        async with self._lock:
                            await self._close_browser()

                    await self._sleep_or_wake(
                        self.poll_interval if active_count > 0 else self.idle_check_interval
                    )
                else:
                    if (
                        self._context is not None
                        and (time.time() - self._last_active_at) >= self.idle_close_delay
                    ):
                        async with self._lock:
                            if self._get_active_invoices_count() == 0:
                                logger.info("Активных счетов нет — закрываю браузер.")
                                await self._close_browser()
                    await self._sleep_or_wake(self.idle_check_interval)

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Неожиданная ошибка в цикле воркера")
                await self._sleep_or_wake(self.idle_check_interval)

    # ------------------------------------------------------------------- #
    # Работа с БД
    # ------------------------------------------------------------------- #

    def _open_db(self) -> None:
        if not self.db_file:
            return
        self._db_conn = _connect_db(self.db_file)

    def _get_active_invoices_count(self) -> int:
        if self._db_conn is None:
            return 0
        now = time.time()
        try:
            with self._db_conn:
                self._db_conn.execute("DELETE FROM active_invoices WHERE expires_at <= ?", (now,))
                row = self._db_conn.execute("SELECT COUNT(*) FROM active_invoices").fetchone()
                return int(row[0]) if row else 0
        except sqlite3.Error:
            logger.exception("Ошибка чтения active_invoices")
            return 0

    def _consume_manual_check_flag(self) -> bool:
        if self._db_conn is None:
            return False
        try:
            row = self._db_conn.execute(
                "SELECT value FROM meta WHERE key = 'manual_check_at'"
            ).fetchone()
            if not row:
                return False
            with self._db_conn:
                self._db_conn.execute("DELETE FROM meta WHERE key = 'manual_check_at'")
            return True
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------------- #
    # Логин и парсинг
    # ------------------------------------------------------------------- #

    async def _open_and_ensure_logged_in(self, already_navigated: bool = False) -> None:
        page = self._page
        if not already_navigated:
            logger.info("Открываю %s", FINANCE_URL)
            await page.goto(FINANCE_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)

        if await self._is_on_signin_screen():
            await self._enter_pin_code()
            await self._ensure_on_operations_page()

        try:
            await page.locator('[data-testid="operation-history"]').wait_for(
                state="visible", timeout=self.timeout_ms
            )
        except PlaywrightTimeoutError:
            raise OzonHistoryWatcherError(
                "Не дождались появления списка операций после логина."
            )

        try:
            await page.add_style_tag(
                content="*, *::before, *::after { animation: none !important; transition: none !important; }"
            )
        except Exception:
            pass

    async def _is_on_signin_screen(self) -> bool:
        page = self._page
        if page is None or page.is_closed():
            return False
        if "auth/signin" in page.url:
            return True
        try:
            return await page.locator('[data-testid="pincode-form-desktop"]').count() > 0
        except Exception:
            return False

    async def _ensure_on_operations_page(self) -> None:
        page = self._page
        if page.url.rstrip("/").endswith("/lk/operations"):
            return
        logger.info("Переход на %s после ввода кода...", FINANCE_URL)
        await page.goto(FINANCE_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)

    async def _enter_pin_code(self) -> None:
        if not self.pin_code:
            raise OzonHistoryWatcherError(
                "Ozon просит код-пароль, но OZON_PIN_CODE не задан (укажи его в .env)"
            )

        page = self._page
        pin_str = str(self.pin_code)
        logger.info("Ввожу код-пароль...")

        pin_input = page.locator('[data-testid="pincode-input"]')
        await pin_input.wait_for(state="visible", timeout=self.timeout_ms)

        # Ждём прогрузки скриптов страницы, чтобы ввод не ушёл до гидрации React
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except PlaywrightTimeoutError:
            pass

        error_locator = page.locator('[data-testid="pincode-error"]')
        history_locator = page.locator('[data-testid="operation-history"]')

        # До 3 попыток ввода, если JS ещё не успел подхватить обработчики
        for attempt in range(1, 4):
            if await history_locator.is_visible() or "/auth/signin" not in page.url:
                return

            try:
                await pin_input.click(timeout=3000)
            except PlaywrightTimeoutError:
                await pin_input.focus()

            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
            await asyncio.sleep(0.2)

            await page.keyboard.type(pin_str, delay=120)

            try:
                await asyncio.wait_for(
                    self._wait_for_first(
                        [
                            history_locator.wait_for(state="visible", timeout=6000),
                            page.wait_for_function(
                                "() => !location.pathname.includes('/auth/signin')",
                                timeout=6000,
                            ),
                        ]
                    ),
                    timeout=7,
                )
                return
            except (asyncio.TimeoutError, PlaywrightTimeoutError):
                # Проверяем, не появилась ли явная ошибка на странице
                if await error_locator.count() > 0:
                    error_text = (await error_locator.inner_text()).strip()
                    if error_text:
                        raise OzonHistoryWatcherError(f"Ошибка при вводе пина: {error_text}")

                val = ""
                try:
                    val = await pin_input.input_value(timeout=1000)
                except Exception:
                    pass
                logger.warning(
                    "Попытка ввода пина %d/3 не дала перехода (url=%s, len(value)=%d)",
                    attempt,
                    page.url,
                    len(val),
                )
                await asyncio.sleep(1.0)

        # Если все 3 попытки не сработали — пишем в лог кусок текста со страницы, чтобы увидеть баннер/капчу
        snippet = ""
        try:
            body_text = await page.locator("body").inner_text(timeout=2000)
            snippet = " ".join(body_text.split())[:200]
        except Exception:
            pass
        raise OzonHistoryWatcherError(
            f"Не удалось войти по коду-паролю (url={page.url}). Текст на странице: {snippet!r}"
        )

    @staticmethod
    async def _wait_for_first(coros) -> None:
        tasks = [asyncio.ensure_future(c) for c in coros]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            exc = t.exception()
            if exc is None:
                return
        raise list(done)[0].exception()

    async def _scrape_locked(self) -> None:
        if self._page is None or self._page.is_closed():
            return
        try:
            raw_items = await self._page.evaluate(_SCRAPE_JS)
        except Exception:
            logger.exception("Не удалось прочитать список операций из DOM")
            return

        transactions: List[Transaction] = []
        for item in raw_items:
            group = item.get("group") or ""
            amount_text = item.get("amountText") or ""
            incoming = bool(item.get("incoming"))
            amount = _parse_amount(amount_text)
            if not incoming:
                amount = -amount

            transactions.append(
                Transaction(
                    group=group,
                    title=item.get("title") or "",
                    amount=amount,
                    amount_text=amount_text,
                    description=item.get("description") or "",
                    is_incoming=incoming,
                )
            )

        self._transactions = transactions
        logger.info("Скрап обновлён: %d операций", len(transactions))
        for t in self.get_transactions():
            logger.info("[%s] %+.2f ₽ | %s | %s", t.group, t.amount, t.title, t.description)
        self._save_transactions_to_db()

    def _save_transactions_to_db(self) -> None:
        if self._db_conn is None:
            return
        rows = [
            (t.group, t.title, t.amount, t.amount_text, t.description, int(t.is_incoming))
            for t in self._transactions
        ]
        try:
            with self._db_conn:
                self._db_conn.execute("DELETE FROM transactions")
                self._db_conn.executemany(
                    'INSERT INTO transactions ("group", title, amount, amount_text, description, is_incoming) '
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )
                self._db_conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('updated_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(time.time()),),
                )
        except sqlite3.Error:
            logger.exception("Не удалось записать операции в БД %s", self.db_file)


def _parse_amount(text: str) -> float:
    cleaned = text.replace("\xa0", " ")
    cleaned = re.sub(r"[^\d,.\s]", "", cleaned)
    cleaned = cleaned.replace(" ", "").replace(",", ".")
    if not cleaned:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    logging.basicConfig(level=logging.INFO, stream=sys.stdout)

    async def _run_daemon() -> None:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()

        async with OzonHistoryWatcher(poll_interval=10.0) as watcher:
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except NotImplementedError:
                    pass

            if hasattr(signal, "SIGUSR1"):
                try:
                    loop.add_signal_handler(signal.SIGUSR1, watcher.trigger_manual_check)
                except NotImplementedError:
                    pass

            await watcher.wait_ready()
            await stop.wait()
            logger.info("Получен сигнал остановки, завершаю работу...")

    try:
        asyncio.run(_run_daemon())
    except KeyboardInterrupt:
        pass