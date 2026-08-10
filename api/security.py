from __future__ import annotations

from fastapi import Header, HTTPException, Request, status

from .db import ApiDB, Service


async def require_service(request: Request, x_api_key: str | None = Header(default=None)) -> Service:
    """
    Зависимость FastAPI: проверяет заголовок X-API-Key, возвращает Service.
    Ключ должен быть валидным и не отозванным.
    """
    if not x_api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing X-API-Key header")

    api_db: ApiDB = request.app.state.api_db
    service = await api_db.get_service_by_key(x_api_key)
    if service is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked API key")
    return service
