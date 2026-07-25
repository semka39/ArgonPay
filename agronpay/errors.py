"""
agronpay.errors

Иерархия исключений модуля AgronPay.
"""

from __future__ import annotations


class AgronPayError(Exception):
    """Базовая ошибка модуля AgronPay."""


class AgronPayUniquenessError(AgronPayError):
    """
    Не удалось подобрать уникальную сумму счёта — все целочисленные
    и копеечные комбинации в пределах AGRONPAY_MAX_RUB_STEP заняты
    активными счетами.
    """


class AgronPayNotStartedError(AgronPayError):
    """Метод вызван до agronpay.start() или после agronpay.stop()."""
