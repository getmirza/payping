# PayPing provider for Mirza

Independent PayPing adapter for Mirza's payment-tool contract. It exposes only
PayPing's implementation behind the stable public path:

`https://getmirza.ir/api/payping/v1`

## Contract

- `POST /payments` — create a payment; requires `X-API-Key` and
  `Idempotency-Key`.
- `GET /payments/{id}` — read payment state; requires `X-API-Key`.
- `GET /payments/{id}/start` — redirect the payer to PayPing.
- `GET|POST /payments/{id}/callback` — PayPing return URL; verifies the
  payment before redirecting to the caller's callback URL.

Amounts are in **toman**, matching PayPing v3. The service fails closed: no
payment can be created until both `PAYPING_ACCESS_TOKEN` and
`PAYPING_SERVICE_API_KEY` are configured in the untracked `.env` file.

## Run

```bash
cp .env.example .env
docker compose up -d --build
```

The adapter persists its state in Docker volume `payping-data`. It never stores
the PayPing access token in its database or exposes it through the API.

## Verification

```bash
pip install -r requirements-dev.txt
pytest -q
```

PayPing's current v3 flow is defined in its official OpenAPI specification:
https://docs.payping.ir/
