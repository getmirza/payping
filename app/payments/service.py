import logging
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from app.payments.schemas import PaymentInput, PaymentVerification
from app.payments.store import PaymentStore
from app.settings import Settings


def utcnow() -> datetime:
    return datetime.now(UTC)


def append_result_url(base: str, payment_id: str, payment_status: str) -> str:
    parsed = urlparse(base)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({"payment_id": payment_id, "payment_status": payment_status})
    return urlunparse(parsed._replace(query=urlencode(query)))


def provider_value(payload: dict[str, Any], name: str) -> Any:
    return (
        payload.get(name)
        if name in payload
        else payload.get(name[:1].upper() + name[1:])
    )


def matches_request(payment: dict[str, Any], payload: PaymentInput) -> bool:
    return all(
        payment.get(field) == value
        for field, value in {
            "amount": payload.amount,
            "callback_url": str(payload.callback_url),
            "description": payload.description,
            "payer_identity": payload.payer_identity,
            "payer_name": payload.payer_name,
        }.items()
    )


def provider_error(response: httpx.Response) -> tuple[str | None, str]:
    try:
        payload = response.json()
    except ValueError:
        return None, "PayPing rejected payment creation"
    if not isinstance(payload, dict):
        return None, "PayPing rejected payment creation"

    metadata = payload.get("metaData") or payload.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    code = metadata.get("code") or payload.get("code")
    errors = metadata.get("errors") or payload.get("errors") or []
    message = "PayPing rejected payment creation"
    first_error = (
        next((item for item in errors if isinstance(item, dict)), None)
        if isinstance(errors, list)
        else None
    )
    if first_error:
        message = str(first_error.get("message") or message)
    elif payload.get("title"):
        message = str(payload["title"])
    return (str(code) if code is not None else None), message[:300]


