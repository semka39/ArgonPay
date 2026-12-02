"""
example_usage.py

Минимальный пример использования модуля argonpay напрямую (без бота).

Перед запуском в отдельном терминале должен уже работать:
    python ozon_history_watcher.py
"""

import asyncio

from argonpay import ArgonPay, ArgonPayError, Bank, CloseReason


async def on_close(invoice, reason) -> None:
    if reason == CloseReason.PAID:
        print(f"[{invoice.id}] оплачен: {invoice.unique_amount:.2f} ₽")
    else:
        print(f"[{invoice.id}] истёк (10 минут), оплата не поступила")


async def main() -> None:
    async with ArgonPay() as argonpay:
        argonpay.subscribe(on_close)

        try:
            invoice = await argonpay.create_invoice(500, Bank.TBANK)
        except ArgonPayError as e:
            print("Не удалось создать счёт:", e)
            return

        print("Ссылка на оплату:", invoice.payment_url)
        print("Сумма без комиссии (уникализированная):", invoice.unique_amount)
        print("Сумма к оплате (с комиссией):", invoice.amount_with_commission)
        print(f"Счёт живёт {invoice.seconds_left:.0f} секунд или до оплаты")

        # держим процесс живым, чтобы фоновая проверка успела сработать
        await asyncio.sleep(invoice.seconds_left + 5)


if __name__ == "__main__":
    asyncio.run(main())
