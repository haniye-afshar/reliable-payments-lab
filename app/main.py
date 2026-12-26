"""FastAPI entry point. Run only on a trusted local interface for this demo."""
import os
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .domain import IdempotencyConflict, Payment, State, TERMINAL
from .provider import FakeProvider, Provider
from .service import PaymentService
from .store import PaymentStore


class PaymentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor: Annotated[int, Field(strict=True, gt=0, le=100_000_000)]
    currency: Literal["USD", "EUR"]


class PaymentOutput(BaseModel):
    id: UUID
    amount_minor: int
    currency: str
    state: State
    provider_reference: str | None


def output(payment: Payment) -> PaymentOutput:
    return PaymentOutput(id=UUID(payment.id), amount_minor=payment.amount_minor,
                         currency=payment.currency, state=payment.state,
                         provider_reference=payment.provider_reference)


def create_app(data_dir: Path | None = None, provider: Provider | None = None) -> FastAPI:
    folder = data_dir if data_dir is not None else Path(os.environ.get("PAYMENTS_DATA_DIR", ".demo-data"))
    service = PaymentService(PaymentStore(folder / "payments.sqlite3"),
                             provider if provider is not None else FakeProvider(
                                 folder / "provider.sqlite3", os.environ.get("DEMO_PROVIDER_MODE", "success")))
    app = FastAPI(title="Reliable Payments Lab", version="1.0.0",
                  description="Synthetic idempotency and reconciliation demonstration; does not process real funds.")

    @app.post("/payments", response_model=PaymentOutput, status_code=201,
              responses={200: {"description": "Existing terminal operation"},
                         202: {"description": "Outcome pending/unknown; inquire rather than resend"},
                         409: {"description": "Idempotency key reused for different input"}})
    def post_payment(body: PaymentInput, response: Response,
                     idempotency_key: Annotated[str, Header(min_length=8, max_length=128,
                                                           pattern=r"^[A-Za-z0-9._:-]+$")]) -> PaymentOutput:
        try:
            payment, owner = service.create(idempotency_key, body.amount_minor, body.currency)
        except IdempotencyConflict as exc:
            raise HTTPException(409, "idempotency key already used for different input") from exc
        response.headers["Location"] = f"/payments/{payment.id}"
        response.status_code = 202 if payment.state not in TERMINAL else (201 if owner else 200)
        return output(payment)

    @app.get("/payments/{payment_id}", response_model=PaymentOutput)
    def get_payment(payment_id: UUID) -> PaymentOutput:
        payment = service.store.get(str(payment_id))
        if payment is None:
            raise HTTPException(404, "payment not found")
        return output(payment)

    @app.post("/payments/{payment_id}/reconcile", response_model=PaymentOutput,
              responses={202: {"description": "Outcome remains unresolved"}})
    def reconcile_payment(payment_id: UUID, response: Response) -> PaymentOutput:
        payment = service.reconcile(str(payment_id))
        if payment is None:
            raise HTTPException(404, "payment not found")
        response.status_code = 200 if payment.state in TERMINAL else 202
        return output(payment)

    return app
