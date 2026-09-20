from fastapi.testclient import TestClient

from app.main import app


def test_health_is_public_and_does_not_need_credentials() -> None:
    response = TestClient(app).get("/api/payping/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "up", "provider": "payping"}
