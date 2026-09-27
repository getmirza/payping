from fastapi.testclient import TestClient

from app.main import app


def test_health_is_public_and_does_not_need_credentials() -> None:
    response = TestClient(app).get("/api/payping/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "up", "provider": "payping"}


def test_readiness_requires_both_provider_and_service_credentials(monkeypatch) -> None:
    from app import main

    monkeypatch.setattr(main.settings, "access_token", "")
    monkeypatch.setattr(main.settings, "service_api_key", "")

    response = TestClient(main.app).get("/api/payping/v1/ready")

    assert response.status_code == 503