async def create_payment(
    store: PaymentStore,
    settings: Settings,
    payload: PaymentInput,
    idempotency_key: str,
) -> dict[str, Any]:
    payment: dict[str, Any] | None = None
    previous = await store.get_by_idempotency_key(idempotency_key)
    if previous:
        if not matches_request(previous, payload):
            raise HTTPException(
                status_code=409, detail="idempotency key reused with another payment"
            )
        if previous["status"] == "PENDING":
            return previous
        if previous["status"] == "FAILED" and await store.retry_failed(
            previous["uid"], utcnow()
        ):
            payment = previous
            payment["status"] = "CREATING"
        else:
            latest = await store.get_by_idempotency_key(idempotency_key)
            if latest and latest["status"] == "PENDING":
                return latest
            raise HTTPException(
                status_code=409, detail="payment creation is already in progress"
            )

    if payment is None:
        payment_id = str(uuid.uuid4())
        now = utcnow()
        payment = {
            "uid": payment_id,
            "idempotency_key": idempotency_key,
            "amount": payload.amount,
            "callback_url": str(payload.callback_url),
            "description": payload.description,
            "payer_identity": payload.payer_identity,
            "payer_name": payload.payer_name,
            "provider_payment_code": None,
            "payment_url": None,
            "provider_reference": None,
            "status": "CREATING",
            "verified_at": None,
            "created_at": now,
            "updated_at": now,
        }
        if not await store.reserve(payment):
            previous = await store.get_by_idempotency_key(idempotency_key)
            if (
                previous
                and matches_request(previous, payload)
                and previous["status"] == "PENDING"
            ):
                return previous
            raise HTTPException(
                status_code=409, detail="payment creation is already in progress"
            )
        payment_id = payment["uid"]
    else:
        payment_id = payment["uid"]

    provider_payload = {
        "amount": payload.amount,
        "returnUrl": f"{settings.public_base_url}/api/payping/v1/payments/{payment_id}/callback",
        "clientRefId": payment_id,
        "description": payload.description,
        "payerIdentity": payload.payer_identity,
        "payerName": payload.payer_name,
        "isReversible": False,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"{settings.api_base_url}/v3/pay",
                json=provider_payload,
                headers={"Authorization": f"Bearer {settings.access_token}"},
            )
            response.raise_for_status()
            provider = response.json()
    except httpx.HTTPStatusError as error:
        status_code = error.response.status_code
        if 400 <= status_code < 500 and status_code not in {408, 409}:
            failure_code, failure_message = provider_error(error.response)
            await store.update(
                payment_id,
                {
                    "status": "FAILED",
                    "failure_code": failure_code,
                    "failure_message": failure_message,
                    "updated_at": utcnow(),
                },
            )
            logging.warning(
                "PayPing rejected payment creation status=%s code=%s message=%s",
                status_code,
                failure_code,
                failure_message,
            )
            if failure_code == "102":
                raise HTTPException(
                    status_code=503,
                    detail={
                        "code": "payping_gateway_not_active",
                        "message": "درگاه پی‌پینگ برای پذیرنده فعال نیست. فعال‌سازی را از پنل پی‌پینگ پیگیری کنید.",
                    },
                ) from error
        else:
            await store.update(
                payment_id, {"status": "CREATION_UNKNOWN", "updated_at": utcnow()}
            )
        raise HTTPException(
            status_code=502, detail="PayPing did not create payment"
        ) from error
    except (httpx.HTTPError, ValueError) as error:
        await store.update(
            payment_id, {"status": "CREATION_UNKNOWN", "updated_at": utcnow()}
        )
        raise HTTPException(
            status_code=502, detail="PayPing did not create payment"
        ) from error

    payment_code = provider_value(provider, "paymentCode")
    payment_url = provider_value(provider, "url")
    if not isinstance(payment_code, str) or not isinstance(payment_url, str):
        await store.update(
            payment_id, {"status": "CREATION_UNKNOWN", "updated_at": utcnow()}
        )
        raise HTTPException(status_code=502, detail="invalid PayPing response")

    await store.update(
        payment_id,
        {
            "provider_payment_code": payment_code,
            "payment_url": payment_url,
            "status": "PENDING",
            "updated_at": utcnow(),
        },
    )
    payment.update({
        "provider_payment_code": payment_code,
        "payment_url": payment_url,
        "status": "PENDING",
    })
    return payment


def response(payment: dict[str, Any]) -> dict[str, Any]:
    return {
        "uid": payment["uid"],
        "provider": "payping",
        "amount": payment["amount"],
        "status": payment["status"],
        "payment_url": payment["payment_url"],
        "provider_reference": payment.get("provider_reference"),
        "verified_at": payment.get("verified_at"),
    }


async def verify_callback(
    payment: dict[str, Any],
    settings: Settings,
    request_payload: dict[str, Any],
) -> str:
    if str(request_payload.get("paymentCode", "")) != payment[
        "provider_payment_code"
    ] or (
        request_payload.get("clientRefId")
        and request_payload["clientRefId"] != payment["uid"]
    ):
        return "INVALID"
    if str(request_payload.get("status", "0")) != "1":
        return "FAILED"
    if request_payload.get("paymentRefId") is None:
        return "INVALID"
    try:
        reference = int(str(request_payload["paymentRefId"]))
        async with httpx.AsyncClient(timeout=20) as client:
            result = await client.post(
                f"{settings.api_base_url}/v3/pay/verify",
                json={
                    "paymentRefId": reference,
                    "paymentCode": payment["provider_payment_code"],
                    "amount": payment["amount"],
                },
                headers={"Authorization": f"Bearer {settings.access_token}"},
            )
            if result.status_code in {202, 502}:
                return "VERIFYING"
            result.raise_for_status()
            verified = PaymentVerification.model_validate(result.json())
    except (ValueError, httpx.HTTPError, ValidationError):
        return "VERIFYING"
    return "SUCCESS" if verified.amount == payment["amount"] else "VERIFYING"
