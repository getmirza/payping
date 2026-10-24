from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pymongo.errors import PyMongoError

from app.payments.schemas import PaymentInput
from app.payments.service import (
    REVIEW,
    append_result_url,
    check_callback,
    create_payment,
    reconcile_payment,
    record_failure,
    record_review,
    record_success,
    response,
    utcnow,
    verify_reference,
)
from app.payments.store import PaymentStore
from app.settings import Settings

router = APIRouter()
API_PREFIX = "/api/payping/v1"


def store(request: Request) -> PaymentStore:
    return request.app.state.payment_store


def configuration(request: Request) -> Settings:
    return request.app.state.settings


@router.get(f"{API_PREFIX}/health")
async def health() -> dict[str, str]:
    return {"status": "up", "provider": "payping"}


@router.get(f"{API_PREFIX}/ready")
async def ready(request: Request) -> dict[str, str]:
    if not configuration(request).access_token or not hasattr(
        request.app.state, "mongo_client"
    ):
        raise HTTPException(status_code=503, detail="provider not configured")
    try:
        await request.app.state.mongo_client.admin.command("ping")
    except PyMongoError as error:
        raise HTTPException(
            status_code=503, detail="payment storage unavailable"
        ) from error
    return {"status": "ready", "provider": "payping"}


@router.post(f"{API_PREFIX}/payments", status_code=status.HTTP_201_CREATED)
async def create(
    payload: PaymentInput,
    request: Request,
    x_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    settings = configuration(request)
    if not settings.access_token:
        raise HTTPException(status_code=503, detail="provider not configured")
    idempotency_key = x_idempotency_key or payload.idempotency_key
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key is required")
    return response(
        await create_payment(store(request), settings, payload, idempotency_key)
    )


@router.get(f"{API_PREFIX}/payments/{{payment_id}}")
async def get_payment(payment_id: str, request: Request) -> dict[str, Any]:
    payment = await store(request).get(payment_id)
    if not payment:
        raise HTTPException(status_code=404, detail="payment not found")
    return response(payment)


@router.get(f"{API_PREFIX}/payments/{{payment_id}}/start")
async def start_payment(payment_id: str, request: Request) -> RedirectResponse:
    payment = await store(request).get(payment_id)
    if not payment:
        raise HTTPException(status_code=404, detail="payment not found")
    if payment["status"] != "PENDING" or not payment.get("payment_url"):
        raise HTTPException(status_code=409, detail="payment cannot be started")
    return RedirectResponse(payment["payment_url"], status_code=303)


@router.api_route(
    f"{API_PREFIX}/payments/{{payment_id}}/callback",
    methods=["GET", "POST"],
    response_model=None,
)
async def callback(
    payment_id: str, request: Request
) -> RedirectResponse | JSONResponse:
    payment = await store(request).get(payment_id)
    if not payment:
        return JSONResponse({"detail": "payment not found"}, status_code=404)
    if payment["status"] == "SUCCESS":
        return RedirectResponse(
            append_result_url(payment["callback_url"], payment_id, "success"),
            status_code=303,
        )

    form = dict(
        await request.form() if request.method == "POST" else request.query_params
    )
    settings = configuration(request)
    payments = store(request)
    state = check_callback(payment, form)
    if state == "INVALID":
        return JSONResponse({"detail": "invalid payment callback"}, status_code=400)
    if state == "FAILED":
        payment = await record_failure(
            payments,
            payment,
            reason="payer_cancelled_or_failed",
            gateway_code=str(form.get("status", "")) or None,
            source="callback",
        )
    else:
        reference = str(form["paymentRefId"])
        verdict = await verify_reference(payment, settings, reference)
        if verdict == "SUCCESS":
            payment = await record_success(
                payments, payment, reference, source="callback"
            )
        elif payment["status"] == "PENDING":
            # Keep the reference so the reconciler can retry verify later;
            # PayPing offers no way to verify without it.
            await payments.update(
                payment_id, {"callback_reference": reference, "updated_at": utcnow()}
            )
            if verdict.startswith(REVIEW):
                payment = await record_review(
                    payments, payment, verdict, source="callback"
                )
    # Every outcome returns the payer to Shop, which shows the purchase state.
    return RedirectResponse(
        append_result_url(
            payment["callback_url"], payment_id, str(payment["status"]).lower()
        ),
        status_code=303,
    )


@router.post(f"{API_PREFIX}/payments/{{payment_id}}/reconcile")
async def reconcile(payment_id: str, request: Request) -> dict[str, Any]:
    """
    Settle an open payment (internal only: Traefik routes just start/callback).

    Called by Shop's payment reconciler; safe to repeat and to race the callback.
    """
    payment = await store(request).get(payment_id)
    if not payment:
        raise HTTPException(status_code=404, detail="payment not found")
    payment = await reconcile_payment(store(request), configuration(request), payment)
    return response(payment)
