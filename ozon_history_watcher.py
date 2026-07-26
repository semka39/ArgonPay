"""
ozon_history_watcher.py

Асинхронный модуль для отслеживания операций (в первую очередь — пополнений)
на https://finance.ozon.ru/lk/operations. Работает поверх сохранённой сессии
(ozon_session.json, см. save_session.py).

Что делает:
    1. Открывает https://finance.ozon.ru/lk/operations с сохранённой сессией.
    2. Если Ozon просит код-пароль (страница /apps/auth/signin) — вводит его
       из переменной окружения OZON_PIN_CODE (.env).
    3. Парсит список операций, группированных по датам, и оставляет только
       группы "Сегодня" и "Вчера".
    4. В фоне периодически перечитывает DOM (не перезагружая страницу —
       список обновляется сам), обновляя внутренний кэш.
    5. После каждого скрапа сохраняет список операций в SQLite-базу
       (ozon_transactions.db, WAL-режим) — это и есть способ "запросить
       список транзакций" из ДРУГИХ скриптов и процессов одновременно,
       безопасно и без гонок на чтении/записи.

ВАЖНО про архитектуру:
    Держи ОДИН запущенный процесс с этим watcher'ом (например
    `python ozon_history_watcher.py` в отдельном терминале/как службу).
    Он один открывает браузер и залогинен. Все остальные твои скрипты
    (например тот, что выставляет счета) НЕ должны создавать ещё один
    OzonHistoryWatcher — вместо этого они просто читают базу
    ozon_transactions.db через функцию read_transactions() ниже. SQLite в
    WAL-режиме отлично держит одного писателя и сколько угодно параллельных
    читателей из разных процессов — гонок и частично прочитанных данных не
    бывает.
    Два независимых логина в один аккаунт почти наверняка будут мешать
    друг другу (Ozon может гасить предыдущую сессию/спрашивать код заново).

.env:
    OZON_SESSION_FILE=ozon_session.json        # необязательно, это дефолт
    OZON_PIN_CODE=1234                         # твой код-пароль от Ozon
    OZON_TRANSACTIONS_DB=ozon_transactions.db  # необязательно, это дефолт

Использование (процесс-наблюдатель, держим запущенным постоянно):

    import asyncio
    from ozon_history_watcher import OzonHistoryWatcher

    async def main():
        async with OzonHistoryWatcher() as watcher:
            await watcher.wait_ready()
            while True:
                await asyncio.sleep(3600)  # просто держим процесс живым

    asyncio.run(main())

Использование (любой ДРУГОЙ скрипт, который просто хочет узнать список
операций — быстро, без браузера, без логина):

    from ozon_history_watcher import read_transactions

    txs = read_transactions()
    for t in txs:
        print(t["group"], t["title"], t["amount"])
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence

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

logger = logging.getLogger("ozon_history_watcher")


# --------------------------------------------------------------------------- #
# Константы / настройки
# --------------------------------------------------------------------------- #

FINANCE_URL = "https://finance.ozon.ru/lk/operations"

DEFAULT_SESSION_FILE = os.getenv("OZON_SESSION_FILE", "ozon_session.json")
DEFAULT_PIN_CODE = os.getenv("OZON_PIN_CODE")
DEFAULT_DB_FILE = os.getenv("OZON_TRANSACTIONS_DB", "ozon_transactions.db")

# Группы дат, которые нас интересуют по умолчанию
DEFAULT_GROUPS = ("Сегодня", "Вчера")

# Схема БД: снапшот последнего скрапа. При каждом скрапе таблица transactions
# полностью перезаписывается одной транзакцией (DELETE + INSERT), поэтому
# читатели никогда не видят "половину" старого списка и "половину" нового.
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
"""

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# JS, который вытаскивает операции прямо из DOM. Порядок элементов в
# virtual-list-inner не гарантирован (виртуализация может переставлять узлы
# местами), поэтому сортируем по фактическому визуальному смещению
# (margin-top у "sticky" разделителей дат, top у самих операций).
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
    group: str            # "Сегодня" / "Вчера" / другая дата
    title: str             # плательщик / получатель / "Ozon" и т.д.
    amount: float          # со знаком: положительная — пополнение, отрицательная — списание
    amount_text: str       # исходный текст суммы, как на странице
    description: str       # например "Пополнения • Основной счёт"
    is_incoming: bool

    @property
    def key(self) -> tuple:
        """Грубый ключ для дедупликации/сравнения операций между скрапами."""
        return (self.group, self.title, self.amount_text, self.description)


