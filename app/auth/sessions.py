"""Database-backed opaque browser sessions."""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.db.models import AuthSession, User


@dataclass(frozen=True)
class AuthenticatedUser:
    user: User
    auth_session: AuthSession

    @property
    def id(self) -> int:
        return self.user.id

    @property
    def role(self) -> str:
        return self.user.role

    @property
    def subject(self) -> str:
        return f"user:{self.user.id}"

    @property
    def customer_ids(self) -> frozenset[int]:
        return frozenset(grant.customer_id for grant in self.user.customer_access)

    @property
    def csrf_token(self) -> str:
        return self.auth_session.csrf_token

    @property
    def expires_at(self) -> datetime:
        return self.auth_session.expires_at


def create_session(db: Session, user: User) -> tuple[AuthSession, str]:
    raw_token = secrets.token_urlsafe(32)
    session = AuthSession(
        token_hash=hashlib.sha256(raw_token.encode("ascii")).hexdigest(),
        user_id=user.id,
        csrf_token=secrets.token_urlsafe(32),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=settings.bff_session_ttl_seconds),
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session, raw_token


def session_from_request(request: Request, db: Session) -> AuthenticatedUser | None:
    raw_token = request.cookies.get(settings.bff_session_cookie_name)
    if not raw_token:
        return None
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    auth_session = db.scalar(
        select(AuthSession)
        .options(selectinload(AuthSession.user).selectinload(User.customer_access))
        .where(AuthSession.token_hash == token_hash)
    )
    if auth_session is None:
        return None
    now = datetime.now(timezone.utc)
    expires_at = auth_session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now or not auth_session.user.is_active:
        db.delete(auth_session)
        db.commit()
        return None
    return AuthenticatedUser(auth_session.user, auth_session)


def set_session_cookie(response: Response, raw_token: str) -> None:
    response.set_cookie(
        key=settings.bff_session_cookie_name,
        value=raw_token,
        httponly=True,
        secure=settings.bff_session_cookie_secure,
        samesite="lax",
        path="/",
        max_age=settings.bff_session_ttl_seconds,
    )
