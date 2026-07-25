"""
agronpay.uniqueness

Подбор уникальной суммы счёта.

Алгоритм (см. ТЗ):
    1. Если base свободна — используем её как есть.
    2. Пробуем base+1, base+2, ... base+MAX_RUB_STEP (целые рубли).
    3. Если все заняты — снова идём от +1 до +MAX_RUB_STEP, но для
       КАЖДОГО рублёвого шага перебираем копейки в порядке
       +0.99, +0.50, а затем все остальные (+0.01 .. +0.98, кроме уже
       использованных 0.50 и 0.99) — итого до MAX_RUB_STEP * 100 попыток.
    4. Если и это не помогло — AgronPayUniquenessError.
"""

from __future__ import annotations

from typing import Callable

from .errors import AgronPayUniquenessError

# Порядок перебора копеек: сначала "красивые" +0.99 и +0.50,
# затем все остальные значения от 0.01 до 0.98 по возрастанию.
_KOPECK_ORDER: list[float] = [0.99, 0.50] + [
    round(k / 100, 2) for k in range(1, 99) if k not in (50, 99)
]


def generate_unique_amount(
    base_amount: float,
    is_taken: Callable[[float], bool],
    max_rub_step: int,
) -> float:
    """
    :param base_amount: сумма, которую запросил пользователь (без комиссии)
    :param is_taken: предикат — занята ли данная сумма активным счётом
    :param max_rub_step: максимальная целая добавка в рублях (AGRONPAY_MAX_RUB_STEP)
    :return: свободная уникальная сумма
    :raises AgronPayUniquenessError: если свободную сумму подобрать не удалось
    """
    base_amount = round(base_amount, 2)

    if not is_taken(base_amount):
        return base_amount

    # Фаза 1: целые рублёвые добавки
    for step in range(1, max_rub_step + 1):
        candidate = round(base_amount + step, 2)
        if not is_taken(candidate):
            return candidate

    # Фаза 2: рублёвые добавки + копейки
    for step in range(1, max_rub_step + 1):
        for kopecks in _KOPECK_ORDER:
            candidate = round(base_amount + step + kopecks, 2)
            if not is_taken(candidate):
                return candidate

    raise AgronPayUniquenessError(
        f"Не удалось подобрать уникальную сумму для {base_amount:.2f} ₽ "
        f"(перебрано {max_rub_step} целых + {max_rub_step * len(_KOPECK_ORDER)} "
        f"копеечных комбинаций)"
    )
