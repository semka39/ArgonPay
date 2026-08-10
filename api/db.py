"""
api.db

Отдельная SQLite-база (не путать с agronpay.db, где живут активные счета).
Хранит:
    services         — сервисы-клиенты API: id, имя, хэш ключа, статус
    invoice_owner    — какой service_id создал какой invoice_id (для изоляции:
                        сервис видит и может отменять только свои счета)

Ключ виден пользователю только один раз, в момент создания (в БД лежит
только sha256-хэш — как пароль).
"""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Optional

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS services (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    key_hash    TEXT NOT NULL UNIQUE,
    key_prefix  TEXT NOT NULL,          -- первые символы ключа, для UX в /keys (не секрет)
    created_at  REAL NOT NULL,
    revoked     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS invoice_owner (
    invoice_id  TEXT PRIMARY KEY,
    service_id  TEXT NOT NULL,
    created_at  REAL NOT NULL
);

-- Снапшот счёта на момент закрытия (paid/expired/cancelled). AgronPay сам
-- удаляет счёт из своей БД при закрытии, поэтому финальный статус для
-- GET /invoices/{id} после закрытия храним отдельно, здесь.
CREATE TABLE IF NOT EXISTS closed_invoices (
    invoice_id              TEXT PRIMARY KEY,
    status                  TEXT NOT NULL,   -- paid | expired | cancelled
    requested_amount        REAL NOT NULL,
    unique_amount           REAL NOT NULL,
    amount_with_commission  REAL NOT NULL,
    bank                    TEXT NOT NULL,
    payment_url             TEXT,
    created_at              REAL NOT NULL,
    expires_at              REAL NOT NULL,
    closed_at               REAL NOT NULL
);
"""

KEY_PREFIX = "ap_live_"


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> str:
    return KEY_PREFIX + secrets.token_hex(24)


@dataclass
class Service:
    id: str
    name: str
    created_at: float
    revoked: bool
    key_prefix: str


class ApiDB:
    def __init__(self, db_file: str):
        self.db_file = db_file
        self._conn: Optional[aiosqlite.Connection] = None

    async def open(self) -> None:
        self._conn = await aiosqlite.connect(self.db_file)
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.executescript(_SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # ------------------------------------------------------------------ #
    # Сервисы / ключи
    # ------------------------------------------------------------------ #

    async def create_service(self, name: str) -> tuple[Service, str]:
        """Возвращает (Service, raw_api_key). raw_api_key больше нигде не хранится."""
        raw_key = generate_api_key()
        service = Service(
            id=uuid.uuid4().hex[:10],
            name=name,
            created_at=time.time(),
            revoked=False,
            key_prefix=raw_key[: len(KEY_PREFIX) + 6],
        )
        await self._conn.execute(
            "INSERT INTO services (id, name, key_hash, key_prefix, created_at, revoked) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            (service.id, service.name, _hash_key(raw_key), service.key_prefix, service.created_at),
        )
        await self._conn.commit()
        return service, raw_key

    async def get_service_by_key(self, raw_key: str) -> Optional[Service]:
        cur = await self._conn.execute(
            "SELECT id, name, created_at, revoked, key_prefix FROM services "
            "WHERE key_hash = ? AND revoked = 0",
            (_hash_key(raw_key),),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        return Service(id=row[0], name=row[1], created_at=row[2], revoked=bool(row[3]), key_prefix=row[4])

    async def list_services(self) -> list[Service]:
        cur = await self._conn.execute(
            "SELECT id, name, created_at, revoked, key_prefix FROM services ORDER BY created_at DESC"
        )
        rows = await cur.fetchall()
        return [
            Service(id=r[0], name=r[1], created_at=r[2], revoked=bool(r[3]), key_prefix=r[4]) for r in rows
        ]

    async def revoke_service(self, service_id: str) -> bool:
        cur = await self._conn.execute(
            "UPDATE services SET revoked = 1 WHERE id = ? AND revoked = 0", (service_id,)
        )
        await self._conn.commit()
        return cur.rowcount > 0

    async def rotate_key(self, service_id: str) -> Optional[str]:
        """Отзывает старый ключ сервиса и выдаёт новый (тот же service_id)."""
        raw_key = generate_api_key()
        cur = await self._conn.execute(
            "UPDATE services SET key_hash = ?, key_prefix = ? WHERE id = ? AND revoked = 0",
            (_hash_key(raw_key), raw_key[: len(KEY_PREFIX) + 6], service_id),
        )
        await self._conn.commit()
        if cur.rowcount == 0:
            return None
        return raw_key

    # ------------------------------------------------------------------ #
    # Привязка счетов к сервисам (изоляция)
    # ------------------------------------------------------------------ #

    async def link_invoice(self, invoice_id: str, service_id: str) -> None:
        await self._conn.execute(
            "INSERT OR REPLACE INTO invoice_owner (invoice_id, service_id, created_at) VALUES (?, ?, ?)",
            (invoice_id, service_id, time.time()),
        )
        await self._conn.commit()

    async def get_owner(self, invoice_id: str) -> Optional[str]:
        cur = await self._conn.execute(
            "SELECT service_id FROM invoice_owner WHERE invoice_id = ?", (invoice_id,)
        )
        row = await cur.fetchone()
        return row[0] if row else None

    async def list_owned_invoice_ids(self, service_id: str) -> set[str]:
        cur = await self._conn.execute(
            "SELECT invoice_id FROM invoice_owner WHERE service_id = ?", (service_id,)
        )
        rows = await cur.fetchall()
        return {r[0] for r in rows}

    async def unlink_invoice(self, invoice_id: str) -> None:
        await self._conn.execute("DELETE FROM invoice_owner WHERE invoice_id = ?", (invoice_id,))
        await self._conn.commit()

    # ------------------------------------------------------------------ #
    # Снапшоты закрытых счетов (для статуса после paid/expired/cancelled)
    # ------------------------------------------------------------------ #

    async def record_closed(self, invoice, status: str) -> None:
        await self._conn.execute(
            "INSERT OR REPLACE INTO closed_invoices "
            "(invoice_id, status, requested_amount, unique_amount, amount_with_commission, "
            " bank, payment_url, created_at, expires_at, closed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                invoice.id,
                status,
                invoice.requested_amount,
                invoice.unique_amount,
                invoice.amount_with_commission,
                invoice.bank.value,
                invoice.payment_url,
                invoice.created_at,
                invoice.expires_at,
                time.time(),
            ),
        )
        await self._conn.commit()

    async def get_closed(self, invoice_id: str) -> Optional[dict]:
        cur = await self._conn.execute(
            "SELECT invoice_id, status, requested_amount, unique_amount, amount_with_commission, "
            "bank, payment_url, created_at, expires_at, closed_at FROM closed_invoices WHERE invoice_id = ?",
            (invoice_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        keys = [
            "id", "status", "requested_amount", "unique_amount", "amount_with_commission",
            "bank", "payment_url", "created_at", "expires_at", "closed_at",
        ]
        return dict(zip(keys, row))

    async def cleanup_old_closed(self, max_age_seconds: float) -> None:
        """Чистит и closed_invoices, и соответствующие invoice_owner (иначе invoice_owner растёт вечно)."""
        cutoff = time.time() - max_age_seconds
        await self._conn.execute(
            "DELETE FROM invoice_owner WHERE invoice_id IN "
            "(SELECT invoice_id FROM closed_invoices WHERE closed_at < ?)",
            (cutoff,),
        )
        await self._conn.execute("DELETE FROM closed_invoices WHERE closed_at < ?", (cutoff,))
        await self._conn.commit()
