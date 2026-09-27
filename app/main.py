"""A small, fail-closed PayPing adapter behind Mirza's provider contract."""

from __future__ import annotations

import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import AnyHttpUrl, BaseModel, Field, ValidationError

API_PREFIX = "/api/payping/v1"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Settings(BaseModel):
    public_base_url: str = os.getenv("PUBLIC_BASE_URL", "https://getmirza.ir").rstrip("/")
    access_token: str = os.getenv("PAYPING_ACCESS_TOKEN", "")
    api_base_url: str = os.getenv("PAYPING_API_BASE_URL", "https://api.payping.ir").rstrip("/")
    service_api_key: str = os.getenv("PAYPING_SERVICE_API_KEY", "")
    database_path: str = os.getenv("PAYPING_DB", "/data/payping.sqlite3")


settings = Settings()
app = FastAPI(title="Mirza PayPing Payment Provider", version=package_version("mirza-payping-ipg"), docs_url=f"{API_PREFIX}/docs", openapi_url=f"{API_PREFIX}/openapi.json")


class PaymentInput(BaseModel):
    amount: int = Field(gt=0, description="Amount in toman, as required by PayPing v3.")
    callback_url: AnyHttpUrl
    description: str = Field(default="Mirza", max_length=500)
    payer_identity: str | None = Field(default=None, max_length=200)
    payer_name: str | None = Field(default=None, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=255)


class PaymentVerification(BaseModel):
    amount: int = Field(gt=0)


def database() -> sqlite3.Connection:
    path = Path(settings.database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
          id TEXT PRIMARY KEY,
          idempotency_key TEXT UNIQUE,
          amount INTEGER NOT NULL,
          callback_url TEXT NOT NULL,
          description TEXT NOT NULL,
          provider_payment_code TEXT UNIQUE,
          provider_reference TEXT,
          payment_url TEXT,
          status TEXT NOT NULL,
          verified_at TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        )
        """
    )
    return connection


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    db = database()
    try:
        yield db
        db.commit()
    finally:
        db.close()


def require_service_key(x_api_key: str | None = Header(default=None)) -> None:
    if not settings.service_api_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="provider disabled")
    if not x_api_key or not secrets.compare_digest(x_api_key, settings.service_api_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid provider credentials")


def require_provider_configuration() -> None:
    if not settings.access_token:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="provider not configured")


def payment_response(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "uid": row["id"],
        "provider": "payping",
        "amount": row["amount"],
        "status": row["status"],
        "payment_url": row["payment_url"],
        "provider_reference": row["provider_reference"],
        "verified_at": row["verified_at"],
    }


def callback_url(payment_id: str) -> str:
    return f"{settings.public_base_url}{API_PREFIX}/payments/{payment_id}/callback"


def append_result_url(base: str, payment_id: str, payment_status: str) -> str:
    parsed = urlparse(base)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"payment_id": payment_id, "payment_status": payment_status})
    return urlunparse(parsed._replace(query=urlencode(query)))


def provider_value(payload: dict[str, Any], name: str) -> Any:
    """PayPing has used mixed casing in response examples; accept both safely."""
    return payload.get(name) if name in payload else payload.get(name[:1].upper() + name[1:])


@app.get(f"{API_PREFIX}/health")
def health() -> dict[str, str]:
    return {"status": "up", "provider": "payping"}


@app.get(f"{API_PREFIX}/ready")
def ready() -> dict[str, str]:
    require_provider_configuration()
    return {"status": "ready", "provider": "payping"}


@app.post(f"{API_PREFIX}/payments", status_code=status.HTTP_201_CREATED)
async def create_payment(
    payload: PaymentInput,
    x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    _: None = Depends(require_service_key),
) -> dict[str, Any]:
    require_provider_configuration()
    idempotency_key = x_idempotency_key or payload.idempotency_key
    if not idempotency_key:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Idempotency-Key is required")

    with connection() as db:
        previous = db.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
        if previous:
            if previous["amount"] != payload.amount or previous["callback_url"] != str(payload.callback_url):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="idempotency key reused with another payment")
            return payment_response(previous)

    payment_id = str(uuid.uuid4())
    provider_payload = {
        "amount": payload.amount,
        "returnUrl": callback_url(payment_id),
        "clientRefId": payment_id,
        "description": payload.description,
        "payerIdentity": payload.payer_identity,
        "payerName": payload.payer_name,
        "isReversible": False,
    }
    headers = {"Authorization": f"Bearer {settings.access_token}"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(f"{settings.api_base_url}/v3/pay", json=provider_payload, headers=headers)
            response.raise_for_status()
            provider = response.json()
    except httpx.HTTPError as error:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="PayPing did not create payment") from error

    payment_code = provider_value(provider, "paymentCode")
    payment_url = provider_value(provider, "url")
    if not isinstance(payment_code, str) or not isinstance(payment_url, str):
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="invalid PayPing response")

    now = utcnow()
    with connection() as db:
        db.execute(
            """
            INSERT INTO payments (id, idempotency_key, amount, callback_url, description, provider_payment_code,
                                  payment_url, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (payment_id, idempotency_key, payload.amount, str(payload.callback_url), payload.description, payment_code, payment_url, now, now),
        )
        row = db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    return payment_response(row)


