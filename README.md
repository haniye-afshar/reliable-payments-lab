# Reliable Payments Lab

**An isolated FastAPI reference project for analyzing payment idempotency, ambiguous outcomes and reconciliation.**

A client timed out after sending a request. Should it pay again? This demo makes the important distinction between *no response* and *no side effect* explicit. It uses fictional integer amounts and simulated provider outcomes; it never handles card data, customer data, real accounts or real money.

## Run locally

Python 3.12. Dependencies are pinned to the versions tested with this project; `unittest` comes with Python.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -v
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000/docs>. Use the `Idempotency-Key` header and a JSON body. The key must be 8–128 characters (letters, digits, `.`, `_`, `:`, `-`); `amount_minor` is a strictly positive integer in minor currency units, not a floating-point major-unit amount. The demo supports USD and EUR.

```bash
curl -i -X POST http://127.0.0.1:8000/payments \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-checkout-001' \
  -d '{"amount_minor":4200,"currency":"USD"}'
```

First successful request: `201 Created`, `state: succeeded`, a stable UUID, and a `Location` header. Repeat the command with the same key and payload: `200 OK`, the same ID and provider reference. Change the amount while retaining the key: `409 Conflict`. Try a fresh key for a new operation.

## Recover an ambiguous outcome

Stop the local server and start a fresh disposable demo with an independent directory:

```bash
PAYMENTS_DATA_DIR=.demo-data/timeout DEMO_PROVIDER_MODE=timeout-after-commit \
  uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

Execute the first curl command again. The provider ledger commits, but the simulation then raises a transport timeout. The API returns `202 Accepted`, `state: unknown`. Repeating exactly the same POST does not call `charge` again. Copy the UUID from the response:

```bash
PAYMENT_ID='<uuid-from-response>'
curl -i "http://127.0.0.1:8000/payments/$PAYMENT_ID"
curl -i -X POST "http://127.0.0.1:8000/payments/$PAYMENT_ID/reconcile"
```

The second command queries the provider ledger using the original operation ID and finalizes the local row to `succeeded`. It does not create another charge.

Other provider modes:

| `DEMO_PROVIDER_MODE` | External outcome | API before reconciliation | After inquiry |
|---|---|---|---|
| `success` (default) | Accepted | `201 succeeded` | terminal, no inquiry |
| `decline` | Definitive decline | `201 declined` (operation resource created) | terminal, no inquiry |
| `timeout-after-commit` | Accepted, response lost | `202 unknown` | `200 succeeded` |
| `timeout-before-commit` | Nothing committed | `202 unknown` | `202 unknown` (no proof of decline) |

Use a new demo data directory or a new key when experimenting with another mode. Local files persist across restarts. Never expose this demonstration server publicly: it has no authentication or tenant isolation.

## Architecture

```mermaid
flowchart LR
    C[Client] -->|POST /payments + key| A[FastAPI]
    A --> S[Payment service]
    S -->|short write transaction| DB[(Operation store / SQLite)]
    S -->|owner only: charge by operation ID| P[Simulated provider]
    P --> L[(Independent provider ledger)]
    A -->|POST /payments/:id/reconcile| S
    S -->|inquire same operation ID| P
    P -->|definitive outcome or unknown| S
    S -->|monotonic finalize| DB
```

Two separate SQLite files intentionally model the local database and the provider as distinct consistency boundaries. There is no distributed transaction encompassing both systems.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Payment API
    participant D as Local store
    participant P as Provider
    C->>A: POST /payments [key]
    A->>D: Reserve pending row + UUID (commit)
    D-->>A: Initial sender owns operation
    A->>P: charge(UUID)
    Note over P: independent ledger commits
    P--xA: Timeout after side effect
    A->>D: Mark unknown (unless terminal)
    A-->>C: 202 + same operation UUID
    C->>A: Repeat POST with same key
    A->>D: Lookup existing row
    A-->>C: 202 + same UUID
    C->>A: POST /payments/UUID/reconcile
    A->>P: inquire(UUID)
    P-->>A: Succeeded + provider reference
    A->>D: Finalize terminal state
    A-->>C: 200 succeeded
```

