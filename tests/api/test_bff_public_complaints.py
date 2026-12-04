from datetime import datetime, timezone

from sqlalchemy import func, select

from app.api.bff import CUSTOMER_CONVERSATION_COOKIE_NAME
from app.auth.agent import (
    create_public_conversation_token,
    verify_public_conversation_token,
)
from app.config import settings
from app.db.models import AgentExecution, AgentMessage, AgentSession, Customer, Order, Ticket
from app.db.session import get_db
from app.main import app
from app.schemas.resolution import ResolutionRecommendation


def _db_session():
    generator = app.dependency_overrides[get_db]()
    return generator, next(generator)


def _customer_with_order(email: str) -> tuple[int, int]:
    generator, db = _db_session()
    customer = Customer(name="Complaint Customer", email=email)
    db.add(customer)
    db.flush()
    order = Order(customer_id=customer.id, status="confirmed")
    db.add(order)
    db.commit()
    result = customer.id, order.id
    generator.close()
    return result


def _complaint_payload(email: str, order_id: int) -> dict[str, object]:
    return {
        "email": email,
        "order_id": order_id,
        "subject": "Order arrived damaged",
        "description": "The package arrived with a damaged item.",
    }


def _configure_public_intake(monkeypatch):
    monkeypatch.setattr(settings, "bff_trusted_origins", ["http://localhost:5173"])
    monkeypatch.setattr(
        settings,
        "agent_customer_token_secret",
        "public-conversation-secret-for-tests-0123456789",
    )


def test_public_complaint_requires_matching_customer_email_and_order(client, monkeypatch):
    _configure_public_intake(monkeypatch)
    _, first_order_id = _customer_with_order("first@example.test")
    _, second_order_id = _customer_with_order("second@example.test")

    invalid_requests = (
        _complaint_payload("unknown@example.test", first_order_id),
        _complaint_payload("first@example.test", first_order_id + 100000),
        _complaint_payload("first@example.test", second_order_id),
    )
    for payload in invalid_requests:
        response = client.post(
            "/api/bff/public/complaints",
            headers={"Origin": "http://localhost:5173"},
            json=payload,
        )
        assert response.status_code == 404
        assert response.json() == {
            "detail": "Could not verify the customer and order details."
        }

    generator, db = _db_session()
    assert db.scalar(select(func.count()).select_from(Ticket)) == 0
    assert db.scalar(select(func.count()).select_from(AgentSession)) == 0
    generator.close()


def test_public_complaint_creates_scoped_ticket_and_agent_conversation(client, monkeypatch):
    _configure_public_intake(monkeypatch)
    from app.services import agent_api

    workflow_calls = []

    def fake_recommendation(ticket_id, _db, **kwargs):
        workflow_calls.append((ticket_id, kwargs["conversation_messages"]))
        return ResolutionRecommendation(
            ticket_id=ticket_id,
            issue_category="damaged_item",
            issue_summary="Item arrived damaged",
            customer_context_summary="The customer's order is available.",
            retrieved_knowledge_sources=[],
            proposed_resolution="A support agent will review the damage report.",
            explanation="The complaint describes a damaged item.",
            confidence_score=0.8,
        )

    monkeypatch.setattr(agent_api, "run_resolution_workflow", fake_recommendation)
    customer_id, order_id = _customer_with_order("VERIFIED@example.test")
    response = client.post(
        "/api/bff/public/complaints",
        headers={"Origin": "http://localhost:5173"},
        json=_complaint_payload(" VERIFIED@example.test ", order_id),
    )

    assert response.status_code == 201
    result = response.json()
    assert set(result) == {"ticket_id", "session_id", "expires_at"}
    cookie = response.headers["set-cookie"].lower()
    assert CUSTOMER_CONVERSATION_COOKIE_NAME in cookie
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert f"path=/api/bff/public/agent-sessions/{result['session_id']}" in cookie

    generator, db = _db_session()
    ticket = db.get(Ticket, result["ticket_id"])
    agent_session = db.get(AgentSession, result["session_id"])
    assert ticket is not None
    assert (ticket.customer_id, ticket.order_id, ticket.subject, ticket.description) == (
        customer_id, order_id, "Order arrived damaged", "The package arrived with a damaged item.",
    )
    assert agent_session is not None
    assert (agent_session.customer_id, agent_session.ticket_id) == (customer_id, ticket.id)
    generator.close()

    cookie_path = f"/api/bff/public/agent-sessions/{result['session_id']}"
    client.cookies.delete(CUSTOMER_CONVERSATION_COOKIE_NAME, path=cookie_path)
    unauthenticated = client.get(
        f"/api/bff/public/agent-sessions/{result['session_id']}/messages",
    )
    assert unauthenticated.status_code == 401
    client.cookies.set(CUSTOMER_CONVERSATION_COOKIE_NAME, response.cookies.get(CUSTOMER_CONVERSATION_COOKIE_NAME), path=cookie_path)
    history = client.get(
        f"/api/bff/public/agent-sessions/{result['session_id']}/messages",
    )
    assert history.status_code == 200
    assert history.json()["session"]["ticket_id"] == result["ticket_id"]
    initial_messages = history.json()["messages"]
    assert [message["role"] for message in initial_messages] == ["customer", "assistant"]
    assert initial_messages[0]["content"] == "The package arrived with a damaged item."
    assert "A support agent will review" in initial_messages[1]["content"]
    assert len(workflow_calls) == 1
    assert workflow_calls[0][0] == result["ticket_id"]
    assert workflow_calls[0][1] == [
        {"role": "customer", "content": "The package arrived with a damaged item."}
    ]
    initial_status = client.get(
        f"/api/bff/public/agent-sessions/{result['session_id']}",
    )
    assert initial_status.status_code == 200
    assert initial_status.json()["current_execution"]["status"] == "completed"

    sent = client.post(
        f"/api/bff/public/agent-sessions/{result['session_id']}/messages",
        headers={"Origin": "http://localhost:5173"},
        json={"content": "Can you help with the damage?", "idempotency_key": "customer-msg-001"},
    )
    assert sent.status_code == 200
    assert sent.json()["execution"]["status"] == "completed"
    assert sent.json()["execution"]["recommendation"]["ticket_id"] == result["ticket_id"]
    assert len(workflow_calls) == 2
    status = client.get(f"/api/bff/public/agent-sessions/{result['session_id']}")
    assert status.status_code == 200
    assert status.json()["current_execution"]["status"] == "completed"
    final_history = client.get(
        f"/api/bff/public/agent-sessions/{result['session_id']}/messages",
    )
    assert [message["role"] for message in final_history.json()["messages"]] == [
        "customer", "assistant", "customer", "assistant",
    ]
    assert final_history.json()["messages"][2]["content"] == "Can you help with the damage?"

    generator, db = _db_session()
    assert db.scalar(select(func.count()).select_from(AgentMessage)) == 4
    assert db.scalar(select(func.count()).select_from(AgentExecution)) == 2
    generator.close()


