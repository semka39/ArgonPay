"""
argonpay.storage

Хранилище активных счетов в SQLite (через aiosqlite).

Плюс отдельная таблица consumed_transactions — чтобы одна и та же
операция из ozon_history_watcher не была засчитана дважды за оплату
двух разных счетов с одинаковой (уже не активной на момент повтора)
суммой. Ключ операции — Transaction.key из ozon_history_watcher
(group, title, amount_text, description).
"""

from __future__ import annotations

import time
from typing import Optional

import aiosqlite

from .models import ArgonPayInvoice

_SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id                      TEXT PRIMARY KEY,
    requested_amount        REAL NOT NULL,
    unique_amount           REAL NOT NULL,
    amount_with_commission  REAL NOT NULL,
    bank                    TEXT NOT NULL,
    payment_url             TEXT NOT NULL,
    created_at              REAL NOT NULL,
    expires_at              REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS consumed_transactions (
    tx_key       TEXT PRIMARY KEY,
    consumed_at  REAL NOT NULL
);
"""


class ArgonPayStorage:
    def __init__(self, db_file: str):
        self.db_file = db_file
        self._conn: Optional[aiosqlite.Connection] = None

    async def open(self) -> None:
        self._conn = await aiosqlite.connect(self.db_file)
        await self._conn.executescript(_SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Storage is not open — call await storage.open() first"
        return self._conn

    # ------------------------------------------------------------------ #
    # Счета
    # ------------------------------------------------------------------ #

    async def add_invoice(self, invoice: ArgonPayInvoice) -> None:
        await self.conn.execute(
            """
            INSERT INTO invoices
                (id, requested_amount, unique_amount, amount_with_commission,
                 bank, payment_url, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            invoice.to_row(),
        )
        await self.conn.commit()

    async def remove_invoice(self, invoice_id: str) -> None:
        await self.conn.execute("DELETE FROM invoices WHERE id = ?", (invoice_id,))
        await self.conn.commit()

    async def get_invoice(self, invoice_id: str) -> Optional[ArgonPayInvoice]:
        cursor = await self.conn.execute(
            """
            SELECT id, requested_amount, unique_amount, amount_with_commission,
                   bank, payment_url, created_at, expires_at
            FROM invoices WHERE id = ?
            """,
            (invoice_id,),
        )
        row = await cursor.fetchone()
        return ArgonPayInvoice.from_row(row) if row else None

    async def list_active(self) -> list[ArgonPayInvoice]:
        cursor = await self.conn.execute(
            """
            SELECT id, requested_amount, unique_amount, amount_with_commission,
                   bank, payment_url, created_at, expires_at
            FROM invoices
            """
        )
        rows = await cursor.fetchall()
        return [ArgonPayInvoice.from_row(row) for row in rows]

    async def get_active_amounts(self) -> set[float]:
        cursor = await self.conn.execute("SELECT unique_amount FROM invoices")
        rows = await cursor.fetchall()
        return {row[0] for row in rows}

    async def list_expired(self, now: Optional[float] = None) -> list[ArgonPayInvoice]:
        now = now if now is not None else time.time()
        cursor = await self.conn.execute(
            """
            SELECT id, requested_amount, unique_amount, amount_with_commission,
                   bank, payment_url, created_at, expires_at
            FROM invoices WHERE expires_at <= ?
            """,
            (now,),
        )
        rows = await cursor.fetchall()
        return [ArgonPayInvoice.from_row(row) for row in rows]

    # ------------------------------------------------------------------ #
    # Дедупликация транзакций (чтобы одна операция не "оплатила" два счёта)
    # ------------------------------------------------------------------ #

    async def is_tx_consumed(self, tx_key: str) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM consumed_transactions WHERE tx_key = ?", (tx_key,)
        )
        return (await cursor.fetchone()) is not None

    async def mark_tx_consumed(self, tx_key: str) -> None:
        await self.conn.execute(
            "INSERT OR IGNORE INTO consumed_transactions (tx_key, consumed_at) VALUES (?, ?)",
            (tx_key, time.time()),
        )
        await self.conn.commit()

    async def cleanup_old_consumed(self, older_than_seconds: float) -> None:
        cutoff = time.time() - older_than_seconds
        await self.conn.execute(
            "DELETE FROM consumed_transactions WHERE consumed_at < ?", (cutoff,)
        )
        await self.conn.commit()
