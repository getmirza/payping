import asyncio
import sqlite3
from dataclasses import replace
from typing import Any

import httpx
from app.main import create_app
from app.payments import service
from app.payments.store import PaymentStore
from app.settings import settings
from fastapi.testclient import TestClient


class FakeStore:
    def __init__(self) -> None:
        self.payments: dict[str, dict[str, Any]] = {}

    async def initialize(self, legacy_path: str) -> None:
        del legacy_path

    async def get_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        return next(
            (p for p in self.payments.values() if p.get("idempotency_key") == key), None
        )

    async def get(self, uid: str) -> dict[str, Any] | None:
        return self.payments.get(uid)

    async def reserve(self, payment: dict[str, Any]) -> bool:
        if await self.get_by_idempotency_key(payment["idempotency_key"]):
            return False
        self.payments[payment["uid"]] = payment.copy()
        return True

    async def retry_failed(self, uid: str, updated_at: Any) -> bool:
        payment = self.payments[uid]
        if payment["status"] != "FAILED":
            return False
        payment.update({"status": "CREATING", "updated_at": updated_at})
        payment.pop("failure_code", None)
        payment.pop("failure_message", None)
        return True

    async def update(self, uid: str, values: dict[str, Any]) -> None:
        self.payments[uid].update(values)

    async def transition(
        self,
        uid: str,
        from_statuses: list[str],
        values: dict[str, Any],
        entry: dict[str, Any],
    ) -> dict[str, Any] | None:
        payment = self.payments.get(uid)
        if payment is None or payment["status"] not in from_statuses:
            return None
        payment.update(values)
        payment.setdefault("transitions", []).append(entry)
        return payment.copy()


class FakeClient:
    async def close(self) -> None:
        return None


class FakeCollection:
    def __init__(self) -> None:
        self.documents: dict[str, dict[str, Any]] = {}

    async def create_index(self, field: str, **kwargs: Any) -> None:
        del field, kwargs

    async def find_one(self, selector: dict[str, Any]) -> dict[str, Any] | None:
        return self.documents.get(str(selector.get("uid", selector.get("_id"))))

    async def update_one(
        self, selector: dict[str, Any], update: dict[str, Any], *, upsert: bool
    ) -> None:
        del upsert
        uid = str(selector.get("uid", selector.get("_id")))
        if uid not in self.documents:
            self.documents[uid] = update["$setOnInsert"] | {"_id": uid}


def test_payment_creation_redirects_and_replays_idempotently(monkeypatch) -> None:
    store = FakeStore()

    def provider_response(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v3/pay"):
            return httpx.Response(
                200,
                json={
                    "paymentCode": "pay-code-1",
                    "url": "https://payping.example/pay/1",
                },
            )
        return httpx.Response(200, json={"amount": 1250})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, access_token="provider-token"), factory)
    payload = {"amount": 1250, "callback_url": "https://shop.example/paid"}
    headers = {"Idempotency-Key": "order-2026-09-27"}
    with TestClient(app) as client:
        created = client.post("/api/payping/v1/payments", headers=headers, json=payload)
        replay = client.post("/api/payping/v1/payments", headers=headers, json=payload)
        uid = created.json()["uid"]
        start = client.get(
            f"/api/payping/v1/payments/{uid}/start", follow_redirects=False
        )
        invalid_callback = client.get(
            f"/api/payping/v1/payments/{uid}/callback"
            f"?status=1&paymentCode=wrong&paymentRefId=9001&clientRefId={uid}",
            follow_redirects=False,
        )
        pending = client.get(f"/api/payping/v1/payments/{uid}")
        callback = client.get(
            f"/api/payping/v1/payments/{uid}/callback"
            f"?status=1&paymentCode=pay-code-1&paymentRefId=9001&clientRefId={uid}",
            follow_redirects=False,
        )
        status = client.get(f"/api/payping/v1/payments/{uid}")

        assert created.status_code == 201
        assert replay.json()["uid"] == uid
        assert len(store.payments) == 1
        assert start.status_code == 303
        assert start.headers["location"] == "https://payping.example/pay/1"
        assert invalid_callback.status_code == 400
        assert pending.json()["status"] == "PENDING"
        assert callback.status_code == 303
        assert "payment_status=success" in callback.headers["location"]
        assert status.json()["status"] == "SUCCESS"


def test_payment_rejects_reused_key_with_different_amount() -> None:
    store = FakeStore()
    store.payments["payment-1"] = {
        "uid": "payment-1",
        "idempotency_key": "order-2026-09-27",
        "amount": 100,
        "callback_url": "https://shop.example/paid",
        "status": "PENDING",
        "payment_url": "https://payping.example/pay/1",
    }

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, access_token="provider-token"), factory)
    with TestClient(app) as client:
        response = client.post(
            "/api/payping/v1/payments",
            headers={"Idempotency-Key": "order-2026-09-27"},
            json={"amount": 200, "callback_url": "https://shop.example/paid"},
        )

        assert response.status_code == 409