# --------------------------------------------------------------------------- #
# Основной класс
# --------------------------------------------------------------------------- #

class OzonHistoryWatcher:
    """
    Держит открытой (в фоне) страницу finance.ozon.ru и следит за списком
    операций. Использовать как async context manager.
    """

    def __init__(
        self,
        session_file: str = DEFAULT_SESSION_FILE,
        pin_code: Optional[str] = DEFAULT_PIN_CODE,
        groups: Sequence[str] = DEFAULT_GROUPS,
        poll_interval: float = 10.0,
        headless: bool = True,
        timeout_ms: int = 20_000,
        db_file: Optional[str] = DEFAULT_DB_FILE,
    ):
        self.session_file = session_file
        self.pin_code = pin_code
        self.groups = tuple(groups)
        self.poll_interval = poll_interval
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.db_file = db_file  # None -> не сохранять снапшот в БД

        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._db_conn: Optional[sqlite3.Connection] = None

        self._transactions: List[Transaction] = []
        self._lock = asyncio.Lock()
        self._ready_event = asyncio.Event()
        self._poll_task: Optional[asyncio.Task] = None
        self._closed = False

    # ------------------------------------------------------------------- #
    # Жизненный цикл
    # ------------------------------------------------------------------- #

    async def __aenter__(self) -> "OzonHistoryWatcher":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        if not os.path.exists(self.session_file):
            raise OzonHistoryWatcherError(
                f"Файл сессии {self.session_file!r} не найден. "
                f"Сначала запусти save_session.py"
            )

        self._open_db()

        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        self._context = await self._browser.new_context(
            storage_state=self.session_file,
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1280, "height": 900},
            user_agent=_USER_AGENT,
        )
        self._page = await self._context.new_page()

        await self._open_and_ensure_logged_in()
        await self._scrape()  # первый скрап сразу, чтобы данные были доступны без задержки
        self._ready_event.set()

        self._poll_task = asyncio.create_task(self._poll_loop())

    async def close(self) -> None:
        self._closed = True
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
            self._poll_task = None

        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
        if self._db_conn is not None:
            self._db_conn.close()
            self._db_conn = None

    async def wait_ready(self, timeout: Optional[float] = None) -> None:
        """Дожидается первого успешного скрапа списка операций."""
        await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)

    # ------------------------------------------------------------------- #
    # Публичное API
    # ------------------------------------------------------------------- #

    def get_transactions(self, groups: Optional[Sequence[str]] = None) -> List[Transaction]:
        """
        Возвращает последний закэшированный список операций (без похода в
        браузер — мгновенно). По умолчанию фильтрует только "Сегодня"/"Вчера"
        (или то, что задано в self.groups при создании watcher'а).
        """
        wanted = tuple(groups) if groups is not None else self.groups
        return [t for t in self._transactions if t.group in wanted]

    async def refresh_page(self) -> List[Transaction]:
        """
        Принудительная жёсткая перезагрузка страницы (F5), с повторным
        прохождением экрана кода-пароля при необходимости. Обычно не нужна —
        список и так обновляется сам, эта функция на случай, если страница
        зависла или показывает что-то не то.
        """
        async with self._lock:
            logger.info("Принудительно перезагружаю страницу...")
            await self._page.reload(wait_until="networkidle", timeout=self.timeout_ms)
            await self._open_and_ensure_logged_in(already_navigated=True)
            await self._scrape()
        return self.get_transactions()

    # ------------------------------------------------------------------- #
    # Внутренняя логика
    # ------------------------------------------------------------------- #

    def _open_db(self) -> None:
        if not self.db_file:
            return
        conn = sqlite3.connect(self.db_file, check_same_thread=False)
        # WAL — чтобы читатели из других процессов не блокировались на
        # записи и не видели "рваных" данных посреди транзакции.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(_SCHEMA)
        conn.commit()
        self._db_conn = conn

    async def _open_and_ensure_logged_in(self, already_navigated: bool = False) -> None:
        page = self._page
        if not already_navigated:
            logger.info("Открываю %s", FINANCE_URL)
            await page.goto(FINANCE_URL, wait_until="networkidle", timeout=self.timeout_ms)

        if await self._is_on_signin_screen():
            await self._enter_pin_code()
            await self._ensure_on_operations_page()

        # ждём появления списка операций
        try:
            await page.locator('[data-testid="operation-history"]').wait_for(
                state="visible", timeout=self.timeout_ms
            )
        except PlaywrightTimeoutError:
            raise OzonHistoryWatcherError(
                "Не дождались появления списка операций после логина. "
                "Возможно сессия протухла — пересоздай её через save_session.py"
            )

    async def _is_on_signin_screen(self) -> bool:
        page = self._page
        if "auth/signin" in page.url:
            return True
        try:
            return await page.locator('[data-testid="pincode-form-desktop"]').count() > 0
        except Exception:
            return False

    async def _ensure_on_operations_page(self) -> None:
        """
        После успешного ввода кода-пароля Ozon иногда редиректит не на
        https://finance.ozon.ru/lk/operations, а просто на
        https://finance.ozon.ru/lk. Проверяем текущий URL и, если это не
        страница операций, переходим на неё явно.
        """
        page = self._page
        current = page.url.rstrip("/")
        if current.endswith("/lk/operations"):
            return

        logger.info(
            "После входа по коду оказались на %s — переходим на %s",
            page.url, FINANCE_URL,
        )
        await page.goto(FINANCE_URL, wait_until="networkidle", timeout=self.timeout_ms)

    async def _enter_pin_code(self) -> None:
        if not self.pin_code:
            raise OzonHistoryWatcherError(
                "Ozon просит код-пароль, но OZON_PIN_CODE не задан "
                "(укажи его в .env)"
            )

        page = self._page
        logger.info("Ввожу код-пароль...")

        pin_input = page.locator('[data-testid="pincode-input"]')
        await pin_input.wait_for(state="attached", timeout=self.timeout_ms)
        # Реальный <input> у Ozon скрыт (class="hidden") — визуальные "квадратики"
        # для цифр это отдельные элементы. click() не может вычислить точку клика
        # для элемента без bounding box, поэтому просто фокусируем инпут напрямую
        # (focus() требует только attached, без проверки видимости) и печатаем код.
        await pin_input.focus()
        await pin_input.press_sequentially(self.pin_code, delay=120)

        # После ввода экран должен либо смениться на список операций,
        # либо показать ошибку неверного кода
        error_locator = page.locator('[data-testid="pincode-error"]')
        history_locator = page.locator('[data-testid="operation-history"]')

        try:
            await asyncio.wait_for(
                self._wait_for_first(
                    [
                        history_locator.wait_for(state="visible", timeout=self.timeout_ms),
                        page.wait_for_function(
                            "() => !location.pathname.includes('/auth/signin')",
                            timeout=self.timeout_ms,
                        ),
                    ]
                ),
                timeout=self.timeout_ms / 1000 + 2,
            )
        except (asyncio.TimeoutError, PlaywrightTimeoutError):
            error_text = ""
            try:
                if await error_locator.count() > 0:
                    error_text = (await error_locator.inner_text()).strip()
            except Exception:
                pass
            raise OzonHistoryWatcherError(
                f"Не удалось войти по коду-паролю (timeout). {('Ошибка на странице: ' + error_text) if error_text else ''}"
            )

    @staticmethod
    async def _wait_for_first(coros) -> None:
        """Возвращается, как только первая из корутин завершится (успешно или с ошибкой)."""
        tasks = [asyncio.ensure_future(c) for c in coros]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        # если все завершившиеся - с ошибкой, пробросим первую
        for t in done:
            exc = t.exception()
            if exc is None:
                return
        # все с ошибками
        raise list(done)[0].exception()

    async def _poll_loop(self) -> None:
        while not self._closed:
            try:
                await asyncio.sleep(self.poll_interval)
                await self._recover_if_pincode_requested()
                await self._scrape()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Ошибка при фоновом опросе списка операций")

    async def _recover_if_pincode_requested(self) -> None:
        """
        Раз в какое-то время Ozon снова просит код-пароль прямо во время
        фонового опроса (сессия "протухает" по таймауту, хотя вкладка
        остаётся открытой). Если экран кода-пароля появился — вводим код
        заново и убеждаемся, что мы снова на странице
        https://finance.ozon.ru/lk/operations (после ввода кода Ozon
        иногда кидает просто на /lk). Если нет — переходим на неё сами.
        """
        async with self._lock:
            if not await self._is_on_signin_screen():
                return

            logger.info("Во время фонового опроса снова запросили код-пароль, ввожу заново...")
            await self._open_and_ensure_logged_in(already_navigated=True)

    async def _scrape(self) -> None:
        async with self._lock:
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
            logger.debug("Скрап обновлён: %d операций", len(transactions))
            self._save_transactions_to_db()

    def _save_transactions_to_db(self) -> None:
        if self._db_conn is None:
            return
        rows = [
            (t.group, t.title, t.amount, t.amount_text, t.description, int(t.is_incoming))
            for t in self._transactions
        ]
        try:
            # Один и тот же коннект переиспользуется весь жизненный цикл
            # watcher'а — `with conn:` оборачивает блок в транзакцию
            # (commit при успехе, rollback при исключении), так что читатели
            # никогда не увидят пустую таблицу между DELETE и INSERT.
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
    """'+ 1 000 ₽' / '− 2 236 ₽' / '600 ₽' -> 1000.0 / 2236.0 / 600.0 (без знака)."""
    cleaned = text.replace("\xa0", " ")
    cleaned = re.sub(r"[^\d,.\s]", "", cleaned)
    cleaned = cleaned.replace(" ", "").replace(",", ".")
    if not cleaned:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


