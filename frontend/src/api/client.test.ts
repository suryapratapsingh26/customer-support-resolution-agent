import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiClient, ApiError, setCsrfToken } from './client'
import { supportApi } from './support'

afterEach(() => { vi.unstubAllGlobals(); setCsrfToken(undefined) })

describe('same-origin BFF client', () => {
  it('sends cookies on same-origin API requests', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(new ApiClient().get('/customers')).resolves.toEqual({ ok: true })
    expect(fetchMock).toHaveBeenCalledWith('/api/bff/customers', expect.objectContaining({ credentials: 'same-origin' }))
  })

  it('attaches the CSRF token to state-changing requests', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    setCsrfToken('csrf-only-not-an-auth-credential')
    await new ApiClient().post('/auth/logout', {})
    expect(fetchMock.mock.calls[0][1].headers.get('X-CSRF-Token')).toBe('csrf-only-not-an-auth-credential')
  })

  it('allows the email/password login request before a CSRF token exists', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ authenticated: true }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(new ApiClient().postUnauthenticated('/auth/login', {
      email: 'agent@example.test', password: 'not-stored-here',
    })).resolves.toEqual({ authenticated: true })
    expect(fetchMock.mock.calls[0][1].headers.has('X-CSRF-Token')).toBe(false)
  })

  it('uses public customer conversation routes without staff CSRF state', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ messages: [] }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(new ApiClient().publicGet('/public/agent-sessions/13/messages'))
      .resolves.toEqual({ messages: [] })
    const [url, options] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/bff/public/agent-sessions/13/messages')
    expect(options.headers.has('X-CSRF-Token')).toBe(false)
  })

  it('uses the backend customer complaint and conversation contracts with same-origin cookies', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({
        ticket_id: 42, session_id: 13, expires_at: '2099-01-01T00:00:00Z',
      }), { status: 201 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ session: {}, messages: [] }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ session: {}, current_execution: null }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ message: {}, execution: {} }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    const complaint = {
      email: 'avery@example.test', order_id: 8,
      subject: 'Damaged item', description: 'The item arrived damaged.',
    }

    await expect(supportApi.createCustomerComplaint(complaint)).resolves.toMatchObject({
      ticket_id: 42, session_id: 13,
    })
    await supportApi.customerConversation(13)
    await supportApi.customerSessionStatus(13)
    await supportApi.sendCustomerMessage(13, 'Please help with the damage.', 'customer-message-001')

    const calls = fetchMock.mock.calls
    expect(calls.map(([url, options]) => [url, options.method])).toEqual([
      ['/api/bff/public/complaints', 'POST'],
      ['/api/bff/public/agent-sessions/13/messages', 'GET'],
      ['/api/bff/public/agent-sessions/13', 'GET'],
      ['/api/bff/public/agent-sessions/13/messages', 'POST'],
    ])
    for (const [, options] of calls) {
      expect(options.credentials).toBe('same-origin')
      expect(options.headers.has('X-CSRF-Token')).toBe(false)
    }
    expect(JSON.parse(calls[0][1].body as string)).toEqual(complaint)
    expect(JSON.parse(calls[3][1].body as string)).toEqual({
      content: 'Please help with the damage.',
      idempotency_key: 'customer-message-001',
    })
  })

  it('sanitizes authentication failures', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: 'secret internal detail' }), { status: 401 })))
    await expect(new ApiClient().get('/private')).rejects.toThrow('Your access has expired')
  })

  it('preserves only the safe execution identifier from failed agent responses', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: { message: 'Agent execution failed.', execution_id: 27, provider_secret: 'hidden' } }), { status: 503 })))
    try {
      await new ApiClient().get('/agent')
      throw new Error('expected request failure')
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError)
      expect(error).toMatchObject({ message: 'Agent execution failed.', executionId: 27 })
      expect(JSON.stringify(error)).not.toContain('hidden')
    }
  })
})
