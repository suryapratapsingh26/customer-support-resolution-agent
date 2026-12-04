"""Same-origin, cookie-authenticated API for the support dashboard."""
import secrets
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.agent import (
    create_customer_scope_token,
    create_public_conversation_token,
    verify_public_conversation_token,
)
from app.auth.passwords import dummy_password_hash, normalize_email, verify_password
from app.auth.sessions import (
    AuthenticatedUser,
    create_session,
    session_from_request,
    set_session_cookie,
)
from app.schemas.customer import CustomerResponse
from app.schemas.customer_complaint import CustomerComplaintCreate, CustomerComplaintResponse
from app.schemas.order import OrderResponse
from app.schemas.ticket import TicketCreate, TicketResponse
from app.config import settings
from app.db.models import AgentExecution, AgentSession, Customer, Order, RefundApproval, Ticket, User
from app.db.session import get_db
from app.schemas.auth import LoginRequest
from app.schemas.agent import (
    AgentConversation, AgentExecutionResponse, AgentExecutionResume, AgentMessageCreate,
    AgentMessageResponse, AgentMessageResult, AgentSessionCreate, AgentSessionResponse,
    AgentSessionStatus,
)
from app.schemas.refund_approval import (
    RefundApprovalCreate, RefundApprovalDecision, RefundApprovalResponse,
    RefundExecutionResult, RefundRejection,
)
from app.schemas.dashboard import (
    PaymentContext, PaymentRefundContext, RefundApprovalHistoryResponse,
    RefundExecutionSummary, ShipmentContext, TicketContext,
)
from app.services import agent_api
from app.services import refund_approvals
from app.services import customer as customer_service
from app.services import order as order_service
from app.services import ticket as ticket_service
from app.tools.support import ToolAccessError, lookup_customer_order
from mock_services.payments.service import get_payments_by_order_id, get_refund_history
from mock_services.shipping.service import get_shipments_by_order_id


router = APIRouter(prefix="/api/bff", tags=["Dashboard BFF"])
CUSTOMER_CONVERSATION_COOKIE_NAME = "customer_conversation"


def require_user(request: Request, db: Session = Depends(get_db)) -> AuthenticatedUser:
    session = session_from_request(request, db)
    if session is None:
        raise HTTPException(status_code=401, detail="Sign-in required.")
    return session


def _is_reviewer(session: AuthenticatedUser) -> bool:
    return session.role in {"admin", "support_reviewer"}


def _is_agent(session: AuthenticatedUser) -> bool:
    return session.role in {"admin", "support_agent"}


def _require_agent(session: AuthenticatedUser) -> None:
    if not _is_agent(session):
        raise HTTPException(status_code=403, detail="Support agent access required.")


def require_reviewer(session: AuthenticatedUser = Depends(require_user)) -> AuthenticatedUser:
    if not _is_reviewer(session):
        raise HTTPException(status_code=403, detail="Reviewer access required.")
    return session


def _customer(session: AuthenticatedUser, customer_id: int) -> int:
    if session.role != "admin" and customer_id not in session.customer_ids:
        raise HTTPException(status_code=404, detail="Resource not found.")
    return customer_id


def _customer_filter(session: AuthenticatedUser) -> list[int] | None:
    if session.role == "admin":
        return None
    return sorted(session.customer_ids)


def _origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin or origin.rstrip("/") not in {item.rstrip("/") for item in settings.bff_trusted_origins}:
        raise HTTPException(status_code=403, detail="Request origin is not allowed.")


def require_csrf(
    request: Request,
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    session: AuthenticatedUser = Depends(require_user),
) -> AuthenticatedUser:
    import secrets

    _origin(request)
    token = request.headers.get("x-csrf-token") or x_csrf_token
    if not token or not secrets.compare_digest(token, session.csrf_token):
        raise HTTPException(status_code=403, detail="Request verification failed.")
    return session


