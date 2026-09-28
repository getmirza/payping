# PayPing provider for Mirza

Independent PayPing adapter for Mirza's payment-tool contract. It exposes only
PayPing's implementation behind the stable public path:

`https://getmirza.ir/api/payping/v1`

## Contract

- `POST /payments` — create a payment from Shop after it validates the
  `create:finance/ipg/payment` scope. Requires `Idempotency-Key`.
- `GET /payments/{id}` — internal payment status lookup from Shop.
- `GET /payments/{id}/start` — redirect the payer to PayPing.
- `GET|POST /payments/{id}/callback` — PayPing return URL; verifies the
  payment before redirecting to the caller's callback URL.

Amounts are in **toman**, matching PayPing v3. The service fails closed: no
payment can be created until `PAYPING_ACCESS_TOKEN` is configured in the
untracked `.env` file. Traefik exposes only the payer start route and provider
callback; creation and status routes are not exposed through Traefik.

## Run

```bash
cp .env.example .env
cd ..
docker compose --profile commerce up -d --build payping
```

The adapter stores current payment state in its own MongoDB database,
`mirza_payping`. On first startup, existing SQLite rows from `/data/payping.sqlite3`
are imported without overwriting MongoDB records. The SQLite file remains mounted
for rollback. The PayPing access token is never stored in MongoDB or returned by
the API.

## Verification

```bash
uv run --extra dev pytest -q
```

PayPing's current v3 flow is defined in its official OpenAPI specification:
https://docs.payping.ir/
