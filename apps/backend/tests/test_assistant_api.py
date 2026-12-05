from http import HTTPStatus

import pytest

from app.config import Settings, get_settings
from app.main import app


@pytest.fixture
def with_settings(client):
    def apply(**overrides: object) -> None:
        configured = Settings(_env_file=None, **overrides)  # type: ignore[call-arg]
        app.dependency_overrides[get_settings] = lambda: configured

    yield apply
    app.dependency_overrides.pop(get_settings, None)


def test_status_disabled(client, with_settings):
    with_settings()
    response = client.get("/api/v1/assistant/status")
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "enabled": False,
        "status": "disabled",
        "provider": None,
        "model": None,
        "structured_mode": None,
        "detail": None,
    }


def test_status_ready_never_returns_the_key(client, with_settings):
    with_settings(llm_provider="groq", groq_api_key="gsk_super_secret", groq_model="org/model")
    response = client.get("/api/v1/assistant/status")
    assert response.status_code == HTTPStatus.OK
    data = response.json()
    assert data["status"] == "ready" and data["enabled"] is True
    assert data["provider"] == "groq" and data["model"] == "org/model"
    assert "gsk_super_secret" not in response.text


def test_status_misconfigured(client, with_settings):
    with_settings(llm_provider="groq")
    data = client.get("/api/v1/assistant/status").json()
    assert data["status"] == "misconfigured" and data["enabled"] is False
    assert "GROQ_API_KEY" in data["detail"] and "GROQ_MODEL" in data["detail"]
