import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from app.payments.schemas import PaymentInput, PaymentVerification
from app.payments.store import PaymentStore
from app.settings import Settings
from app.tracing import get_trace_id

logger = logging.getLogger(__name__)

# verify_reference verdict prefix: PayPing refused verify; a human must look.
REVIEW = "REVIEW"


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
        "failure_code": payment.get("failure_code"),
        "failure_reason": payment.get("failure_reason"),
        "created_at": payment.get("created_at"),
        "review_required": bool(payment.get("review_required")),
    }


def check_callback(payment: dict[str, Any], request_payload: dict[str, Any]) -> str:
    """
    Classify a PayPing callback before any provider call.

    Returns ``INVALID`` (not this payment), ``FAILED`` (PayPing says the payer
    did not pay) or ``PAID`` (PayPing says paid; still needs verify).
    """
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
        int(str(request_payload["paymentRefId"]))
    except ValueError:
        return "INVALID"
    return "PAID"


async def verify_reference(
    payment: dict[str, Any], settings: Settings, reference: str
) -> str:
    """Verify a paid PayPing payment. Returns ``SUCCESS`` or ``VERIFYING``."""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            result = await client.post(
                f"{settings.api_base_url}/v3/pay/verify",
                json={
                    "paymentRefId": int(reference),
                    "paymentCode": payment["provider_payment_code"],
                    "amount": payment["amount"],
                },
                headers={"Authorization": f"Bearer {settings.access_token}"},
            )
            if result.status_code in {202, 502}:
                return "VERIFYING"
            result.raise_for_status()
            verified = PaymentVerification.model_validate(result.json())
    except httpx.HTTPStatusError as error:
        status_code = error.response.status_code
        if 400 <= status_code < 500 and status_code not in {408, 429}:
            # PayPing refused verify after a paid callback (already verified,
            # wrong amount, expired, ...). PayPing v3 offers no status lookup
            # to confirm the amount of an already verified payment, so a
            # human must look now; retrying cannot settle it.
            code, message = provider_error(error.response)
            logger.error(
                "PayPing verify rejected payment=%s status=%s code=%s message=%s",
                payment["uid"],
                status_code,
                code,
                message,
            )
            return f"{REVIEW}:{code or status_code}"
        logger.warning(
            "PayPing verify failed payment=%s status=%s", payment["uid"], status_code
        )
        return "VERIFYING"
    except (ValueError, httpx.HTTPError, ValidationError) as error:
        logger.warning(
            "PayPing verify failed payment=%s error_type=%s",
            payment["uid"],
            type(error).__name__,
        )
        return "VERIFYING"
    if verified.amount != payment["amount"]:
        logger.error(
            "PayPing amount mismatch payment=%s expected=%s reported=%s",
            payment["uid"],
            payment["amount"],
            verified.amount,
        )
        return f"{REVIEW}:amount_mismatch"
    return "SUCCESS"


async def record_review(
    store: PaymentStore, payment: dict[str, Any], verdict: str, *, source: str
) -> dict[str, Any]:
    """Keep the payment open but mark it for a human (Shop flags it at once)."""
    code = verdict.split(":", 1)[1] if ":" in verdict else None
    updated = await store.transition(
        payment["uid"],
        ["PENDING"],
        {
            "review_required": True,
            "failure_code": code,
            "failure_reason": "verify_rejected",
        },
        transition_entry(
            payment["status"],
            payment["status"],
            source=source,
            reason="verify_rejected",
            gateway_code=code,
        ),
    )
    return updated or await store.get(payment["uid"]) or payment


async def verify_callback(
    payment: dict[str, Any],
    settings: Settings,
    request_payload: dict[str, Any],
) -> str:
    state = check_callback(payment, request_payload)
    if state != "PAID":
        return state
    return await verify_reference(
        payment, settings, str(request_payload["paymentRefId"])
    )