# --------------------------------------------------------------------------- #
# Функция для ДРУГИХ скриптов/процессов — читает файл состояния, который
# пишет запущенный отдельно OzonHistoryWatcher. Не требует playwright,
# не открывает браузер, работает мгновенно (обычный файл на диске).
# --------------------------------------------------------------------------- #

def read_transactions(
    db_file: str = DEFAULT_DB_FILE,
    groups: Sequence[str] = DEFAULT_GROUPS,
    max_age_seconds: Optional[float] = None,
) -> List[dict]:
    """
    Возвращает список операций из последнего скрапа watcher'а.

    Читает напрямую из SQLite (WAL-режим), поэтому можно безопасно дёргать
    из любого количества параллельных процессов, пока watcher пишет туда
    же: читатель либо видит предыдущий полный снапшот, либо новый полный
    снапшот — частично записанных/пустых данных между ними не бывает.

    :param db_file: путь к файлу БД (по умолчанию ozon_transactions.db)
    :param groups: какие группы дат оставить (по умолчанию "Сегодня"/"Вчера")
    :param max_age_seconds: если задано и снапшот старше этого возраста —
        кинуть OzonHistoryWatcherError (сигнал, что watcher, похоже, не
        запущен или завис)
    :return: список словарей вида
        {"group": ..., "title": ..., "amount": ..., "amount_text": ...,
         "description": ..., "is_incoming": ...}
    """
    if not os.path.exists(db_file):
        raise OzonHistoryWatcherError(
            f"Файл БД {db_file!r} не найден. "
            f"Убедись, что ozon_history_watcher.py запущен как отдельный процесс."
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
                raise OzonHistoryWatcherError(
                    f"Данные устарели ({age:.0f}с). "
                    f"Похоже, watcher не запущен или завис."
                )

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
# Пример запуска
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    async def _demo():
        async with OzonHistoryWatcher(poll_interval=10) as watcher:
            await watcher.wait_ready()
            print(f"Готово, слежу за операциями и пишу их в {watcher.db_file}.")
            print("Другие скрипты могут читать эту базу через read_transactions().")
            print("Ctrl+C для выхода.\n")
            while True:
                txs = watcher.get_transactions()
                print(f"--- {len(txs)} операций (Сегодня/Вчера) ---")
                for t in txs:
                    print(f"[{t.group}] {t.amount:+.2f} ₽ | {t.title} | {t.description}")
                await asyncio.sleep(15)

    try:
        asyncio.run(_demo())
    except KeyboardInterrupt:
        pass