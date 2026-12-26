"""Provider boundary and an entirely fictional, persistent provider ledger."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator, Protocol

from .domain import AmbiguousTimeout, Payment, ProviderResult, State


class Provider(Protocol):
    def charge(self, payment: Payment) -> ProviderResult: ...
    def inquire(self, operation_id: str) -> ProviderResult | None: ...


class FakeProvider:
    """Simulates a distinct system. No network calls, real funds, or payment details.

    Modes: success, decline, timeout-after-commit, timeout-before-commit.
    The latter two deliberately return the same ambiguous transport error.
    """
    MODES = {"success", "decline", "timeout-after-commit", "timeout-before-commit"}

    def __init__(self, path: Path, mode: str = "success") -> None:
        if mode not in self.MODES:
            raise ValueError(f"unknown fake provider mode: {mode}")
        self.path, self.mode = path, mode
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS ledger (
                      operation_id TEXT PRIMARY KEY,
                      amount_minor INTEGER NOT NULL,
                      currency TEXT NOT NULL,
                      state TEXT NOT NULL,
                      reference TEXT NOT NULL UNIQUE
                  )""")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        try:
            yield db
        finally:
            db.close()

    def charge(self, payment: Payment) -> ProviderResult:
        if self.mode == "timeout-before-commit":
            raise AmbiguousTimeout()
        state = State.DECLINED if self.mode == "decline" else State.SUCCEEDED
        reference = f"demo-{payment.id}"
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO ledger VALUES (?, ?, ?, ?, ?) ON CONFLICT(operation_id) DO NOTHING",
                           (payment.id, payment.amount_minor, payment.currency, state.value, reference))
                row = db.execute("SELECT amount_minor,currency,state,reference FROM ledger WHERE operation_id=?",
                                 (payment.id,)).fetchone()
                if row[:2] != (payment.amount_minor, payment.currency):
                    raise RuntimeError("provider operation ID reused with different payload")
                result = ProviderResult(State(row[2]), row[3])
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        if self.mode == "timeout-after-commit":
            raise AmbiguousTimeout()
        return result

    def inquire(self, operation_id: str) -> ProviderResult | None:
        with self._connection() as db:
            row = db.execute("SELECT state,reference FROM ledger WHERE operation_id=?", (operation_id,)).fetchone()
        return ProviderResult(State(row[0]), row[1]) if row else None

    def operation_count(self) -> int:
        with self._connection() as db:
            return db.execute("SELECT count(*) FROM ledger").fetchone()[0]
