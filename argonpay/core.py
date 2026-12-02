"""
argonpay.core

Главный класс модуля — ArgonPay.

Жизненный цикл счёта:
    1. create_invoice(amount, bank) подбирает уникальную сумму (без
       комиссии), просит ozon_sbp_invoicer создать ссылку на оплату
       именно на эту сумму, сохраняет счёт в БД (статус "активен",
       таймер на ARGONPAY_INVOICE_TTL_SECONDS) и возвращает результат
       вызывающему коду (у нас — телеграм-боту).
    2. Фоновая задача каждые ARGONPAY_POLL_INTERVAL секунд:
         - читает список последних транзакций через read_transactions()
           из ozon_history_watcher (файл, без браузера);
         - если среди входящих операций находится сумма, совпадающая
           с unique_amount активного счёта — считаем счёт оплаченным;
         - закрывает (удаляет из БД) счета, которые нашли оплату ИЛИ
           у которых истекли 10 минут;
         - о каждом закрытии уведомляет подписчиков через subscribe().
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Awaitable, Callable, Optional, Union

from ozon_history_watcher import (
    OzonHistoryWatcherError,
    read_transactions,
    register_active_invoice,
    unregister_active_invoice,
)
from ozon_sbp_invoicer import Bank, OzonSbpError
from ozon_sbp_invoicer import create_invoice as _ozon_create_invoice

from . import config
from .errors import ArgonPayError, ArgonPayNotStartedError, ArgonPayUniquenessError
from .models import ArgonPayInvoice, CloseReason
from .storage import ArgonPayStorage
from .uniqueness import generate_unique_amount

logger = logging.getLogger("argonpay")

SubscriberCallback = Callable[[ArgonPayInvoice, CloseReason], Union[None, Awaitable[None]]]


def _tx_key(tx: dict) -> str:
    """Тот же ключ, что и Transaction.key в ozon_history_watcher, но из dict."""
    return "|".join(
        [
            str(tx.get("group", "")),
            str(tx.get("title", "")),
            str(tx.get("amount_text", "")),
            str(tx.get("description", "")),
        ]
    )


class ArgonPay:
    """
    Платёжный модуль ArgonPay. Пример использования — см. README / docstring
    пакета argonpay, а также bot_shop_demo.py.

        argonpay = ArgonPay()
        await argonpay.start()

        argonpay.subscribe(my_callback)  # my_callback(invoice, reason)

        invoice = await argonpay.create_invoice(500, Bank.TBANK)
        print(invoice.payment_url, invoice.amount_with_commission)

        ...
        await argonpay.stop()
    """

    def __init__(
        self,
        db_file: str = config.DB_FILE,
        max_rub_step: int = config.MAX_RUB_STEP,
        invoice_ttl_seconds: float = config.INVOICE_TTL_SECONDS,
        poll_interval: float = config.POLL_INTERVAL,
        consumed_ttl_seconds: float = config.CONSUMED_TTL_SECONDS,
        tx_max_age_seconds: float = 60.0,
        headless: bool = config.HEADLESS,
        invoice_url: Optional[str] = config.INVOICE_URL,
    ):
        self.max_rub_step = max_rub_step
        self.invoice_ttl_seconds = invoice_ttl_seconds
        self.poll_interval = poll_interval
        self.consumed_ttl_seconds = consumed_ttl_seconds
        self.tx_max_age_seconds = tx_max_age_seconds
        self.headless = headless
        self.invoice_url = invoice_url

        self._storage = ArgonPayStorage(db_file)
        self._subscribers: list[SubscriberCallback] = []
        self._reserved: set[float] = set()
        self._lock = asyncio.Lock()
        self._bg_task: Optional[asyncio.Task] = None
        self._started = False
        self._cleanup_counter = 0

    # ------------------------------------------------------------------ #
    # Жизненный цикл
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        if self._started:
            return
        await self._storage.open()
        self._started = True

        # Если после рестарта API в базе остались активные счета — сообщаем о них воркеру
        now = time.time()
        for inv in await self._storage.list_active():
            remaining = inv.expires_at - now
            if remaining > 0:
                register_active_invoice(inv.id, ttl_seconds=remaining)

        self._bg_task = asyncio.create_task(self._watch_loop(), name="argonpay-watch-loop")
        logger.info(
            "ArgonPay запущен (ttl=%ss, poll=%ss, max_rub_step=%s)",
            self.invoice_ttl_seconds,
            self.poll_interval,
            self.max_rub_step,
        )

    async def stop(self) -> None:
        self._started = False
        if self._bg_task is not None:
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
            self._bg_task = None
        await self._storage.close()
        logger.info("ArgonPay остановлен")

    async def __aenter__(self) -> "ArgonPay":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.stop()

    def _ensure_started(self) -> None:
        if not self._started:
            raise ArgonPayNotStartedError(
                "ArgonPay не запущен — вызовите await argonpay.start() "
                "(или используйте 'async with ArgonPay() as argonpay')"
            )

    # ------------------------------------------------------------------ #
    # Подписка на закрытие счетов
    # ------------------------------------------------------------------ #

    def subscribe(self, callback: SubscriberCallback) -> None:
        """callback(invoice: ArgonPayInvoice, reason: CloseReason) -> None | Awaitable[None]"""
        self._subscribers.append(callback)

    def unsubscribe(self, callback: SubscriberCallback) -> None:
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    async def _notify(self, invoice: ArgonPayInvoice, reason: CloseReason) -> None:
        for callback in list(self._subscribers):
            try:
                result = callback(invoice, reason)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("Ошибка в подписчике ArgonPay (callback=%r)", callback)

    # ------------------------------------------------------------------ #
    # Создание счёта
    # ------------------------------------------------------------------ #

    async def create_invoice(self, amount: float, bank: Bank) -> ArgonPayInvoice:
        """
        Создаёт счёт на сумму `amount` (без учёта комиссии банка).

        Итоговая (уникализированная) сумма может немного отличаться от
        запрошенной — именно она используется и при создании платёжной
        ссылки, и при последующем сопоставлении с транзакциями.
        `amount_with_commission` в результате — то, что фактически
        увидит и оплатит плательщик.
        """
        self._ensure_started()
        if amount <= 0:
            raise ArgonPayError("Сумма должна быть положительной")

        async with self._lock:
            active_amounts = await self._storage.get_active_amounts()
            taken = active_amounts | self._reserved
            unique_amount = generate_unique_amount(amount, taken.__contains__, self.max_rub_step)
            self._reserved.add(unique_amount)

        try:
            create_kwargs = {"headless": self.headless}
            if self.invoice_url:
                create_kwargs["invoice_url"] = self.invoice_url
            result = await _ozon_create_invoice(unique_amount, bank, **create_kwargs)
        except OzonSbpError as e:
            raise ArgonPayError(f"Не удалось создать счёт: {e}") from e
        finally:
            async with self._lock:
                self._reserved.discard(unique_amount)

        invoice = ArgonPayInvoice(
            id=ArgonPayInvoice.new_id(),
            requested_amount=round(amount, 2),
            unique_amount=unique_amount,
            amount_with_commission=result.amount_with_commission,
            bank=bank,
            payment_url=result.payment_url,
            created_at=time.time(),
            expires_at=time.time() + self.invoice_ttl_seconds,
        )
        await self._storage.add_invoice(invoice)
        register_active_invoice(invoice.id, ttl_seconds=self.invoice_ttl_seconds)

        logger.info(
            "Счёт %s создан: запрошено %.2f ₽, уникализировано в %.2f ₽, банк=%s",
            invoice.id,
            amount,
            unique_amount,
            bank.value,
        )
        return invoice

    async def get_invoice(self, invoice_id: str) -> Optional[ArgonPayInvoice]:
        self._ensure_started()
        return await self._storage.get_invoice(invoice_id)

    async def list_active_invoices(self) -> list[ArgonPayInvoice]:
        self._ensure_started()
        return await self._storage.list_active()

    async def cancel_invoice(self, invoice_id: str) -> None:
        """Ручная отмена счёта (не входит в исходное ТЗ, но полезно для бота/админки)."""
        self._ensure_started()
        invoice = await self._storage.get_invoice(invoice_id)
        if invoice is None:
            return
        await self._storage.remove_invoice(invoice_id)
        unregister_active_invoice(invoice_id)

    # ------------------------------------------------------------------ #
    # Фоновая задача: истечение TTL + сопоставление с транзакциями
    # ------------------------------------------------------------------ #

    async def _watch_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.poll_interval)
                await self._check_payments()
                await self._check_expired()
                await self._periodic_cleanup()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Ошибка в фоновом цикле ArgonPay")

    async def _check_payments(self) -> None:
        invoices = await self._storage.list_active()
        if not invoices:
            return

        try:
            txs = read_transactions(max_age_seconds=self.tx_max_age_seconds)
        except OzonHistoryWatcherError as e:
            logger.warning("Не удалось прочитать список транзакций Ozon: %s", e)
            return

        incoming = [t for t in txs if t.get("is_incoming")]
        if not incoming:
            return

        for invoice in invoices:
            for tx in incoming:
                if abs(float(tx.get("amount", 0.0)) - invoice.unique_amount) >= 0.005:
                    continue
                key = _tx_key(tx)
                if await self._storage.is_tx_consumed(key):
                    continue

                await self._storage.mark_tx_consumed(key)
                await self._storage.remove_invoice(invoice.id)
                unregister_active_invoice(invoice.id)
                logger.info(
                    "Счёт %s оплачен (найдена транзакция на %.2f ₽)",
                    invoice.id,
                    invoice.unique_amount,
                )
                await self._notify(invoice, CloseReason.PAID)
                break

    async def _check_expired(self) -> None:
        expired = await self._storage.list_expired()
        for invoice in expired:
            await self._storage.remove_invoice(invoice.id)
            unregister_active_invoice(invoice.id)
            logger.info("Счёт %s истёк (10 минут)", invoice.id)
            await self._notify(invoice, CloseReason.EXPIRED)

    async def _periodic_cleanup(self) -> None:
        self._cleanup_counter += 1
        # Не дёргаем DELETE на каждой итерации — раз в ~50 циклов достаточно
        if self._cleanup_counter % 50 == 0:
            await self._storage.cleanup_old_consumed(self.consumed_ttl_seconds)
            await self._storage.cleanup_old_consumed(self.consumed_ttl_seconds)