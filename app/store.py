"""Durable operation reservation and monotonic state transitions."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator
from uuid import uuid4

from .domain import IdempotencyConflict, Payment, ProviderResult, State


class PaymentStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS payments (
                    id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
                    currency TEXT NOT NULL CHECK(currency IN ('USD', 'EUR')),
                    state TEXT NOT NULL CHECK(state IN ('pending', 'unknown', 'succeeded', 'declined')),
                    provider_reference TEXT,
                    CHECK ((state IN ('succeeded','declined')) = (provider_reference IS NOT NULL))
                )
            """)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @staticmethod
    def _payment(row: sqlite3.Row) -> Payment:
        return Payment(row["id"], row["idempotency_key"], row["amount_minor"],
                       row["currency"], State(row["state"]), row["provider_reference"])

    def reserve(self, key: str, amount_minor: int, currency: str) -> tuple[Payment, bool]:
        """Return the durable record and whether this caller owns the initial send.

        BEGIN IMMEDIATE serializes the short write transaction locally; the unique
        constraint is the persistent invariant. Never hold this lock during I/O.
        """
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT * FROM payments WHERE idempotency_key = ?", (key,)).fetchone()
                if row is not None:
                    payment = self._payment(row)
                    if (payment.amount_minor, payment.currency) != (amount_minor, currency):
                        raise IdempotencyConflict()
                    db.execute("COMMIT")
                    return payment, False
                ident = str(uuid4())
                db.execute("INSERT INTO payments VALUES (?, ?, ?, ?, 'pending', NULL)",
                           (ident, key, amount_minor, currency))
                db.execute("COMMIT")
                return Payment(ident, key, amount_minor, currency, State.PENDING), True
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def get(self, payment_id: str) -> Payment | None:
        with self._connection() as db:
            row = db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
            return self._payment(row) if row is not None else None

    def mark_unknown(self, payment_id: str) -> Payment:
        # Do not let a timeout overwrite a terminal status written by reconciliation.
        with self._connection() as db:
            db.execute("UPDATE payments SET state='unknown' WHERE id=? AND state='pending'", (payment_id,))
        return self._required(payment_id)

    def finalize(self, payment_id: str, result: ProviderResult) -> Payment:
        with self._connection() as db:
            db.execute("""UPDATE payments SET state=?, provider_reference=?
                          WHERE id=? AND state IN ('pending', 'unknown')""",
                       (result.state.value, result.reference, payment_id))
        return self._required(payment_id)

    def _required(self, payment_id: str) -> Payment:
        payment = self.get(payment_id)
        if payment is None:
            raise RuntimeError("reserved payment is missing")
        return payment
