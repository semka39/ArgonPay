"""
argonpay.errors

Иерархия исключений модуля ArgonPay.
"""

from __future__ import annotations


class ArgonPayError(Exception):
    """Базовая ошибка модуля ArgonPay."""


class ArgonPayUniquenessError(ArgonPayError):
    """
    Не удалось подобрать уникальную сумму счёта — все целочисленные
    и копеечные комбинации в пределах ARGONPAY_MAX_RUB_STEP заняты
    активными счетами.
    """


class ArgonPayNotStartedError(ArgonPayError):
    """Метод вызван до argonpay.start() или после argonpay.stop()."""
