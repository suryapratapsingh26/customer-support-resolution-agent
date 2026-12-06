import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ApiError } from './api/client'
import { supportApi } from './api/support'
import { StatusBadge } from './components/ui'
import type { AgentExecution, AgentMessage, CustomerConversationAccess } from './types'
import './customer-support.css'

const ACCESS_STORAGE_KEY = 'northstar-customer-conversation'

function storedAccess(): CustomerConversationAccess | null {
  try {
    const raw = sessionStorage.getItem(ACCESS_STORAGE_KEY)
    if (!raw) return null
    const access = JSON.parse(raw) as CustomerConversationAccess
    if (!access.ticket_id || !access.session_id || !Number.isFinite(Date.parse(access.expires_at))
      || Date.parse(access.expires_at) <= Date.now()) {
      sessionStorage.removeItem(ACCESS_STORAGE_KEY)
      return null
    }
    return access
  } catch {
    sessionStorage.removeItem(ACCESS_STORAGE_KEY)
    return null
  }
}

export default function CustomerComplaintPage() {
  const [access, setAccess] = useState<CustomerConversationAccess | null>(storedAccess)
  const [email, setEmail] = useState('')
  const [orderId, setOrderId] = useState('')
  const [subject, setSubject] = useState('')
  const [description, setDescription] = useState('')
  const [messages, setMessages] = useState<AgentMessage[]>([])
  const [execution, setExecution] = useState<AgentExecution | null>(null)
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const pendingMessage = useRef<{ content: string; key: string } | null>(null)

  const refreshConversation = async (current = access) => {
    if (!current) return
    setLoading(true)
    setError('')
    try {
      const [conversation, status] = await Promise.all([
        supportApi.customerConversation(current.session_id),
        supportApi.customerSessionStatus(current.session_id),
      ])
      setMessages(conversation.messages)
      setExecution(status.current_execution)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Conversation could not be loaded.')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (access) void refreshConversation(access)
  }, [access?.session_id])

  const submitComplaint = async (event: FormEvent) => {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const result = await supportApi.createCustomerComplaint({
        email: email.trim(),
        order_id: Number(orderId),
        subject: subject.trim(),
        description: description.trim(),
      })
      sessionStorage.setItem(ACCESS_STORAGE_KEY, JSON.stringify(result))
      setAccess(result)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Your complaint could not be submitted.')
    } finally {
      setBusy(false)
    }
  }

  const sendMessage = async (event: FormEvent) => {
    event.preventDefault()
    if (!access || !draft.trim() || busy) return
    const content = draft.trim()
    const pending = pendingMessage.current?.content === content
      ? pendingMessage.current
      : { content, key: `customer-message-${crypto.randomUUID()}` }
    pendingMessage.current = pending
    setBusy(true)
    setError('')
    try {
      await supportApi.sendCustomerMessage(
        access.session_id, content, pending.key,
      )
      setDraft('')
      pendingMessage.current = null
      await refreshConversation(access)
    } catch (err) {
      if (err instanceof ApiError && err.status === 503 && err.executionId) {
        await refreshConversation(access)
      } else {
        setError(err instanceof Error ? err.message : 'Your message could not be sent.')
      }
    } finally {
      setBusy(false)
    }
  }

  const startOver = () => {
    sessionStorage.removeItem(ACCESS_STORAGE_KEY)
    setAccess(null)
    setMessages([])
    setExecution(null)
    setError('')
  }

  return <main className="customer-support-page">
    <header className="customer-support-header">
      <a className="customer-support-brand" href="/customer-support"><span className="brand-mark">N</span> Northstar Support</a>
      <a className="customer-support-staff-link" href="/">Support Desk</a>
    </header>
    <section className="customer-support-content">
      <div className="eyebrow">CUSTOMER SUPPORT</div>
      <h1>{access ? `Conversation for ticket #${access.ticket_id}` : 'How can we help?'}</h1>
      <p className="customer-support-intro">
        {access
          ? 'Your complaint is saved. Continue the conversation with our support agent below.'
          : 'Submit your issue using the email address and order number associated with your purchase.'}
      </p>
      {error && <div className="inline-error" role="alert">{error}</div>}
      {!access ? <form className="customer-complaint-form" onSubmit={submitComplaint}>
        <label htmlFor="customer-email">Email address<input id="customer-email" type="email" autoComplete="email" required maxLength={255} value={email} onChange={event => setEmail(event.target.value)} /></label>
        <label htmlFor="customer-order">Order number<input id="customer-order" type="number" min="1" step="1" required value={orderId} onChange={event => setOrderId(event.target.value)} /></label>
        <label htmlFor="customer-subject">What is the issue about?<input id="customer-subject" required maxLength={255} value={subject} onChange={event => setSubject(event.target.value)} /></label>
        <label htmlFor="customer-description">Describe your issue<textarea id="customer-description" required maxLength={10000} rows={5} value={description} onChange={event => setDescription(event.target.value)} /></label>
        <p className="customer-support-note">We verify that the email and order number match before creating a support ticket.</p>
        <button className="button button-primary" type="submit" disabled={busy}>{busy ? 'Submitting…' : 'Submit complaint'} <span>→</span></button>
      </form> : <section className="customer-conversation">
        <div className="customer-conversation-toolbar">
          <div><b>Support agent</b><small>Ticket #{access.ticket_id}</small></div>
          <div className="customer-conversation-actions">
            {execution && <StatusBadge status={execution.status} />}
            <button type="button" className="button button-outline button-small" disabled={loading} onClick={() => void refreshConversation()}>{loading ? 'Refreshing…' : 'Refresh'}</button>
          </div>
        </div>
        {execution?.recommendation && <article className="customer-recommendation">
          <b>Current recommendation</b>
          <p>{execution.recommendation.proposed_resolution}</p>
          <small>{execution.recommendation.explanation}</small>
        </article>}
        <div className="customer-messages" aria-live="polite">
          {messages.length === 0
            ? <p className="customer-conversation-empty">Add a message to continue. The agent will use your complaint details to investigate.</p>
            : messages.map(message => <article className={`customer-message ${message.role}`} key={message.id}>
              <b>{message.role === 'assistant' ? 'Support agent' : 'You'}</b>
              <p>{message.content}</p>
              <time>{new Date(message.created_at).toLocaleString()}</time>
            </article>)}
          {execution?.status === 'failed' && <p className="inline-error">{execution.error_info || 'The agent could not complete this request.'}</p>}
        </div>
        <form className="customer-message-form" onSubmit={sendMessage}>
          <label htmlFor="customer-message">Message the support agent</label>
          <textarea id="customer-message" rows={3} maxLength={10000} required value={draft} onChange={event => setDraft(event.target.value)} />
          <button className="button button-primary" type="submit" disabled={busy || !draft.trim() || execution?.status === 'waiting_for_approval'}>{busy ? 'Sending…' : 'Send message'} <span>↑</span></button>
        </form>
        {execution?.status === 'waiting_for_approval' && <p className="customer-support-note">Your issue requires a human review. You can continue once the review is complete.</p>}
        <button className="customer-start-over" type="button" onClick={startOver}>Start a new complaint</button>
      </section>}
    </section>
  </main>
}
