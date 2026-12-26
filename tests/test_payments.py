from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient

from app.domain import AmbiguousTimeout, State
from app.main import create_app
from app.provider import FakeProvider
from app.store import PaymentStore


PAYLOAD = {"amount_minor": 4200, "currency": "USD"}
HEADERS = {"Idempotency-Key": "checkout-order-001"}


class CountingProvider:
    def __init__(self, base: FakeProvider) -> None:
        self.base = base
        self._lock = Lock()
        self.charges = 0
        self.inquiries = 0

    def charge(self, payment):
        with self._lock:
            self.charges += 1
        return self.base.charge(payment)

    def inquire(self, operation_id):
        with self._lock:
            self.inquiries += 1
        return self.base.inquire(operation_id)


class PausedProvider(CountingProvider):
    def __init__(self, base):
        super().__init__(base)
        self.entered, self.release = Event(), Event()

    def charge(self, payment):
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise AssertionError("test failed to release provider")
        return super().charge(payment)


class PaymentsTest(unittest.TestCase):
    def setUp(self):
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.path = Path(self.work.name)

    def provider(self, mode="success"):
        return CountingProvider(FakeProvider(self.path / "provider.sqlite3", mode))

    def client(self, provider):
        return TestClient(create_app(self.path, provider=provider))

    def post(self, client, payload=PAYLOAD, headers=HEADERS):
        return client.post("/payments", json=payload, headers=headers)

    def test_create_and_exact_replay_persisted_across_app_restart(self):
        provider = self.provider()
        with self.client(provider) as client:
            first = self.post(client)
            self.assertEqual(201, first.status_code)
            self.assertEqual("succeeded", first.json()["state"])
            self.assertEqual(first.json(), client.get(first.headers["location"]).json())
        # New service and provider instances, same independent databases.
        restarted = self.provider()
        with self.client(restarted) as client:
            second = self.post(client)
            self.assertEqual(200, second.status_code)
            self.assertEqual(first.json(), second.json())
        self.assertEqual(1, provider.charges)
        self.assertEqual(0, restarted.charges)
        self.assertEqual(1, restarted.base.operation_count())

    def test_key_reuse_with_changed_amount_or_currency_conflicts(self):
        provider = self.provider()
        with self.client(provider) as client:
            first = self.post(client)
            self.assertEqual(201, first.status_code)
            for payload in ({"amount_minor": 4300, "currency": "USD"},
                            {"amount_minor": 4200, "currency": "EUR"}):
                self.assertEqual(409, self.post(client, payload=payload).status_code)
            self.assertEqual(first.json(), client.get(first.headers["location"]).json())
        self.assertEqual(1, provider.charges)

    def test_timeout_after_commit_only_inquires_and_replays_same_operation(self):
        provider = self.provider("timeout-after-commit")
        with self.client(provider) as client:
            first = self.post(client)
            self.assertEqual(202, first.status_code)
            self.assertEqual("unknown", first.json()["state"])
            self.assertIsNone(first.json()["provider_reference"])
            replay = self.post(client)
            self.assertEqual(202, replay.status_code)
            self.assertEqual(first.json(), replay.json())
            self.assertEqual(1, provider.base.operation_count())
            recovered = client.post(first.headers["location"] + "/reconcile")
            self.assertEqual(200, recovered.status_code)
            self.assertEqual("succeeded", recovered.json()["state"])
            self.assertEqual(first.json()["id"], recovered.json()["id"])
            self.assertEqual(recovered.json(), self.post(client).json())
            self.assertEqual(recovered.json(), client.post(first.headers["location"] + "/reconcile").json())
        self.assertEqual(1, provider.charges)
        self.assertEqual(1, provider.inquiries)
        self.assertEqual(1, provider.base.operation_count())

    def test_timeout_before_commit_not_found_stays_unknown_no_second_send(self):
        provider = self.provider("timeout-before-commit")
        with self.client(provider) as client:
            first = self.post(client)
            self.assertEqual(202, first.status_code)
            for _ in range(2):
                result = client.post(first.headers["location"] + "/reconcile")
                self.assertEqual(202, result.status_code)
                self.assertEqual("unknown", result.json()["state"])
            self.assertEqual(first.json(), self.post(client).json())
        self.assertEqual(1, provider.charges)
        self.assertEqual(2, provider.inquiries)
        self.assertEqual(0, provider.base.operation_count())

    def test_decline_is_terminal_and_not_a_transport_failure(self):
        provider = self.provider("decline")
        with self.client(provider) as client:
            first = self.post(client)
            self.assertEqual(201, first.status_code)
            self.assertEqual("declined", first.json()["state"])
            self.assertEqual(first.json(), self.post(client).json())
            self.assertEqual(first.json(), client.post(first.headers["location"] + "/reconcile").json())
        self.assertEqual(1, provider.charges)
        self.assertEqual(0, provider.inquiries)

    def test_concurrent_replays_cannot_own_second_charge(self):
        provider = PausedProvider(FakeProvider(self.path / "provider.sqlite3"))
        with self.client(provider) as client, ThreadPoolExecutor(max_workers=8) as pool:
            original = pool.submit(self.post, client)
            try:
                self.assertTrue(provider.entered.wait(timeout=5))
                duplicates = [pool.submit(self.post, client) for _ in range(5)]
                seen = [job.result(timeout=5) for job in duplicates]
                self.assertEqual({202}, {r.status_code for r in seen})
                ids = {r.json()["id"] for r in seen}
                self.assertEqual(1, len(ids))
                self.assertEqual(409, self.post(client, payload={"amount_minor": 4300, "currency": "USD"}).status_code)
                # Inquiry races with the initial provider call: not found is unknown.
                reconciled = client.post(seen[0].headers["location"] + "/reconcile")
                self.assertEqual("unknown", reconciled.json()["state"])
            finally:
                provider.release.set()
            first = original.result(timeout=5)
            self.assertEqual(201, first.status_code)
            self.assertEqual(ids, {first.json()["id"]})
            self.assertEqual("succeeded", first.json()["state"])
            self.assertEqual(first.json(), self.post(client).json())
        self.assertEqual(1, provider.charges)
        self.assertEqual(1, provider.base.operation_count())

    def test_process_crash_after_provider_commit_is_recoverable_by_inquiry(self):
        store = PaymentStore(self.path / "payments.sqlite3")
        payment, owner = store.reserve(HEADERS["Idempotency-Key"], PAYLOAD["amount_minor"], "USD")
        self.assertTrue(owner)
        fake = FakeProvider(self.path / "provider.sqlite3")
        received = fake.charge(payment)  # Simulate crash before local finalize.
        provider = self.provider()
        with self.client(provider) as client:
            self.assertEqual("pending", self.post(client).json()["state"])
            recovery = client.post(f"/payments/{payment.id}/reconcile")
            self.assertEqual("succeeded", recovery.json()["state"])
            self.assertEqual(received.reference, recovery.json()["provider_reference"])
        self.assertEqual(0, provider.charges)
        self.assertEqual(1, provider.inquiries)
        self.assertEqual(1, fake.operation_count())

    def test_stale_timeout_cannot_regress_terminal_state(self):
        store = PaymentStore(self.path / "payments.sqlite3")
        payment, _ = store.reserve(HEADERS["Idempotency-Key"], 4200, "USD")
        result = FakeProvider(self.path / "provider.sqlite3").charge(payment)
        self.assertEqual(State.SUCCEEDED, store.finalize(payment.id, result).state)
        self.assertEqual(State.SUCCEEDED, store.mark_unknown(payment.id).state)

    def test_validation_and_missing_id(self):
        provider = self.provider()
        with self.client(provider) as client:
            for payload in ({"amount_minor": 0, "currency": "USD"},
                            {"amount_minor": 1.5, "currency": "USD"},
                            {"amount_minor": "4200", "currency": "USD"},
                            {"amount_minor": 4200, "currency": "GBP"},
                            {**PAYLOAD, "extra": True}):
                self.assertEqual(422, self.post(client, payload=payload).status_code)
            self.assertEqual(422, self.post(client, headers={}).status_code)
            self.assertEqual(422, self.post(client, headers={"Idempotency-Key": "short"}).status_code)
            self.assertEqual(404, client.get(f"/payments/{uuid4()}").status_code)
            self.assertEqual(404, client.post(f"/payments/{uuid4()}/reconcile").status_code)
        self.assertEqual(0, provider.charges)


if __name__ == "__main__":
    unittest.main()
