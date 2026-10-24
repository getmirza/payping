"""Failure recording, verify retries and expiry for PayPing payments."""

import asyncio
import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from test_payments import FakeClient, FakeStore

from app.main import create_app
from app.payments import service
from app.payments.store import PaymentStore
from app.settings import settings


def _payment(
    uid: str = "pay-1",
    *,
    status: str = "PENDING",
    age_minutes: int = 5,
    callback_reference: str | None = None,
) -> dict[str, Any]:
    created = datetime.now(UTC) - timedelta(minutes=age_minutes)
    payment = {
        "uid": uid,
        "idempotency_key": f"{uid}:1",
        "amount": 1250,
        "callback_url": "https://shop.example/paid",
        "description": "Mirza",
        "payer_identity": None,
        "payer_name": None,
        "provider_payment_code": "code-1",
        "payment_url": "https://payping.example/pay/1",
        "provider_reference": None,
        "status": status,
        "verified_at": None,
        "created_at": created,
        "updated_at": created,
    }
    if callback_reference:
        payment["callback_reference"] = callback_reference
    return payment


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"requests": [], "handler": None}
    real_async_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        return state["handler"](request)

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(respond), **kwargs
        ),
    )
    return state


def _client(store: FakeStore) -> TestClient:
    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    return TestClient(
        create_app(
            replace(settings, access_token="token", payment_expiry_minutes=120),
            factory,
        )
    )


def _callback(uid: str = "pay-1", status: str = "1", ref: str = "9001") -> str:
    return (
        f"/api/payping/v1/payments/{uid}/callback"
        f"?status={status}&paymentCode=code-1&paymentRefId={ref}&clientRefId={uid}"
    )