@app.get(f"{API_PREFIX}/payments/{{payment_id}}")
def get_payment(payment_id: str, _: None = Depends(require_service_key)) -> dict[str, Any]:
    with connection() as db:
        row = db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="payment not found")
    return payment_response(row)


@app.get(f"{API_PREFIX}/payments/{{payment_id}}/start")
def start_payment(payment_id: str) -> RedirectResponse:
    with connection() as db:
        row = db.execute("SELECT payment_url, status FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="payment not found")
    if row["status"] != "PENDING" or not row["payment_url"]:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="payment cannot be started")
    return RedirectResponse(row["payment_url"], status_code=status.HTTP_303_SEE_OTHER)


@app.api_route(
    f"{API_PREFIX}/payments/{{payment_id}}/callback",
    methods=["GET", "POST"],
    response_model=None,
)
async def payment_callback(payment_id: str, request: Request) -> RedirectResponse | JSONResponse:
    with connection() as db:
        row = db.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not row:
        return JSONResponse({"detail": "payment not found"}, status_code=status.HTTP_404_NOT_FOUND)
    if row["status"] == "SUCCESS":
        return RedirectResponse(append_result_url(row["callback_url"], payment_id, "success"), status_code=303)

    form = await request.form() if request.method == "POST" else request.query_params
    provider_status = str(form.get("status", "0"))
    payment_code = str(form.get("paymentCode", ""))
    client_ref_id = str(form.get("clientRefId", ""))
    payment_ref_id = form.get("paymentRefId")
    if (
        provider_status != "1"
        or payment_code != row["provider_payment_code"]
        or payment_ref_id is None
        or (client_ref_id and client_ref_id != payment_id)
    ):
        with connection() as db:
            db.execute("UPDATE payments SET status = 'FAILED', updated_at = ? WHERE id = ?", (utcnow(), payment_id))
        return RedirectResponse(append_result_url(row["callback_url"], payment_id, "failed"), status_code=303)

    require_provider_configuration()
    try:
        reference = int(str(payment_ref_id))
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{settings.api_base_url}/v3/pay/verify",
                json={"paymentRefId": reference, "paymentCode": payment_code, "amount": row["amount"]},
                headers={"Authorization": f"Bearer {settings.access_token}"},
            )
            if response.status_code in {202, 502}:
                return JSONResponse({"status": "verifying", "payment_id": payment_id}, status_code=202)
            response.raise_for_status()
            verified = response.json()
    except (ValueError, httpx.HTTPError):
        return JSONResponse({"status": "verification_failed", "payment_id": payment_id}, status_code=502)

    try:
        verified_amount = PaymentVerification.model_validate(verified).amount
    except ValidationError:
        return JSONResponse({"status": "verification_mismatch", "payment_id": payment_id}, status_code=502)
    if verified_amount != row["amount"]:
        return JSONResponse({"status": "verification_mismatch", "payment_id": payment_id}, status_code=502)

    with connection() as db:
        db.execute(
            "UPDATE payments SET status = 'SUCCESS', provider_reference = ?, verified_at = ?, updated_at = ? WHERE id = ?",
            (str(reference), utcnow(), utcnow(), payment_id),
        )
    return RedirectResponse(append_result_url(row["callback_url"], payment_id, "success"), status_code=303)