## State model and design choices

| State | Meaning | Allowed next state |
|---|---|---|
| `pending` | Durable intent recorded; initial send may be in-flight or interrupted | `unknown`, `succeeded`, `declined` |
| `unknown` | No definitive provider result; do not make a new charge | `succeeded`, `declined` |
| `succeeded` | Definitive provider success with reference | none |
| `declined` | Definitive provider decline with reference | none |

- **Reservation:** database-level unique key, `BEGIN IMMEDIATE`, and comparison of the normalized, validated tuple `(amount_minor, currency)`. The schema is the authority, not a process-local mutex. Within this single-merchant demo, identical input under a key returns the existing operation and mismatched input returns `409`.
- **Isolation:** the initial owner performs provider I/O after reservation commits. Concurrent duplicates see a durable row and cannot submit the same operation a second time. No DB write lock is held during provider interaction.
- **Replay semantics:** the resource identity and payload stay stable while state advances. It is not a cache of the exact first HTTP response. Pending or unknown is `202`; terminal replays are `200`.
- **Reconciliation:** query by the original UUID. No blind resend, and absence of a provider record is *not* enough to prove the operation failed. Terminal states are guarded by conditional updates so a stale timeout cannot overwrite success or decline. The fake provider also independently enforces unique operation IDs.
- **Crash windows:** a process may die between reservation and provider dispatch, or after the provider commits before local finalization. Inquiry can resolve the latter. The former may remain unknown because this intentionally conservative demo does not perform an automatic second send.

### Why not claim exactly-once delivery?

A local transaction cannot atomically commit a remote payment. A timeout is not a definitive rejection. This design prevents repeated dispatch by a duplicate API request, persists uncertainty, and supports reconciliation of definitive provider facts. It deliberately prioritizes avoiding a duplicate irreversible side effect over automatic progress when the result cannot be established.

A production implementation requires a provider-documented idempotency and inquiry contract; durable dispatch/reconciliation workers with time-bounded claims; backoff, alerting and escalation for aged unknowns; and safe recovery of unsent intents. A retry is only appropriate if the provider guarantees safe use of the **same operation ID** or proves no prior effect; do not merely generate a new ID. Add scoped uniqueness `(tenant_id, idempotency_key)`, authorization and abuse limits, audited state transitions, a database with suitable locking/isolation (e.g., PostgreSQL), observability, and explicit handling of retention and provider conflicts. SQLite WAL serializes writers in this small single-host example; it is not evidence of multi-host or high-load production scalability. No arbitrary retry count or availability/latency claim is made here.

## Repository map

```text
app/domain.py     States, immutable entities, provider result and errors
app/store.py      SQLite reservation, transition guards and reads
app/provider.py   Provider interface and synthetic independent ledger
app/service.py    Idempotent orchestration and inquiry
app/main.py       FastAPI factory, validated input and API contract
tests/            API integration tests + focused persistence invariant
```

## Test evidence

Run `python -m unittest discover -v`. The suite covers API validation, exact replays across new app instances, key conflicts, success, definitive decline, timeout before/after provider commit, concurrent duplicate requests racing an unresolved inquiry, simulated process interruption after provider commit, and terminal-state monotonicity. The provider call count and persisted ledger count are asserted independently, not inferred from response IDs. All data lives in temporary directories during tests.

The optional end-to-end loopback test, `python -m tests.smoke_http`, starts Uvicorn and exercises its HTTP entry point, including OpenAPI, an ambiguous initial response, an exact replay and successful reconciliation. It ran successfully in the creation environment.

The shipped suite ran successfully on Python 3.12.16 with the pinned package versions in the creation environment. The installed Starlette release emitted an `httpx` TestClient deprecation warning but did not fail. Installation into a fresh environment and production provider contracts are not asserted by this result.

## Demo boundaries

This is newly written, AI-assisted fictitious code prepared as a technical portfolio demonstration for review and adaptation. Do not treat it as a financial product, a real payment integration, production infrastructure, a security-reviewed application, or proof of employer results. No confidential implementation or real credentials are included.