def test_ambiguous_provider_error_cannot_create_duplicate_payment(monkeypatch) -> None:
    store = FakeStore()
    provider_requests: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(502)

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, access_token="provider-token"), factory)
    with TestClient(app) as client:
        first = client.post(
            "/api/payping/v1/payments",
            headers={"Idempotency-Key": "uncertain-payment-1"},
            json={"amount": 1250, "callback_url": "https://shop.example/paid"},
        )
        retry = client.post(
            "/api/payping/v1/payments",
            headers={"Idempotency-Key": "uncertain-payment-1"},
            json={"amount": 1250, "callback_url": "https://shop.example/paid"},
        )

    assert first.status_code == 502
    assert retry.status_code == 409
    assert len(provider_requests) == 1


def test_definitive_provider_rejection_can_be_retried(monkeypatch) -> None:
    store = FakeStore()
    provider_requests: list[httpx.Request] = []
    real_async_client = httpx.AsyncClient

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        if len(provider_requests) == 1:
            return httpx.Response(
                400,
                json={
                    "metaData": {
                        "code": 102,
                        "errors": [{"message": "No active gateway"}],
                    }
                },
            )
        return httpx.Response(
            200,
            json={"paymentCode": "pay-code-retry", "url": "https://payping.example/retry"},
        )

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, access_token="provider-token"), factory)
    headers = {"Idempotency-Key": "retryable-payment-1"}
    payload = {"amount": 5000, "callback_url": "https://shop.example/paid"}
    with TestClient(app) as client:
        rejected = client.post("/api/payping/v1/payments", headers=headers, json=payload)
        failed_payment = next(iter(store.payments.values())).copy()
        retried = client.post("/api/payping/v1/payments", headers=headers, json=payload)

    assert rejected.status_code == 503
    assert rejected.json()["detail"]["code"] == "payping_gateway_not_active"
    assert failed_payment["status"] == "FAILED"
    assert failed_payment["failure_code"] == "102"
    assert retried.status_code == 201
    assert retried.json()["uid"] == failed_payment["uid"]
    assert retried.json()["status"] == "PENDING"
    assert len(provider_requests) == 2
    assert len({request.read() for request in provider_requests}) == 1


def test_definitive_provider_rejection_reports_inactive_gateway(monkeypatch) -> None:
    store = FakeStore()
    real_async_client = httpx.AsyncClient

    def provider_response(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            400,
            json={
                "metaData": {
                    "code": 102,
                    "errors": [{"message": "No active gateway"}],
                }
            },
        )

    monkeypatch.setattr(
        service.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(provider_response), **kwargs
        ),
    )

    async def factory(uri: str, database_name: str) -> tuple[FakeStore, FakeClient]:
        del uri, database_name
        return store, FakeClient()

    app = create_app(replace(settings, access_token="provider-token"), factory)
    with TestClient(app) as client:
        result = client.post(
            "/api/payping/v1/payments",
            headers={"Idempotency-Key": "inactive-gateway-1"},
            json={"amount": 5000, "callback_url": "https://shop.example/paid"},
        )

    assert result.status_code == 503
    assert result.json()["detail"] == {
        "code": "payping_gateway_not_active",
        "message": "درگاه پی‌پینگ برای پذیرنده فعال نیست. فعال‌سازی را از پنل پی‌پینگ پیگیری کنید.",
    }
    payment = next(iter(store.payments.values()))
    assert payment["status"] == "FAILED"
    assert payment["failure_code"] == "102"


def test_legacy_sqlite_payments_import_once_without_replacing_mongo_records(
    tmp_path,
) -> None:
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE payments (id TEXT, idempotency_key TEXT, amount INTEGER, "
            "callback_url TEXT, description TEXT, provider_payment_code TEXT, "
            "provider_reference TEXT, payment_url TEXT, status TEXT, verified_at TEXT, "
            "created_at TEXT, updated_at TEXT)"
        )
        database.execute(
            "INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "payment-1",
                "purchase-1",
                1250,
                "https://shop.example/paid",
                "top up",
                "code-1",
                None,
                "https://payping.example/pay/1",
                "PENDING",
                None,
                "2026-09-01",
                "2026-09-01",
            ),
        )
        database.execute(
            "INSERT INTO payments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "payment-2",
                "purchase-2",
                2500,
                "https://shop.example/paid",
                "top up",
                "code-2",
                None,
                "https://payping.example/pay/2",
                "PENDING",
                None,
                "2026-09-02",
                "2026-09-02",
            ),
        )

    collection = FakeCollection()
    migrations = FakeCollection()
    collection.documents["payment-1"] = {"uid": "payment-1", "status": "SUCCESS"}
    store = PaymentStore(collection, migrations)
    asyncio.run(store.initialize(str(path)))
    asyncio.run(store.initialize(str(path)))

    assert collection.documents["payment-1"]["status"] == "SUCCESS"
    assert collection.documents["payment-2"]["uid"] == "payment-2"
    assert collection.documents["payment-2"]["idempotency_key"] == "purchase-2"