def test_public_conversation_token_is_bound_to_session_and_expiry(client, monkeypatch):
    _configure_public_intake(monkeypatch)
    from app.services import agent_api

    def fake_recommendation(ticket_id, _db, **_kwargs):
        return ResolutionRecommendation(
            ticket_id=ticket_id,
            issue_category="other",
            issue_summary="Complaint received",
            customer_context_summary="The customer's order is available.",
            retrieved_knowledge_sources=[],
            proposed_resolution="A support agent will review the complaint.",
            explanation="The complaint has been received.",
            confidence_score=0.8,
        )

    monkeypatch.setattr(agent_api, "run_resolution_workflow", fake_recommendation)
    customer_id, order_id = _customer_with_order("scope@example.test")
    response = client.post(
        "/api/bff/public/complaints",
        headers={"Origin": "http://localhost:5173"},
        json=_complaint_payload("scope@example.test", order_id),
    )
    result = response.json()

    _, other_order_id = _customer_with_order("other-scope@example.test")
    other_response = client.post(
        "/api/bff/public/complaints",
        headers={"Origin": "http://localhost:5173"},
        json=_complaint_payload("other-scope@example.test", other_order_id),
    )
    other_session_id = other_response.json()["session_id"]
    cookie_path = f"/api/bff/public/agent-sessions/{result['session_id']}"
    client.cookies.delete(CUSTOMER_CONVERSATION_COOKIE_NAME, path=cookie_path)
    other_cookie_path = f"/api/bff/public/agent-sessions/{other_session_id}"
    first_token = response.cookies.get(CUSTOMER_CONVERSATION_COOKIE_NAME)
    client.cookies.set(CUSTOMER_CONVERSATION_COOKIE_NAME, first_token, path=other_cookie_path)
    wrong_session = client.get(
        f"/api/bff/public/agent-sessions/{other_session_id}/messages",
    )
    assert wrong_session.status_code == 401

    client.cookies.delete(CUSTOMER_CONVERSATION_COOKIE_NAME, path=other_cookie_path)
    client.cookies.set(CUSTOMER_CONVERSATION_COOKIE_NAME, "invalid-conversation-cookie", path=cookie_path)
    invalid = client.get(
        f"/api/bff/public/agent-sessions/{result['session_id']}/messages",
    )
    assert invalid.status_code == 401
    client.cookies.delete(CUSTOMER_CONVERSATION_COOKIE_NAME, path=cookie_path)
    expired_token = create_public_conversation_token(
        customer_id, result["ticket_id"], result["session_id"],
        expires_at=int(datetime.now(timezone.utc).timestamp()) - 1,
    )
    client.cookies.set(CUSTOMER_CONVERSATION_COOKIE_NAME, expired_token, path=cookie_path)
    expired = client.get(
        f"/api/bff/public/agent-sessions/{result['session_id']}/messages",
    )
    assert expired.status_code == 401


def test_public_conversation_token_binds_customer_ticket_and_session(monkeypatch):
    _configure_public_intake(monkeypatch)
    monkeypatch.setattr(settings, "bff_session_ttl_seconds", 300)
    customer_id, ticket_id, session_id = 12, 34, 56
    expires_at = int(datetime.now(timezone.utc).timestamp()) + 60
    token = create_public_conversation_token(
        customer_id, ticket_id, session_id, expires_at=expires_at,
    )

    assert verify_public_conversation_token(token, customer_id, ticket_id, session_id)
    assert not verify_public_conversation_token(token, customer_id + 1, ticket_id, session_id)
    assert not verify_public_conversation_token(token, customer_id, ticket_id + 1, session_id)
    assert not verify_public_conversation_token(token, customer_id, ticket_id, session_id + 1)
