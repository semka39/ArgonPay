"""
AgronPay — платёжный модуль поверх ozon_sbp_invoicer + ozon_history_watcher.

Быстрый пример:

    import asyncio
    from agronpay import AgronPay, Bank, CloseReason

    async def on_close(invoice, reason):
        print(invoice.id, reason, invoice.unique_amount)

    async def main():
        async with AgronPay() as agronpay:
            agronpay.subscribe(on_close)
            invoice = await agronpay.create_invoice(500, Bank.TBANK)
            print(invoice.payment_url, invoice.amount_with_commission)
            await asyncio.sleep(600)  # держим процесс живым, пока счёт активен

    asyncio.run(main())

Перед использованием обязательно должен быть отдельно запущен
ozon_history_watcher.py (он же логинится и пишет ozon_transactions.json,
по которому AgronPay определяет факт оплаты).
"""

from ozon_sbp_invoicer import Bank

from .core import AgronPay
from .errors import AgronPayError, AgronPayNotStartedError, AgronPayUniquenessError
from .models import AgronPayInvoice, CloseReason

__all__ = [
    "AgronPay",
    "AgronPayInvoice",
    "Bank",
    "CloseReason",
    "AgronPayError",
    "AgronPayUniquenessError",
    "AgronPayNotStartedError",
]
