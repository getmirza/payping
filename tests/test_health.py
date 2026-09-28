from dataclasses import replace

from app.main import app, create_app
from app.settings import settings
from fastapi.testclient import TestClient


def test_health_is_public_and_does_not_need_credentials() -> None:
    response = TestClient(app).get("/api/payping/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "up", "provider": "payping"}


def test_readiness_requires_provider_credentials(monkeypatch) -> None:
    response = TestClient(create_app(replace(settings, access_token=""))).get(
        "/api/payping/v1/ready"
    )

    assert response.status_code == 503
