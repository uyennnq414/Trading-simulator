# Trading Simulator

Foundation for a Vietnamese cash-equity trading simulator. All orders are
simulated internally; this service does not submit orders to any broker.

## Requirements

- Python 3.12+
- Docker Desktop with Docker Compose (or PostgreSQL/Redis installed locally)

## Run locally

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env
alembic upgrade head
uvicorn trading_simulator.app.main:app --reload
```

The default database is SQLite. For the Compose stack, the API uses PostgreSQL
and Redis:

```powershell
docker compose up --build
```

The API health endpoint is `http://127.0.0.1:8000/health`. Run tests with:

```powershell
pytest
```

The local SSI credential form is at `http://127.0.0.1:8000/settings`. The
database encryption key must be generated separately and kept out of source
control, for example:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Set that value as `SSI_CREDENTIAL_ENCRYPTION_KEY` in the local `.env`. Fields
configured in `.env` take precedence and are read-only in the form. The
connection test verifies token issuance only; it does not claim that a UAT
market endpoint is available.

## Schema and integration notes

Alembic migrations are authoritative; do not call `Base.metadata.create_all`
in production. Financial amounts are integer VND, while ratios use Decimal.
Ledger tables are append-only by application convention and corrections must
be represented as reversing entries.

The SSI adapter requests a Market Data token from
`/api/v2/Market/AccessToken`, keeps it in memory for up to eight hours, and
uses `/api/v3/auth/refresh` when it expires. Token and refresh requests are
never logged or returned by the settings page. The private key path is stored
encrypted but is not read or used by Market Data or simulated order handling.

**[CẦN LÀM RÕ]** SSI has not published a fixed UAT market endpoint. The
settings-page connection test validates token issuance only; it does not
claim that a market-data endpoint is reachable. `SSI_BASE_URL` selects the API
base for non-production environments. The provided authentication details do
not specify refresh payload/response field names; the current refresh request
sends the current Bearer token with an empty JSON object and expects an
`accessToken` or `access_token` response field. Confirm this contract with SSI
before production use. The included fake adapter works offline.

## Known unknowns trước production

- Refresh payload/response chính thức của SSI.
- UAT market endpoint.
- Topic name WebSocket chính thức.
- Rate limit threshold thực tế theo gói được cấp.

Trading limits and market rules must be supplied as versioned data with
effective dates. This foundation deliberately does not invent tick sizes,
price bands, fee rates, taxes, settlement dates, or margin thresholds.
Market quote, security-master, and config cache entries use Redis TTLs and
explicit exact-key invalidation; cache misses are returned as `None`.

## Big-O notes

- Indexed entity lookup: O(1) average in the in-memory identity map and
  O(log n) in the database B-tree index.
- Append-only event/ledger write: O(1) amortized in application memory and
  O(log n) per database index maintained.
- Bulk repository methods accept a bounded batch; they do not load a full table.
- Matching, shared-liquidity reservation, NAV updates, and settlement are
  implemented in later phases and will document their hot-path complexity.
