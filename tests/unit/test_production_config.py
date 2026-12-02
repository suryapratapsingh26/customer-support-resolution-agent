import pytest
from fastapi import HTTPException

from app.config import Settings
from app import main


def _production_settings(**overrides):
    values = {
        "environment": "production",
        "database_url": "postgresql+psycopg://support:password@postgres:5432/support",
        "backend_service_api_key": "a" * 40,
        "agent_api_key": "b" * 40,
        "agent_customer_token_secret": "c" * 40,
        "approval_api_key": "d" * 40,
        "approval_request_api_key": "e" * 40,
        "approval_actor_id": "refund-reviewer",
        "approval_request_actor_id": "refund-requester",
        "llm_api_key": "g" * 40,
        "bff_session_cookie_secure": True,
        "bff_trusted_origins": ["https://support.example.test"],
    }
    values.update(overrides)
    return Settings(**values)


def test_production_configuration_accepts_complete_secure_setup():
    _production_settings().validate_runtime()


@pytest.mark.parametrize("override,expected", [
    ({"bff_session_cookie_secure": False}, "BFF_SESSION_COOKIE_SECURE"),
    ({"bff_trusted_origins": ["http://support.example.test"]}, "BFF_TRUSTED_ORIGINS"),
    ({"agent_api_key": "short"}, "AGENT_API_KEY"),
    ({"approval_api_key": "e" * 40}, "must differ"),
    ({"approval_request_actor_id": "refund-reviewer"}, "identities must differ"),
    ({"agent_api_key": "a" * 40}, "credentials and signing secrets must be distinct"),
    ({"llm_base_url": "http://llm.example.test/v1"}, "LLM_BASE_URL"),
    ({"database_url": "sqlite:///prod.db"}, "DATABASE_URL"),
])
def test_production_configuration_rejects_missing_or_insecure_settings(override, expected):
    with pytest.raises(ValueError, match=expected):
        _production_settings(**override).validate_runtime()


def test_development_configuration_keeps_local_http_defaults():
    Settings(environment="development", database_url="sqlite:///local.db").validate_runtime()


def test_render_postgres_urls_use_the_psycopg_driver():
    settings = Settings(
        environment="production",
        database_url="postgresql://support:password@postgres:5432/support",
    )
    assert settings.database_url == "postgresql+psycopg://support:password@postgres:5432/support"


def test_readiness_returns_generic_unavailable_response_when_database_fails(monkeypatch):
    class BrokenEngine:
        def connect(self):
            raise RuntimeError("contains-internal-database-details")

    monkeypatch.setattr(main, "engine", BrokenEngine())
    with pytest.raises(HTTPException) as error:
        main.readiness()
    assert error.value.status_code == 503
    assert "contains-internal" not in str(error.value.detail)


def test_configured_http_access_logs_suppress_customer_paths():
    main.configure_logging()
    assert main.logging.getLogger("httpx").level >= main.logging.WARNING
    assert main.logging.getLogger("httpcore").level >= main.logging.WARNING
    assert main.logging.getLogger("uvicorn.access").level >= main.logging.WARNING