def _as_aware(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_expired(payment: dict[str, Any], settings: Settings, now: datetime) -> bool:
    """True once the payment is older than the configured validity window."""
    created_at = _as_aware(payment.get("created_at"))
    if created_at is None:
        return False
    return now - created_at > timedelta(minutes=settings.payment_expiry_minutes)


def transition_entry(
    previous: str,
    new: str,
    *,
    source: str,
    reason: str | None = None,
    gateway_code: str | None = None,
) -> dict[str, Any]:
    """Audit record appended to ``transitions`` for every status change."""
    return {
        "from": previous,
        "to": new,
        "reason": reason,
        "gateway_code": gateway_code,
        "source": source,
        "trace_id": get_trace_id(),
        "at": utcnow(),
    }


async def record_success(
    store: PaymentStore, payment: dict[str, Any], reference: str, *, source: str
) -> dict[str, Any]:
    """Mark a verified payment SUCCESS once (also after a recorded failure)."""
    updated = await store.transition(
        payment["uid"],
        ["PENDING", "FAILED"],
        {
            "status": "SUCCESS",
            "provider_reference": reference,
            "verified_at": utcnow(),
            # A genuine verify settles it: clear any earlier review flag (a
            # forged or stale callback must not block a real payment).
            "review_required": False,
            "failure_code": None,
            "failure_reason": None,
        },
        transition_entry(
            payment["status"], "SUCCESS", source=source, reason="verified"
        ),
    )
    if updated is not None:
        logger.info(
            "PayPing payment transition payment=%s from=%s to=SUCCESS source=%s",
            payment["uid"],
            payment["status"],
            source,
        )
        return updated
    return await store.get(payment["uid"]) or payment


async def record_failure(
    store: PaymentStore,
    payment: dict[str, Any],
    *,
    reason: str,
    gateway_code: str | None,
    source: str,
    from_statuses: tuple[str, ...] = ("PENDING",),
) -> dict[str, Any]:
    """Mark an open payment FAILED once; never replaces SUCCESS."""
    updated = await store.transition(
        payment["uid"],
        list(from_statuses),
        {"status": "FAILED", "failure_code": gateway_code, "failure_reason": reason},
        transition_entry(
            payment["status"],
            "FAILED",
            source=source,
            reason=reason,
            gateway_code=gateway_code,
        ),
    )
    if updated is not None:
        logger.info(
            "PayPing payment transition payment=%s from=%s to=FAILED reason=%s "
            "gateway_code=%s source=%s",
            payment["uid"],
            payment["status"],
            reason,
            gateway_code,
            source,
        )
        return updated
    return await store.get(payment["uid"]) or payment


async def reconcile_payment(
    store: PaymentStore, settings: Settings, payment: dict[str, Any]
) -> dict[str, Any]:
    """
    Settle a payment whose callback did not finish it.

    PayPing v3 verifies only with the ``paymentRefId`` sent in the callback.
    When the callback arrived but verify failed, that reference was stored and
    verify is retried here. Without a callback there is nothing to verify; an
    unverified payment is returned to the payer by the bank, so after the
    validity window the payment is recorded as expired.
    """
    status = payment["status"]
    if status in {"SUCCESS", "FAILED"}:
        return payment
    now = utcnow()
    if status in {"CREATING", "CREATION_UNKNOWN"}:
        if not is_expired(payment, settings, now):
            return payment
        return await record_failure(
            store,
            payment,
            reason="creation_failed",
            gateway_code=None,
            source="reconciler",
            from_statuses=("CREATING", "CREATION_UNKNOWN"),
        )
    if payment.get("review_required"):
        return payment
    reference = payment.get("callback_reference")
    if reference:
        verdict = await verify_reference(payment, settings, str(reference))
        if verdict == "SUCCESS":
            return await record_success(
                store, payment, str(reference), source="reconciler"
            )
        if verdict.startswith(REVIEW):
            return await record_review(store, payment, verdict, source="reconciler")
        return payment
    if is_expired(payment, settings, now):
        return await record_failure(
            store,
            payment,
            reason="expired",
            gateway_code="no_callback",
            source="reconciler",
        )
    return payment
