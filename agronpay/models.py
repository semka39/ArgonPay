"""
agronpay.models

Модели данных модуля.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum

from ozon_sbp_invoicer import Bank


class CloseReason(str, Enum):
    PAID = "paid"          # оплачен — сумма найдена среди транзакций Ozon
    EXPIRED = "expired"    # истекли 10 минут, оплата не найдена


@dataclass
class AgronPayInvoice:
    id: str
    requested_amount: float        # сумма, которую изначально запросил пользователь
    unique_amount: float           # уникализированная сумма БЕЗ комиссии (её же ищем в транзакциях)
    amount_with_commission: float  # сумма к оплате С учётом комиссии банка (её видит плательщик)
    bank: Bank
    payment_url: str
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:12]

    @property
    def seconds_left(self) -> float:
        return max(0.0, self.expires_at - time.time())

    def to_row(self) -> tuple:
        return (
            self.id,
            self.requested_amount,
            self.unique_amount,
            self.amount_with_commission,
            self.bank.value,
            self.payment_url,
            self.created_at,
            self.expires_at,
        )

    @classmethod
    def from_row(cls, row: tuple) -> "AgronPayInvoice":
        (
            id_,
            requested_amount,
            unique_amount,
            amount_with_commission,
            bank_value,
            payment_url,
            created_at,
            expires_at,
        ) = row
        return cls(
            id=id_,
            requested_amount=requested_amount,
            unique_amount=unique_amount,
            amount_with_commission=amount_with_commission,
            bank=Bank(bank_value),
            payment_url=payment_url,
            created_at=created_at,
            expires_at=expires_at,
        )
