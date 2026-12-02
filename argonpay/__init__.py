"""
ArgonPay — платёжный модуль поверх ozon_sbp_invoicer + ozon_history_watcher.

Быстрый пример:

    import asyncio
    from argonpay import ArgonPay, Bank, CloseReason

    async def on_close(invoice, reason):
        print(invoice.id, reason, invoice.unique_amount)

    async def main():
        async with ArgonPay() as argonpay:
            argonpay.subscribe(on_close)
            invoice = await argonpay.create_invoice(500, Bank.TBANK)
            print(invoice.payment_url, invoice.amount_with_commission)
            await asyncio.sleep(600)  # держим процесс живым, пока счёт активен

    asyncio.run(main())

Перед использованием обязательно должен быть отдельно запущен
ozon_history_watcher.py (он же логинится и пишет ozon_transactions.json,
по которому ArgonPay определяет факт оплаты).
"""

from ozon_sbp_invoicer import Bank

from .core import ArgonPay
from .errors import ArgonPayError, ArgonPayNotStartedError, ArgonPayUniquenessError
from .models import ArgonPayInvoice, CloseReason

__all__ = [
    "ArgonPay",
    "ArgonPayInvoice",
    "Bank",
    "CloseReason",
    "ArgonPayError",
    "ArgonPayUniquenessError",
    "ArgonPayNotStartedError",
]
