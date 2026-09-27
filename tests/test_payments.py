import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app import main


def test_payment_creation_callback_and_status_use_shop_contract(
    monkeypatch, tmp_path: Path
) -> None:
    verification_payload: dict[str, object] = {}

    def provider_response(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/v3/pay"):
            payload = json.loads(request.content)
            return httpx.Response(
                200,
                json={"paymentCode": "pay-code-1", "url": "https://payping.example/pay/1", "clientRefId": payload["clientRefId"]},
            )
        verification_payload.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"amount": verification_payload["amount"]},
        )

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(main.settings, "access_token", "provider-token")
    monkeypatch.setattr(main.settings, "service_api_key", "service-key")
    monkeypatch.setattr(main.settings, "database_path", str(tmp_path / "payments.sqlite3"))
    monkeypatch.setattr(
        main.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx.MockTransport(provider_response), **kwargs),
    )
    client = TestClient(main.app)

    created = client.post(
        "/api/payping/v1/payments",
        headers={"X-API-Key": "service-key", "Idempotency-Key": "order-2026-09-27"},
        json={"amount": 1250, "callback_url": "https://merchant.example/paid"},
    )
    assert created.status_code == 201, created.text
    payment_id = created.json()["uid"]
    callback = client.get(
        f"/api/payping/v1/payments/{payment_id}/callback?status=1&paymentCode=pay-code-1&paymentRefId=9001&clientRefId={payment_id}",
        follow_redirects=False,
    )
    status = client.get(
        f"/api/payping/v1/payments/{payment_id}",
        headers={"X-API-Key": "service-key"},
    )

    assert callback.status_code == 303
    assert "payment_status=success" in callback.headers["location"]
    assert status.json()["status"] == "SUCCESS"
    assert verification_payload["amount"] == 1250