def test_cancel_callback_records_failure_with_audit(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = lambda request: pytest.fail("no verify on a cancel")
    with _client(store) as client:
        response = client.get(_callback(status="0"), follow_redirects=False)
    assert response.status_code == 303
    assert "payment_status=failed" in response.headers["location"]
    stored = store.payments["pay-1"]
    assert stored["status"] == "FAILED"
    assert stored["failure_reason"] == "payer_cancelled_or_failed"
    assert stored["transitions"][-1]["source"] == "callback"


def test_failed_verify_keeps_reference_and_redirects_pending(provider: dict) -> None:
    """Regression: a verify timeout lost the paymentRefId, so no retry was possible."""
    store = FakeStore()
    store.payments["pay-1"] = _payment()

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    provider["handler"] = timeout
    with _client(store) as client:
        response = client.get(_callback(), follow_redirects=False)
    assert response.status_code == 303
    assert "payment_status=pending" in response.headers["location"]
    assert store.payments["pay-1"]["status"] == "PENDING"
    assert store.payments["pay-1"]["callback_reference"] == "9001"


def test_reconcile_retries_verify_with_the_stored_reference(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(callback_reference="9001")
    provider["handler"] = lambda request: httpx.Response(200, json={"amount": 1250})
    with _client(store) as client:
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "SUCCESS"
    assert reconciled["provider_reference"] == "9001"
    body = json.loads(provider["requests"][0].content)
    assert body == {"paymentRefId": 9001, "paymentCode": "code-1", "amount": 1250}
    assert store.payments["pay-1"]["transitions"][-1]["source"] == "reconciler"


def test_reconcile_amount_mismatch_is_never_success(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(callback_reference="9001", age_minutes=600)
    provider["handler"] = lambda request: httpx.Response(200, json={"amount": 10})
    with _client(store) as client:
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"


def test_a_payment_with_a_paid_callback_never_expires(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(callback_reference="9001", age_minutes=6000)
    provider["handler"] = lambda request: httpx.Response(502)
    with _client(store) as client:
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"


def test_no_callback_expires_only_after_the_window(provider: dict) -> None:
    store = FakeStore()
    store.payments["young"] = _payment("young", age_minutes=60)
    store.payments["old"] = _payment("old", age_minutes=121)
    provider["handler"] = lambda request: pytest.fail("nothing to verify")
    with _client(store) as client:
        young = client.post("/api/payping/v1/payments/young/reconcile").json()
        old = client.post("/api/payping/v1/payments/old/reconcile").json()
    assert young["status"] == "PENDING"
    assert old["status"] == "FAILED"
    assert old["failure_reason"] == "expired"


def test_creation_unknown_expires(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(status="CREATION_UNKNOWN", age_minutes=600)
    provider["handler"] = lambda request: pytest.fail("nothing to verify")
    with _client(store) as client:
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "FAILED"
    assert reconciled["failure_reason"] == "creation_failed"


def test_late_verified_callback_replaces_a_recorded_failure(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(status="FAILED")
    provider["handler"] = lambda request: httpx.Response(200, json={"amount": 1250})
    with _client(store) as client:
        response = client.get(_callback(), follow_redirects=False)
    assert "payment_status=success" in response.headers["location"]
    assert store.payments["pay-1"]["status"] == "SUCCESS"


def test_cancel_callback_never_replaces_success(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(status="SUCCESS")
    with _client(store) as client:
        response = client.get(_callback(status="0"), follow_redirects=False)
    assert "payment_status=success" in response.headers["location"]
    assert store.payments["pay-1"]["status"] == "SUCCESS"


def test_reconcile_settled_and_missing(provider: dict) -> None:
    store = FakeStore()
    store.payments["ok"] = _payment("ok", status="SUCCESS")
    provider["handler"] = lambda request: pytest.fail("no provider call")
    with _client(store) as client:
        assert client.post("/api/payping/v1/payments/ok/reconcile").json()[
            "status"
        ] == ("SUCCESS")
        assert client.post("/api/payping/v1/payments/no/reconcile").status_code == 404


MONGO_TEST_URI = os.getenv("MONGO_TEST_URI")


@pytest.mark.skipif(not MONGO_TEST_URI, reason="needs a throwaway MongoDB")
def test_concurrent_transitions_on_real_mongo_apply_once() -> None:
    from pymongo import AsyncMongoClient

    async def scenario() -> tuple[list[Any], dict[str, Any]]:
        client = AsyncMongoClient(MONGO_TEST_URI)
        database = client[f"payping_test_{uuid.uuid4().hex[:8]}"]
        store = PaymentStore(database["payments"], database["migrations"])
        await store.initialize("/nonexistent")
        await store.reserve(_payment())
        entry = service.transition_entry("PENDING", "SUCCESS", source="test")
        results = await asyncio.gather(
            *[
                store.transition("pay-1", ["PENDING"], {"status": "SUCCESS"}, entry)
                for _ in range(10)
            ]
        )
        stored = await store.get("pay-1")
        await client.drop_database(database.name)
        await client.close()
        return results, stored

    results, stored = asyncio.run(scenario())
    assert sum(result is not None for result in results) == 1
    assert len(stored["transitions"]) == 1


def test_rejected_verify_flags_review_immediately(provider: dict) -> None:
    """E.g. "already verified": PayPing cannot confirm the amount, so a human looks."""
    store = FakeStore()
    store.payments["pay-1"] = _payment()
    provider["handler"] = lambda request: httpx.Response(
        409, json={"metaData": {"code": "15", "errors": [{"message": "verified"}]}}
    )
    with _client(store) as client:
        response = client.get(_callback(), follow_redirects=False)
        status = client.get("/api/payping/v1/payments/pay-1").json()
        provider["requests"].clear()
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()

    assert response.status_code == 303
    assert status["status"] == "PENDING"
    assert status["review_required"] is True
    assert status["failure_code"] == "15"
    assert store.payments["pay-1"]["callback_reference"] == "9001"
    assert reconciled["review_required"] is True
    assert provider["requests"] == []  # not retried: needs a human


def test_reconcile_amount_mismatch_flags_review(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(callback_reference="9001")
    provider["handler"] = lambda request: httpx.Response(200, json={"amount": 10})
    with _client(store) as client:
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()
    assert reconciled["status"] == "PENDING"
    assert reconciled["review_required"] is True
    assert reconciled["failure_code"] == "amount_mismatch"


def test_verify_5xx_is_retried_not_reviewed(provider: dict) -> None:
    store = FakeStore()
    store.payments["pay-1"] = _payment(callback_reference="9001")
    provider["handler"] = lambda request: httpx.Response(503)
    with _client(store) as client:
        reconciled = client.post("/api/payping/v1/payments/pay-1/reconcile").json()
    assert reconciled["review_required"] is False


def test_genuine_verify_clears_an_earlier_review_flag(provider: dict) -> None:
    """A forged callback (bogus reference) must not block the real payment."""
    store = FakeStore()
    store.payments["pay-1"] = _payment()

    def verify(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["paymentRefId"] == 666:
            return httpx.Response(400, json={"metaData": {"code": "bad_ref"}})
        return httpx.Response(200, json={"amount": 1250})

    provider["handler"] = verify
    with _client(store) as client:
        client.get(_callback(ref="666"), follow_redirects=False)
        assert store.payments["pay-1"]["review_required"] is True
        response = client.get(_callback(ref="9001"), follow_redirects=False)
        status = client.get("/api/payping/v1/payments/pay-1").json()

    assert "payment_status=success" in response.headers["location"]
    assert status["status"] == "SUCCESS"
    assert status["review_required"] is False
    assert status["failure_code"] is None
