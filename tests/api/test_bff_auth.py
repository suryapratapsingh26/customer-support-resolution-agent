import hashlib
from datetime import datetime, timedelta, timezone

from app.auth.cli import _create_user
from app.auth.passwords import hash_password, verify_password
from app.config import settings
from app.db.models import AuthSession, Customer, User, UserCustomerAccess
from app.db.session import get_db
from app.main import app


def _db_session():
    generator = app.dependency_overrides[get_db]()
    return generator, next(generator)


def _create_customer(client, email):
    response = client.post("/api/v1/customers/", json={"name": "BFF Customer", "email": email})
    assert response.status_code == 201
    return response.json()["id"]


def _create_account(email, role="support_agent", customer_ids=(), password="correct horse battery"):
    generator, db = _db_session()
    user = User(
        email=email.casefold(), display_name="Support User", password_hash="",
        role=role,
    )
    user.password_hash = hash_password(password)
    user.customer_access = [
        UserCustomerAccess(customer_id=customer_id) for customer_id in customer_ids
    ]
    db.add(user)
    db.commit()
    db.refresh(user)
    user_id = user.id
    generator.close()
    return user_id, password


def _session_cookie(client, user_id, raw_token="auth-session-cookie"):
    generator, db = _db_session()
    db.add(AuthSession(
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        user_id=user_id,
        csrf_token="csrf-test-token",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ))
    db.commit()
    generator.close()
    client.cookies.set(settings.bff_session_cookie_name, raw_token)
    return raw_token


def test_admin_and_user_provisioning_hashes_password_and_assigns_access(client):
    generator, db = _db_session()
    customer = Customer(name="Provisioned customer", email="provisioned@example.test")
    db.add(customer)
    db.commit()
    db.refresh(customer)
    customer_id = customer.id
    admin = _create_user(
        db, "ADMIN@example.test", "Initial Admin", "a long enough secure password",
        "admin", [],
    )
    assert admin.email == "admin@example.test"
    assert admin.role == "admin"
    assert admin.password_hash != "a long enough secure password"
    assert verify_password("a long enough secure password", admin.password_hash)
    user = _create_user(
        db, "agent@example.test", "Support Agent", "another sufficiently secure password",
        "support_agent", [customer_id],
    )
    assert user.email == "agent@example.test"
    assert user.password_hash != "another sufficiently secure password"
    assert verify_password("another sufficiently secure password", user.password_hash)
    assert [grant.customer_id for grant in user.customer_access] == [customer_id]
    generator.close()


def test_login_sets_opaque_session_and_logout_revokes_it(client, monkeypatch):
    user_id, password = _create_account("Agent@Example.test")
    monkeypatch.setattr(settings, "bff_trusted_origins", ["http://localhost:5173"])
    response = client.post(
        "/api/bff/auth/login",
        headers={"Origin": "http://localhost:5173"},
        json={"email": "agent@example.test", "password": password},
    )
    assert response.status_code == 200
    assert response.json()["authenticated"] is True
    assert response.json()["user"]["role"] == "support_agent"
    assert response.json()["permissions"] == {"reviewer": False, "agent": True}
    cookie = response.cookies.get(settings.bff_session_cookie_name)
    assert cookie and cookie != str(user_id)
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "samesite=lax" in response.headers["set-cookie"].lower()
    status = client.get("/api/bff/auth/status")
    assert status.json()["authenticated"] is True

    logout = client.post(
        "/api/bff/auth/logout",
        headers={"Origin": "http://localhost:5173", "X-CSRF-Token": response.json()["csrf_token"]},
        json={},
    )
    assert logout.status_code == 204
    assert client.get("/api/bff/auth/status").json()["authenticated"] is False
    assert user_id > 0


def test_invalid_login_is_rejected_without_disclosing_account_existence(client, monkeypatch):
    _, password = _create_account("known@example.test")
    monkeypatch.setattr(settings, "bff_trusted_origins", ["http://localhost:8080"])
    known = client.post(
        "/api/bff/auth/login", headers={"Origin": "http://localhost:8080"},
        json={"email": "known@example.test", "password": "not the correct password"},
    )
    unknown = client.post(
        "/api/bff/auth/login", headers={"Origin": "http://localhost:8080"},
        json={"email": "unknown@example.test", "password": password},
    )
    assert known.status_code == unknown.status_code == 401
    assert known.json() == unknown.json() == {"detail": "Email or password is incorrect."}


def test_login_requires_a_trusted_origin(client):
    _create_account("agent@example.test")
    response = client.post(
        "/api/bff/auth/login", headers={"Origin": "https://attacker.example"},
        json={"email": "agent@example.test", "password": "correct horse battery"},
    )
    assert response.status_code == 403


def test_protected_routes_and_customer_access_are_backend_enforced(client):
    first_id = _create_customer(client, "bff-first@example.test")
    second_id = _create_customer(client, "bff-second@example.test")
    assert client.get("/api/bff/customers").status_code == 401

    user_id, _ = _create_account("scoped@example.test", customer_ids=[first_id])
    _session_cookie(client, user_id)
    assert [row["id"] for row in client.get("/api/bff/customers").json()] == [first_id]
    assert client.get(f"/api/bff/customers/{second_id}").status_code == 404
    assert client.get(f"/api/bff/tickets/customer/{second_id}").status_code == 404
    assert client.get(f"/api/bff/orders/customer/{second_id}").status_code == 404


def test_reviewer_routes_require_reviewer_role(client):
    user_id, _ = _create_account("agent@example.test", role="support_agent")
    _session_cookie(client, user_id)
    assert client.get("/api/bff/refund-approvals/pending").status_code == 403


def test_reviewer_cannot_use_support_agent_workflow(client):
    customer_id = _create_customer(client, "reviewer-customer@example.test")
    user_id, _ = _create_account(
        "reviewer@example.test", role="support_reviewer", customer_ids=[customer_id]
    )
    _session_cookie(client, user_id)
    response = client.get(
        f"/api/bff/customers/{customer_id}/agent-sessions/1",
    )
    assert response.status_code == 403


def test_session_expiration_revokes_access(client):
    generator, db = _db_session()
    user = User(
        email="expired@example.test", display_name="Expired", password_hash="scrypt",
        role="support_agent",
    )
    db.add(user)
    db.flush()
    raw_token = "expired-auth-session-token"
    db.add(AuthSession(
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        user_id=user.id, csrf_token="csrf",
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    ))
    db.commit()
    generator.close()
    client.cookies.set(settings.bff_session_cookie_name, raw_token)
    assert client.get("/api/bff/auth/status").json()["authenticated"] is False
    assert client.get("/api/bff/customers").status_code == 401


def test_browser_cannot_use_internal_customer_api_with_invalid_service_credential(client):
    response = client.get("/api/v1/customers/", headers={"X-Backend-Service-Token": "invalid"})
    assert response.status_code == 401
