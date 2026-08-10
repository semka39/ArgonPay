from __future__ import annotations

from pydantic import BaseModel, Field

from ozon_sbp_invoicer import Bank


class CreateInvoiceRequest(BaseModel):
    amount: float = Field(..., gt=0, description="Сумма без учёта комиссии банка")
    bank: Bank = Field(default=Bank.SBER, description="ozon | sber | tbank | vtb | alfa")


class InvoiceResponse(BaseModel):
    id: str
    status: str  # "active" | "paid" | "expired" | "cancelled"
    requested_amount: float
    unique_amount: float
    amount_with_commission: float
    bank: Bank
    payment_url: str | None = None
    created_at: float
    expires_at: float
    seconds_left: float


class ErrorResponse(BaseModel):
    error: str
