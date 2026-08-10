"""
api.app

HTTP-обёртка над AgronPay: единственный процесс держит один экземпляр
AgronPay (и, соответственно, один браузер/сессию Ozon), а разные внешние
сервисы обращаются к нему через X-API-Key и видят/управляют только своими
счетами.

Запуск:
    uvicorn api.app:app --host 0.0.0.0 --port 8000
или просто:
    python -m api.run_api
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

from agronpay import AgronPay, AgronPayError, CloseReason

from . import config
from .db import ApiDB, Service
from .schemas import CreateInvoiceRequest, InvoiceResponse
from .security import require_service

logger = logging.getLogger("api")

CLOSED_RETENTION_SECONDS = 3 * 24 * 3600  # сколько хранить снапшоты закрытых счетов


@asynccontextmanager
async def lifespan(app: FastAPI):
    api_db = ApiDB(config.API_DB_FILE)
    await api_db.open()
    app.state.api_db = api_db

    agronpay = AgronPay()

    async def on_close(invoice, reason: CloseReason) -> None:
        status_str = "paid" if reason == CloseReason.PAID else "expired"
        # invoice_owner НЕ трогаем здесь: он нужен, чтобы GET /v1/invoices/{id}
        # после закрытия по-прежнему мог проверить владельца и отдать финальный
        # статус. Старые пары (invoice_owner + closed_invoices) подчищает
        # periodic_cleanup ниже, по истечении CLOSED_RETENTION_SECONDS.
        await api_db.record_closed(invoice, status_str)
        logger.info("invoice %s closed: %s", invoice.id, status_str)

    agronpay.subscribe(on_close)
    await agronpay.start()
    app.state.agronpay = agronpay

    async def cleanup_loop() -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                await api_db.cleanup_old_closed(CLOSED_RETENTION_SECONDS)
            except Exception:
                logger.exception("closed-invoices cleanup failed")

    cleanup_task = asyncio.create_task(cleanup_loop(), name="api-closed-cleanup")

    logger.info("AgronPay API started")
    try:
        yield
    finally:
        cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleanup_task
        await agronpay.stop()
        await api_db.close()
        logger.info("AgronPay API stopped")


app = FastAPI(
    title="AgronPay API",
    description="Мультисервисный HTTP-фасад над AgronPay: создание SBP-счетов и проверка статуса по API-ключу.",
    version="1.0.0",
    lifespan=lifespan,
)


def _invoice_to_response(inv, status: str) -> InvoiceResponse:
    return InvoiceResponse(
        id=inv.id,
        status=status,
        requested_amount=inv.requested_amount,
        unique_amount=inv.unique_amount,
        amount_with_commission=inv.amount_with_commission,
        bank=inv.bank,
        payment_url=inv.payment_url,
        created_at=inv.created_at,
        expires_at=inv.expires_at,
        seconds_left=inv.seconds_left,
    )


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/v1/invoices", response_model=InvoiceResponse)
async def create_invoice(body: CreateInvoiceRequest, service: Service = Depends(require_service)):
    agronpay: AgronPay = app.state.agronpay
    api_db: ApiDB = app.state.api_db

    try:
        invoice = await agronpay.create_invoice(body.amount, body.bank)
    except AgronPayError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    await api_db.link_invoice(invoice.id, service.id)
    return _invoice_to_response(invoice, "active")


@app.get("/v1/invoices/{invoice_id}", response_model=InvoiceResponse)
async def get_invoice(invoice_id: str, service: Service = Depends(require_service)):
    agronpay: AgronPay = app.state.agronpay
    api_db: ApiDB = app.state.api_db

    owner = await api_db.get_owner(invoice_id)
    if owner is not None and owner != service.id:
        # Счёт существует, но принадлежит другому сервису — не подтверждаем
        # его существование, чтобы ключи не могли перебором узнавать чужие ID.
        raise HTTPException(status_code=404, detail="Invoice not found")

    invoice = await agronpay.get_invoice(invoice_id)
    if invoice is not None:
        return _invoice_to_response(invoice, "active")

    if owner == service.id:
        closed = await api_db.get_closed(invoice_id)
        if closed is not None:
            return InvoiceResponse(
                id=closed["id"],
                status=closed["status"],
                requested_amount=closed["requested_amount"],
                unique_amount=closed["unique_amount"],
                amount_with_commission=closed["amount_with_commission"],
                bank=closed["bank"],
                payment_url=closed["payment_url"],
                created_at=closed["created_at"],
                expires_at=closed["expires_at"],
                seconds_left=0.0,
            )

    raise HTTPException(status_code=404, detail="Invoice not found")


@app.get("/v1/invoices", response_model=list[InvoiceResponse])
async def list_invoices(service: Service = Depends(require_service)):
    agronpay: AgronPay = app.state.agronpay
    api_db: ApiDB = app.state.api_db

    owned_ids = await api_db.list_owned_invoice_ids(service.id)
    active = await agronpay.list_active_invoices()
    return [_invoice_to_response(inv, "active") for inv in active if inv.id in owned_ids]


@app.delete("/v1/invoices/{invoice_id}")
async def cancel_invoice(invoice_id: str, service: Service = Depends(require_service)):
    agronpay: AgronPay = app.state.agronpay
    api_db: ApiDB = app.state.api_db

    owner = await api_db.get_owner(invoice_id)
    if owner != service.id:
        raise HTTPException(status_code=404, detail="Invoice not found")

    invoice = await agronpay.get_invoice(invoice_id)
    if invoice is None:
        raise HTTPException(status_code=404, detail="Invoice not found (already closed)")

    await agronpay.cancel_invoice(invoice_id)
    await api_db.record_closed(invoice, "cancelled")
    return {"ok": True}


@app.exception_handler(AgronPayError)
async def agronpay_error_handler(request, exc: AgronPayError):
    return JSONResponse(status_code=502, content={"error": str(exc)})