async def _agent_call(request: Request, customer_id: int, method: str, path: str,
                      body: dict | None = None) -> object:
    if not settings.agent_api_key or not settings.agent_customer_token_secret:
        raise HTTPException(status_code=503, detail="Agent service is not configured.")
    headers = {
        "X-Agent-API-Key": settings.agent_api_key,
        "X-Agent-Customer-Token": create_customer_scope_token(
            customer_id, expires_at=int(datetime.now(timezone.utc).timestamp()) + 300,
        ),
    }
    try:
        transport = httpx.ASGITransport(app=request.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://internal") as client:
            result = await client.request(method, f"/api/v1{path}", json=body, headers=headers)
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Agent service is temporarily unavailable.") from exc
    if not result.is_success:
        messages = {404: "Resource not found.", 409: "The operation conflicts with the current state.",
                    422: "The request was invalid.", 503: "Agent service is temporarily unavailable."}
        code = result.status_code if result.status_code in messages else 503
        raise HTTPException(status_code=code, detail=messages[code])
    return result.json()


def _ticket(db: Session, session: AuthenticatedUser, ticket_id: int, customer_id: int) -> Ticket:
    _customer(session, customer_id)
    ticket = ticket_service.get_ticket(db, ticket_id)
    if ticket is None or ticket.customer_id != customer_id:
        raise HTTPException(status_code=404, detail="Resource not found.")
    return ticket


def _approval_for_user(db: Session, session: AuthenticatedUser, approval_id: int) -> RefundApproval:
    approval = db.get(RefundApproval, approval_id)
    ticket = db.get(Ticket, approval.ticket_id) if approval is not None else None
    if approval is None or ticket is None:
        raise HTTPException(status_code=404, detail="Resource not found.")
    if session.role != "admin" and ticket.customer_id not in session.customer_ids:
        raise HTTPException(status_code=404, detail="Resource not found.")
    return approval


def _public_agent_session(
    db: Session,
    session_id: int,
    request: Request,
) -> AgentSession:
    agent_session = db.get(AgentSession, session_id)
    if agent_session is None or not verify_public_conversation_token(
        request.cookies.get(CUSTOMER_CONVERSATION_COOKIE_NAME, ""),
        agent_session.customer_id,
        agent_session.ticket_id,
        agent_session.id,
    ):
        raise HTTPException(status_code=401, detail="Valid customer conversation access is required.")
    return agent_session


@router.get("/auth/status")
def auth_status(request: Request, db: Session = Depends(get_db)):
    session = session_from_request(request, db)
    if session is None:
        return {"authenticated": False, "user": None,
                "permissions": {"reviewer": False, "agent": False}}
    return _auth_payload(session)


def _auth_payload(session: AuthenticatedUser) -> dict:
    return {
        "authenticated": True,
        "user": {
            "subject": session.subject,
            "name": session.user.display_name,
            "email": session.user.email,
            "role": session.role,
        },
        "permissions": {
            "reviewer": _is_reviewer(session),
            "agent": _is_agent(session),
        },
        "csrf_token": session.csrf_token,
        "expires_at": session.expires_at,
    }


@router.post("/auth/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    _origin(request)
    try:
        email = normalize_email(body.email)
    except ValueError:
        email = ""
    user = db.scalar(select(User).where(User.email == email)) if email else None
    valid_password = verify_password(
        body.password, user.password_hash if user is not None else dummy_password_hash()
    )
    if user is None or not user.is_active or not valid_password:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    auth_session, raw_token = create_session(db, user)
    identity = AuthenticatedUser(user, auth_session)
    set_session_cookie(response, raw_token)
    return _auth_payload(identity)


@router.post("/auth/logout")
def logout(session: AuthenticatedUser = Depends(require_csrf), db: Session = Depends(get_db)):
    db.delete(session.auth_session)
    db.commit()
    result = Response(status_code=204)
    result.delete_cookie(settings.bff_session_cookie_name, path="/", httponly=True,
                         secure=settings.bff_session_cookie_secure, samesite="lax")
    return result


@router.post("/public/complaints", response_model=CustomerComplaintResponse, status_code=201)
def create_public_complaint(
    body: CustomerComplaintCreate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    _origin(request)
    if (
        not settings.agent_customer_token_secret
        or len(settings.agent_customer_token_secret.strip()) < 32
        or settings.bff_session_ttl_seconds <= 0
    ):
        raise HTTPException(status_code=503, detail="Customer conversation access is not configured.")
    try:
        email = normalize_email(body.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Enter a valid email address.") from exc

    identity = db.execute(
        select(Customer.id, Order.id)
        .join(Order, Order.customer_id == Customer.id)
        .where(func.lower(Customer.email) == email, Order.id == body.order_id)
    ).one_or_none()
    if identity is None:
        raise HTTPException(status_code=404, detail="Could not verify the customer and order details.")
    customer_id, order_id = identity

    ticket = ticket_service.create_ticket(
        db,
        TicketCreate(
            customer_id=customer_id,
            order_id=order_id,
            subject=body.subject.strip(),
            description=body.description.strip(),
        ),
    )
    try:
        agent_session, _ = agent_api.create_session(
            db, customer_id, ticket.id, secrets.token_urlsafe(24),
        )
    except agent_api.AgentAPIError as exc:
        raise HTTPException(status_code=503, detail="The complaint was created but its conversation could not be started.") from exc
    try:
        agent_api.send_message(
            db,
            customer_id,
            agent_session.id,
            ticket.description,
            secrets.token_urlsafe(24),
        )
    except agent_api.AgentAPIError as exc:
        raise HTTPException(status_code=503, detail="The complaint was created but its agent workflow could not be started.") from exc

    expires_at = int(datetime.now(timezone.utc).timestamp()) + settings.bff_session_ttl_seconds
    conversation_token = create_public_conversation_token(
        customer_id, ticket.id, agent_session.id, expires_at=expires_at,
    )
    cookie_path = f"/api/bff/public/agent-sessions/{agent_session.id}"
    response.set_cookie(
        key=CUSTOMER_CONVERSATION_COOKIE_NAME,
        value=conversation_token,
        httponly=True,
        secure=settings.bff_session_cookie_secure,
        samesite="lax",
        path=cookie_path,
        max_age=settings.bff_session_ttl_seconds,
    )
    return CustomerComplaintResponse(
        ticket_id=ticket.id,
        session_id=agent_session.id,
        expires_at=datetime.fromtimestamp(expires_at, timezone.utc),
    )


@router.get("/public/agent-sessions/{session_id}", response_model=AgentSessionStatus)
def public_agent_session(
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    agent_session = _public_agent_session(db, session_id, request)
    current = db.scalar(select(AgentExecution).where(
        AgentExecution.session_id == session_id,
    ).order_by(AgentExecution.id.desc()))
    return AgentSessionStatus(
        session=AgentSessionResponse.model_validate(agent_session),
        current_execution=AgentExecutionResponse.model_validate(current) if current is not None else None,
    )


@router.get("/public/agent-sessions/{session_id}/messages", response_model=AgentConversation)
def public_agent_messages(
    session_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    agent_session = _public_agent_session(db, session_id, request)
    return AgentConversation(
        session=AgentSessionResponse.model_validate(agent_session),
        messages=[
            AgentMessageResponse.model_validate(message)
            for message in agent_api.get_messages(db, agent_session.customer_id, session_id)
        ],
    )


@router.post("/public/agent-sessions/{session_id}/messages", response_model=AgentMessageResult)
def send_public_agent_message(
    session_id: int,
    body: AgentMessageCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    _origin(request)
    agent_session = _public_agent_session(db, session_id, request)
    try:
        message, execution, _ = agent_api.send_message(
            db, agent_session.customer_id, session_id, body.content, body.idempotency_key,
        )
    except agent_api.AgentAPIError as exc:
        raise HTTPException(status_code=503, detail="The agent could not process this message.") from exc
    result = AgentMessageResult(
        message=AgentMessageResponse.model_validate(message),
        execution=AgentExecutionResponse.model_validate(execution),
    )
    if execution.status == "failed":
        raise HTTPException(
            status_code=503,
            detail={"message": "Agent execution failed.", "execution_id": execution.id},
        )
    if execution.status == "waiting_for_approval":
        return JSONResponse(status_code=202, content=result.model_dump(mode="json"))
    return result


@router.get("/customers")
def customers(session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    customer_ids = _customer_filter(session)
    statement = select(Customer).order_by(Customer.name)
    if customer_ids is not None:
        if not customer_ids:
            return []
        statement = statement.where(Customer.id.in_(customer_ids))
    rows = db.scalars(statement).all()
    return [{"id": row.id, "name": row.name, "email": row.email} for row in rows]


@router.get("/customers/{customer_id}")
def customer(customer_id: int, session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    _customer(session, customer_id)
    row = customer_service.get_customer(db, customer_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Resource not found.")
    return {"id": row.id, "name": row.name, "email": row.email}


@router.get("/tickets/customer/{customer_id}")
def tickets(customer_id: int, session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    _customer(session, customer_id)
    rows = ticket_service.get_customer_tickets(db, customer_id)
    return [{"id": r.id, "customer_id": r.customer_id, "order_id": r.order_id,
             "subject": r.subject, "description": r.description, "status": r.status} for r in rows]


@router.get("/customers/{customer_id}/tickets/{ticket_id}")
def ticket(customer_id: int, ticket_id: int, session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    row = _ticket(db, session, ticket_id, customer_id)
    return {"id": row.id, "customer_id": row.customer_id, "order_id": row.order_id,
            "subject": row.subject, "description": row.description, "status": row.status}


@router.get("/customers/{customer_id}/tickets/{ticket_id}/context", response_model=TicketContext)
def ticket_context(customer_id: int, ticket_id: int,
                   session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    row = _ticket(db, session, ticket_id, customer_id)
    customer_row = customer_service.get_customer(db, customer_id)
    if customer_row is None:
        raise HTTPException(status_code=404, detail="Resource not found.")
    order_row = None
    payments = []
    shipments = []
    if row.order_id is not None:
        try:
            lookup_customer_order(db, row.id, row.order_id)
        except ToolAccessError as exc:
            raise HTTPException(status_code=404, detail="Resource not found.") from exc
        order_row = order_service.get_order(db, row.order_id)
        for payment in get_payments_by_order_id(db, row.order_id):
            payments.append(PaymentContext(
                id=payment.id, amount=payment.amount, currency=payment.currency,
                payment_method=payment.payment_method, status=payment.status,
                created_at=payment.created_at,
                refunds=[PaymentRefundContext(
                    id=refund.id, amount=refund.amount, status=refund.status,
                    reason=refund.reason, created_at=refund.created_at,
                ) for refund in get_refund_history(db, payment.id)],
            ))
        shipments = [ShipmentContext(
            id=shipment.id, carrier=shipment.carrier,
            tracking_number=shipment.tracking_number, status=shipment.status,
            estimated_delivery_at=shipment.estimated_delivery_at,
            shipped_at=shipment.shipped_at, delivered_at=shipment.delivered_at,
        ) for shipment in get_shipments_by_order_id(db, row.order_id)]
    return TicketContext(
        customer=CustomerResponse.model_validate(customer_row),
        ticket=TicketResponse.model_validate(row),
        order=OrderResponse.model_validate(order_row) if order_row is not None else None,
        payments=payments, shipments=shipments,
    )


@router.get("/orders/customer/{customer_id}")
def orders(customer_id: int, session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    _customer(session, customer_id)
    rows = order_service.get_customer_orders(db, customer_id)
    return [{"id": r.id, "customer_id": r.customer_id, "status": r.status,
             "items": [{"id": i.id, "product_name": i.product_name, "quantity": i.quantity,
                        "unit_price": i.unit_price} for i in r.items]} for r in rows]


@router.get("/customers/{customer_id}/orders/{order_id}")
def order(customer_id: int, order_id: int, session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    _customer(session, customer_id)
    row = order_service.get_order(db, order_id)
    if row is None or row.customer_id != customer_id:
        raise HTTPException(status_code=404, detail="Resource not found.")
    return {"id": row.id, "customer_id": row.customer_id, "status": row.status,
            "items": [{"id": i.id, "product_name": i.product_name, "quantity": i.quantity,
                       "unit_price": i.unit_price} for i in row.items]}


@router.post("/customers/{customer_id}/tickets/{ticket_id}/agent-sessions", response_model=AgentSessionResponse, status_code=201)
async def create_agent_session(customer_id: int, ticket_id: int, body: AgentSessionCreate,
                               request: Request, session: AuthenticatedUser = Depends(require_csrf),
                               db: Session = Depends(get_db)):
    _require_agent(session)
    _ticket(db, session, ticket_id, customer_id)
    return await _agent_call(request, customer_id, "POST",
                             f"/customers/{customer_id}/tickets/{ticket_id}/agent-sessions", body.model_dump())


@router.post("/customers/{customer_id}/tickets/{ticket_id}/refund-approvals",
             response_model=RefundApprovalResponse, status_code=201)
def create_customer_refund_approval(customer_id: int, ticket_id: int, body: RefundApprovalCreate,
                                    session: AuthenticatedUser = Depends(require_csrf),
                                    db: Session = Depends(get_db)):
    _require_agent(session)
    row = _ticket(db, session, ticket_id, customer_id)
    if row.order_id is None or row.order_id != body.order_id:
        raise HTTPException(status_code=404, detail="Resource not found.")
    try:
        return refund_approvals.create_refund_approval(
            db, ticket_id, body.order_id, body.payment_id, body.requested_amount,
            body.policy_basis, body.reason, session.subject,
        )
    except refund_approvals.ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found.") from exc
    except refund_approvals.DuplicateApprovalError as exc:
        raise HTTPException(status_code=409, detail="An active request already exists for this payment.") from exc
    except refund_approvals.RefundEligibilityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Refund request could not be created.") from exc


@router.get("/customers/{customer_id}/agent-sessions/{session_id}", response_model=AgentSessionStatus)
async def agent_session(customer_id: int, session_id: int, request: Request,
                        session: AuthenticatedUser = Depends(require_user)):
    _require_agent(session)
    _customer(session, customer_id)
    return await _agent_call(request, customer_id, "GET", f"/customers/{customer_id}/agent-sessions/{session_id}")


@router.get("/customers/{customer_id}/agent-sessions/{session_id}/messages", response_model=AgentConversation)
async def agent_messages(customer_id: int, session_id: int, request: Request,
                         session: AuthenticatedUser = Depends(require_user)):
    _require_agent(session)
    _customer(session, customer_id)
    return await _agent_call(request, customer_id, "GET", f"/customers/{customer_id}/agent-sessions/{session_id}/messages")


@router.post("/customers/{customer_id}/agent-sessions/{session_id}/messages", response_model=AgentMessageResult)
async def send_agent_message(customer_id: int, session_id: int, body: AgentMessageCreate,
                             request: Request, session: AuthenticatedUser = Depends(require_csrf)):
    _require_agent(session)
    _customer(session, customer_id)
    return await _agent_call(request, customer_id, "POST",
                             f"/customers/{customer_id}/agent-sessions/{session_id}/messages", body.model_dump())


@router.get("/customers/{customer_id}/agent-executions/{execution_id}", response_model=AgentExecutionResponse)
async def agent_execution(customer_id: int, execution_id: int, request: Request,
                          session: AuthenticatedUser = Depends(require_user)):
    _require_agent(session)
    _customer(session, customer_id)
    return await _agent_call(request, customer_id, "GET", f"/customers/{customer_id}/agent-executions/{execution_id}")


@router.get("/customers/{customer_id}/tickets/{ticket_id}/agent-executions", response_model=list[AgentExecutionResponse])
async def ticket_executions(customer_id: int, ticket_id: int, request: Request,
                            session: AuthenticatedUser = Depends(require_user), db: Session = Depends(get_db)):
    _require_agent(session)
    _ticket(db, session, ticket_id, customer_id)
    return await _agent_call(request, customer_id, "GET", f"/customers/{customer_id}/tickets/{ticket_id}/agent-executions")


@router.post("/customers/{customer_id}/agent-executions/{execution_id}/cancel", response_model=AgentExecutionResponse)
async def cancel_execution(customer_id: int, execution_id: int, request: Request,
                           session: AuthenticatedUser = Depends(require_csrf)):
    _require_agent(session)
    _customer(session, customer_id)
    return await _agent_call(request, customer_id, "POST", f"/customers/{customer_id}/agent-executions/{execution_id}/cancel", {})


@router.post("/agent-executions/{execution_id}/resume", response_model=AgentExecutionResponse)
def resume_agent_execution(execution_id: int, body: AgentExecutionResume,
                           session: AuthenticatedUser = Depends(require_csrf),
                           db: Session = Depends(get_db)):
    if not _is_reviewer(session):
        raise HTTPException(status_code=403, detail="Reviewer access required.")
    try:
        _approval_for_user(db, session, body.approval_id)
        return agent_api.resume_execution_after_approval(db, execution_id, body.approval_id)
    except HTTPException:
        raise
    except agent_api.AgentNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found.") from exc
    except agent_api.AgentConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except agent_api.AgentAPIError as exc:
        raise HTTPException(status_code=503, detail="Agent execution could not be resumed.") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Agent execution could not be resumed.") from exc


@router.get("/refund-approvals/pending", response_model=list[RefundApprovalResponse])
def pending_approvals(session: AuthenticatedUser = Depends(require_reviewer), db: Session = Depends(get_db)):
    try:
        customer_ids = _customer_filter(session)
        if customer_ids == []:
            return []
        return refund_approvals.list_pending_refund_approvals(db, customer_ids=customer_ids)
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Approval queue is unavailable.") from exc


def _approval_history_response(db: Session, item) -> RefundApprovalHistoryResponse:
    ticket_row = ticket_service.get_ticket(db, item.ticket_id)
    if ticket_row is None:
        raise refund_approvals.ApprovalNotFoundError("Approval ticket was not found.")
    execution_result = None
    if item.status == "executed":
        _, refund = refund_approvals.execute_approved_refund(db, item.id)
        execution_result = RefundExecutionSummary(
            refund_id=refund.id, amount=refund.amount, status=refund.status,
            executed_at=item.executed_at or refund.created_at,
        )
    base = RefundApprovalResponse.model_validate(item)
    return RefundApprovalHistoryResponse(
        **base.model_dump(), customer_id=ticket_row.customer_id,
        ticket_subject=ticket_row.subject, execution_result=execution_result,
    )


@router.get("/customers/{customer_id}/refund-approvals",
            response_model=list[RefundApprovalHistoryResponse])
def customer_refund_approvals(customer_id: int,
                              session: AuthenticatedUser = Depends(require_user),
                              db: Session = Depends(get_db)):
    _customer(session, customer_id)
    try:
        approvals = refund_approvals.list_refund_approvals(db, customer_id=customer_id)
        return [_approval_history_response(db, item) for item in approvals]
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Approval history is unavailable.") from exc


@router.get("/refund-approvals/history", response_model=list[RefundApprovalHistoryResponse])
def approval_history(session: AuthenticatedUser = Depends(require_reviewer), db: Session = Depends(get_db)):
    try:
        customer_ids = _customer_filter(session)
        if customer_ids == []:
            return []
        approvals = refund_approvals.list_refund_approvals(db, customer_ids=customer_ids)
        return [_approval_history_response(db, item) for item in approvals]
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Approval history is unavailable.") from exc


@router.get("/refund-approvals/{approval_id}", response_model=RefundApprovalResponse)
def approval(approval_id: int, session: AuthenticatedUser = Depends(require_reviewer), db: Session = Depends(get_db)):
    try:
        _approval_for_user(db, session, approval_id)
        return refund_approvals.get_refund_approval(db, approval_id)
    except refund_approvals.ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found.") from exc
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Approval is unavailable.") from exc


@router.post("/refund-approvals/{approval_id}/approve", response_model=RefundApprovalResponse)
def approve(approval_id: int, body: RefundApprovalDecision,
            session: AuthenticatedUser = Depends(require_csrf), db: Session = Depends(get_db)):
    if not _is_reviewer(session):
        raise HTTPException(status_code=403, detail="Reviewer access required.")
    try:
        _approval_for_user(db, session, approval_id)
        return refund_approvals.approve_refund(db, approval_id, session.subject, body.confirm_policy_review)
    except refund_approvals.ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found.") from exc
    except refund_approvals.InvalidApprovalTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except refund_approvals.RefundEligibilityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Approval could not be recorded.") from exc


@router.post("/refund-approvals/{approval_id}/reject", response_model=RefundApprovalResponse)
def reject(approval_id: int, body: RefundRejection,
           session: AuthenticatedUser = Depends(require_csrf), db: Session = Depends(get_db)):
    if not _is_reviewer(session):
        raise HTTPException(status_code=403, detail="Reviewer access required.")
    try:
        _approval_for_user(db, session, approval_id)
        return refund_approvals.reject_refund(db, approval_id, session.subject, body.reason)
    except refund_approvals.ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found.") from exc
    except refund_approvals.InvalidApprovalTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except refund_approvals.RefundEligibilityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Rejection could not be recorded.") from exc


@router.post("/refund-approvals/{approval_id}/execute", response_model=RefundExecutionResult)
def execute_approval(approval_id: int, session: AuthenticatedUser = Depends(require_csrf),
                     db: Session = Depends(get_db)):
    if not _is_reviewer(session):
        raise HTTPException(status_code=403, detail="Reviewer access required.")
    try:
        _approval_for_user(db, session, approval_id)
        approval, refund = refund_approvals.execute_approved_refund(db, approval_id)
        return RefundExecutionResult(
            approval=RefundApprovalResponse.model_validate(approval),
            refund_id=refund.id, payment_id=refund.payment_id,
            amount=refund.amount, status=refund.status, reason=refund.reason,
            idempotency_key=refund.idempotency_key, created_at=refund.created_at,
        )
    except refund_approvals.ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Resource not found.") from exc
    except refund_approvals.InvalidApprovalTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except refund_approvals.RefundEligibilityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Refund execution could not be completed.") from exc
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Refund execution could not be completed.") from exc


@router.get("/refund-approvals/{approval_id}/execution", response_model=RefundExecutionResult)
def refund_execution_result(approval_id: int, session: AuthenticatedUser = Depends(require_reviewer),
                            db: Session = Depends(get_db)):
    try:
        _approval_for_user(db, session, approval_id)
        approval = refund_approvals.get_refund_approval(db, approval_id)
        if approval.status != "executed" or approval.refund_id is None:
            raise HTTPException(status_code=404, detail="Execution result not found.")
        approval, refund = refund_approvals.execute_approved_refund(db, approval_id)
        return RefundExecutionResult(approval=RefundApprovalResponse.model_validate(approval),
                                    refund_id=refund.id, payment_id=refund.payment_id,
                                    amount=refund.amount, status=refund.status, reason=refund.reason,
                                    idempotency_key=refund.idempotency_key, created_at=refund.created_at)
    except refund_approvals.ApprovalError as exc:
        raise HTTPException(status_code=503, detail="Execution result could not be verified.") from exc
