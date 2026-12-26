from .domain import AmbiguousTimeout, Payment, TERMINAL
from .provider import Provider
from .store import PaymentStore


class PaymentService:
    def __init__(self, store: PaymentStore, provider: Provider) -> None:
        self.store, self.provider = store, provider

    def create(self, key: str, amount_minor: int, currency: str) -> tuple[Payment, bool]:
        payment, owner = self.store.reserve(key, amount_minor, currency)
        if not owner:
            # Replays are reads, not sends. The existing operation is the answer.
            return payment, False
        try:
            result = self.provider.charge(payment)
        except AmbiguousTimeout:
            return self.store.mark_unknown(payment.id), True
        return self.store.finalize(payment.id, result), True

    def reconcile(self, payment_id: str) -> Payment | None:
        payment = self.store.get(payment_id)
        if payment is None or payment.state in TERMINAL:
            return payment
        try:
            result = self.provider.inquire(payment.id)
        except AmbiguousTimeout:
            return self.store.mark_unknown(payment.id)
        if result is None:
            # Absence may indicate an in-flight call or eventual consistency.
            # Do not classify it as a decline or initiate a second charge.
            return self.store.mark_unknown(payment.id)
        return self.store.finalize(payment.id, result)
