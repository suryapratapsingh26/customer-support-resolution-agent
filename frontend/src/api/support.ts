import { api } from './client'
import type { AgentConversation, AgentExecution, AgentMessageResult, AgentSession, AuthStatus, Customer, CustomerConversationAccess, Order, RefundApproval, RefundApprovalHistory, RefundExecutionResult, SessionStatus, Ticket, TicketContext } from '../types'

export const supportApi = {
  authStatus: () => api.get<AuthStatus>('/auth/status'),
  login: (email: string, password: string) => api.postUnauthenticated<AuthStatus>('/auth/login', { email, password }),
  createCustomerComplaint: (complaint: { email: string; order_id: number; subject: string; description: string }) =>
    api.postUnauthenticated<CustomerConversationAccess>('/public/complaints', complaint),
  customerConversation: (sessionId: number) =>
    api.publicGet<AgentConversation>(`/public/agent-sessions/${sessionId}/messages`),
  customerSessionStatus: (sessionId: number) =>
    api.publicGet<SessionStatus>(`/public/agent-sessions/${sessionId}`),
  sendCustomerMessage: (sessionId: number, content: string, key: string) =>
    api.publicPost<AgentMessageResult>(`/public/agent-sessions/${sessionId}/messages`, { content, idempotency_key: key }),
  customers: () => api.get<Customer[]>('/customers'),
  tickets: (customerId: number) => api.get<Ticket[]>(`/tickets/customer/${customerId}`),
  ticket: (ticketId: number, customerId: number) => api.get<Ticket>(`/customers/${customerId}/tickets/${ticketId}`),
  ticketContext: (ticketId: number, customerId: number) => api.get<TicketContext>(`/customers/${customerId}/tickets/${ticketId}/context`),
  customer: (customerId: number) => api.get<Customer>(`/customers/${customerId}`),
  orders: (customerId: number) => api.get<Order[]>(`/orders/customer/${customerId}`),
  order: (orderId: number, customerId: number) => api.get<Order>(`/customers/${customerId}/orders/${orderId}`),
  createSession: (ticket: Ticket, key: string) => api.post<AgentSession>(`/customers/${ticket.customer_id}/tickets/${ticket.id}/agent-sessions`, { idempotency_key: key }),
  sessionStatus: (customerId: number, sessionId: number) => api.get<SessionStatus>(`/customers/${customerId}/agent-sessions/${sessionId}`),
  conversation: (customerId: number, sessionId: number) => api.get<AgentConversation>(`/customers/${customerId}/agent-sessions/${sessionId}/messages`),
  sendMessage: (customerId: number, sessionId: number, content: string, key: string) => api.post<AgentMessageResult>(`/customers/${customerId}/agent-sessions/${sessionId}/messages`, { content, idempotency_key: key }),
  executions: (customerId: number, ticketId: number) => api.get<AgentExecution[]>(`/customers/${customerId}/tickets/${ticketId}/agent-executions`),
  execution: (customerId: number, executionId: number) => api.get<AgentExecution>(`/customers/${customerId}/agent-executions/${executionId}`),
  cancelExecution: (customerId: number, executionId: number) => api.post<AgentExecution>(`/customers/${customerId}/agent-executions/${executionId}/cancel`, {}),
  resumeExecution: (executionId: number, approvalId: number) => api.post<AgentExecution>(`/agent-executions/${executionId}/resume`, { approval_id: approvalId }),
  createRefundApproval: (customerId: number, ticketId: number, request: { order_id: number; payment_id: number; policy_basis: string; requested_amount: string; reason: string }) => api.post<RefundApproval>(`/customers/${customerId}/tickets/${ticketId}/refund-approvals`, request),
  customerApprovals: (customerId: number) => api.get<RefundApprovalHistory[]>(`/customers/${customerId}/refund-approvals`),
  pendingApprovals: () => api.get<RefundApproval[]>('/refund-approvals/pending'),
  approvalHistory: () => api.get<RefundApprovalHistory[]>('/refund-approvals/history'),
  approval: (id: number) => api.get<RefundApproval>(`/refund-approvals/${id}`),
  approve: (id: number) => api.post<RefundApproval>(`/refund-approvals/${id}/approve`, { confirm_policy_review: true }),
  reject: (id: number, reason: string) => api.post<RefundApproval>(`/refund-approvals/${id}/reject`, { reason }),
  executeRefund: (id: number) => api.post<RefundExecutionResult>(`/refund-approvals/${id}/execute`, {}),
  executionResult: (id: number) => api.get<RefundExecutionResult>(`/refund-approvals/${id}/execution`),
  logout: () => api.post<void>('/auth/logout', {}),
}
