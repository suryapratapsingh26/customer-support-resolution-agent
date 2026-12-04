import hashlib
import hmac
import secrets
import time

from fastapi import Header, HTTPException, status

from app.config import settings


def require_agent_service(x_agent_api_key: str | None = Header(default=None)) -> None:
    expected = settings.agent_api_key
    if not expected or len(expected.strip()) < 32:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent API is not configured.",
        )
    if not x_agent_api_key or not secrets.compare_digest(x_agent_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Agent API authentication required.",
        )


def create_customer_scope_token(customer_id: int, *, expires_at: int) -> str:
    """Create a short-lived scope token after the BFF authorizes the customer."""
    secret = settings.agent_customer_token_secret
    if not secret or len(secret.strip()) < 32:
        raise RuntimeError("Agent customer token signing is not configured.")
    payload = f"{customer_id}.{expires_at}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def create_public_conversation_token(
    customer_id: int,
    ticket_id: int,
    session_id: int,
    *,
    expires_at: int,
) -> str:
    secret = settings.agent_customer_token_secret
    if not secret or len(secret.strip()) < 32:
        raise RuntimeError("Customer conversation signing is not configured.")
    payload = f"conversation.{customer_id}.{ticket_id}.{session_id}.{expires_at}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def verify_public_conversation_token(
    token: str,
    customer_id: int,
    ticket_id: int,
    session_id: int,
) -> bool:
    secret = settings.agent_customer_token_secret
    if not secret or len(secret.strip()) < 32:
        return False
    try:
        scope, token_customer, token_ticket, token_session, token_expiry, signature = token.split(".")
        token_customer_id = int(token_customer)
        token_ticket_id = int(token_ticket)
        token_session_id = int(token_session)
        expires_at = int(token_expiry)
    except (AttributeError, TypeError, ValueError):
        return False
    payload = f"{scope}.{token_customer_id}.{token_ticket_id}.{token_session_id}.{expires_at}"
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    now = int(time.time())
    return (
        scope == "conversation"
        and token_customer_id == customer_id
        and token_ticket_id == ticket_id
        and token_session_id == session_id
        and now < expires_at <= now + settings.bff_session_ttl_seconds
        and secrets.compare_digest(signature, expected)
    )


def require_agent_customer(
    customer_id: int,
    x_agent_api_key: str | None = Header(default=None),
    x_agent_customer_token: str | None = Header(default=None),
) -> None:
    """Authenticate the service and bind its request to one customer identity."""
    require_agent_service(x_agent_api_key)
    secret = settings.agent_customer_token_secret
    if not secret or len(secret.strip()) < 32:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent customer authorization is not configured.",
        )
    try:
        token_customer, token_expiry, signature = (x_agent_customer_token or "").split(".")
        token_customer_id = int(token_customer)
        expires_at = int(token_expiry)
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Customer-scoped agent authorization required.") from None
    payload = f"{token_customer_id}.{expires_at}"
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    now = int(time.time())
    if (
        token_customer_id != customer_id
        or expires_at <= now
        or expires_at > now + 600
        or not secrets.compare_digest(signature, expected)
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Customer-scoped agent authorization required.")
