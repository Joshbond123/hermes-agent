import * as clean from './clean'
import type { KaggleStatus } from './kaggle'
import type { FileListing, FilePreview, Session, SharedFile } from './types'

export class ApiError extends Error {
  status: number
  code: string
  constructor(status: number, code: string, message: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

async function toError(resp: Response): Promise<ApiError> {
  let code = 'http_error'
  let message = `Request failed (HTTP ${resp.status})`
  try {
    const data = await resp.json()
    const detail = data?.detail
    if (detail && typeof detail === 'object') {
      code = clean.str(detail.code) || code
      message = clean.str(detail.message) || message
    } else if (typeof detail === 'string') {
      message = detail
    } else if (Array.isArray(detail) && detail[0]?.msg) {
      code = 'invalid'
      message = clean.str(detail[0].msg)
    }
  } catch {
    /* non-JSON error body */
  }
  return new ApiError(resp.status, code, message)
}

export async function request<T>(path: string, init: RequestInit & { timeoutMs?: number } = {}): Promise<T> {
  const { timeoutMs = 20000, ...rest } = init
  const headers = new Headers(rest.headers)
  if (rest.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  let resp: Response
  try {
    resp = await fetch(path, { ...rest, headers, signal: rest.signal ?? AbortSignal.timeout(timeoutMs) })
  } catch (err) {
    const timedOut = err instanceof Error && (err.name === 'TimeoutError' || err.name === 'AbortError')
    throw new ApiError(0, timedOut ? 'timeout' : 'network', timedOut ? 'The request timed out. Check your connection and try again.' : 'Could not reach the server. Check your connection and try again.')
  }
  if (!resp.ok) throw await toError(resp)
  return (await resp.json()) as T
}

/** An answer without its main part is a failed request, so the page can say so and offer a retry. */
function whole<T>(value: T | null): T {
  if (value === null) throw new ApiError(0, 'bad_answer', 'The server sent an answer that could not be read. Try again in a moment.')
  return value
}

const json = (body: unknown): RequestInit => ({ body: JSON.stringify(body) })

export const api = {
  auth: {
    status: () => request<{ authenticated: boolean; configured: boolean }>('/api/auth/status'),
    login: (password: string) => request<{ ok: boolean }>('/api/auth/login', { method: 'POST', ...json({ password }) }),
    reset: (current_password: string, new_password: string) => request<{ ok: boolean }>('/api/auth/reset', { method: 'POST', ...json({ current_password, new_password }) }),
    logout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  },
  sessions: {
    list: (archived = false, q = '') =>
      request<unknown>(`/api/chat/sessions?archived=${archived ? 1 : 0}${q ? `&q=${encodeURIComponent(q)}` : ''}`).then((r) => whole(clean.sessions(r))),
    get: (id: string) =>
      request<unknown>(`/api/chat/sessions/${encodeURIComponent(id)}`).then((r) => whole(clean.conversation(r, id))),
    patch: (id: string, body: { title?: string; pinned?: boolean; archived?: boolean; model?: string }) =>
      request<{ session: Session }>(`/api/chat/sessions/${encodeURIComponent(id)}`, { method: 'PATCH', ...json(body) }).then((r) => ({ ...clean.session(r.session), id })),
    remove: (id: string) => request<{ ok: boolean }>(`/api/chat/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  },
  computer: {
    status: (refresh = false) => request<unknown>(`/api/computer/status${refresh ? '?refresh=true' : ''}`, { timeoutMs: 45000 }).then(clean.computerStatus),
    usage: () => request<unknown>('/api/computer/usage', { timeoutMs: 30000 }).then(clean.computerUsage),
    start: () => request<{ ok: boolean }>('/api/computer/start', { method: 'POST', timeoutMs: 300000 }),
    stop: () => request<{ ok: boolean; stopped?: boolean; reason?: string; detail?: string }>('/api/computer/stop', { method: 'POST', timeoutMs: 180000 }),
    restart: () => request<{ ok: boolean }>('/api/computer/restart', { method: 'POST', timeoutMs: 480000 }),
    privacy: () => request<unknown>('/api/computer/privacy', { timeoutMs: 60000 }).then(clean.privacy),
    verify: () => request<unknown>('/api/computer/privacy/verify', { method: 'POST', timeoutMs: 420000 }).then(clean.privacy),
    setMode: (mode: 'direct' | 'vpn' | 'vpn+tor') =>
      request<unknown>('/api/computer/privacy/mode', { method: 'POST', ...json({ mode }), timeoutMs: 420000 }).then(clean.privacy),
  },
  files: {
    list: (path: string, opts: { hidden?: boolean; start?: boolean } = {}) =>
      request<FileListing>(`/api/computer/files?path=${encodeURIComponent(path)}${opts.hidden ? '&hidden=1' : ''}${opts.start ? '&start=1' : ''}`, { timeoutMs: opts.start ? 300000 : 60000 }),
    stat: (path: string, start = false) =>
      request<SharedFile>(`/api/computer/files/stat?path=${encodeURIComponent(path)}${start ? '&start=1' : ''}`, { timeoutMs: start ? 300000 : 60000 }),
    preview: (path: string) => request<FilePreview>(`/api/computer/files/preview?path=${encodeURIComponent(path)}`, { timeoutMs: 60000 }),
    url: (path: string, inline = false) => `/api/computer/files/download?path=${encodeURIComponent(path)}${inline ? '&inline=1' : ''}`,
  },
  models: {
    list: (sessionId?: string | null) =>
      request<unknown>(`/api/models${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`).then(clean.catalogue),
    /** Switch the model of an existing conversation. The conversation itself is untouched. */
    choose: (sessionId: string, model: string) =>
      request<{ session: Session; model: string; applies_to: string; active_run?: { id: string; model: string; note: string } }>(
        `/api/chat/sessions/${encodeURIComponent(sessionId)}`, { method: 'PATCH', ...json({ model }) }),
  },
  kaggle: {
    status: () => request<unknown>('/api/kaggle/status', { timeoutMs: 45000 }).then((r) => clean.kaggle<KaggleStatus>(r)),
    start: () => request<{ ok: boolean; state: string }>('/api/gpu/start', { method: 'POST', timeoutMs: 60000 }),
    stop: () => request<{ ok: boolean; state: string }>('/api/gpu/stop', { method: 'POST', timeoutMs: 60000 }),
    saveSettings: (patch: { idle_minutes?: number; weekly_hours?: number }) =>
      request<{ settings: import('./kaggle').KaggleSettings }>('/api/gpu/settings', { method: 'PATCH', ...json(patch) }),
    recover: () => request<{ ok: boolean; status?: string; error?: string }>('/api/kaggle/recover', { method: 'POST', timeoutMs: 900000 }),
    test: () => request<import('./kaggle').KaggleTest>('/api/kaggle/test', { method: 'POST', ...json({}), timeoutMs: 180000 }),
  },
  colab: {
    accounts: () => request<unknown>('/api/colab/accounts', { timeoutMs: 45000 }).then(clean.colab),
    connect: (label: string) =>
      request<{ account: import('./colab').ColabAccount }>('/api/colab/connect', { method: 'POST', ...json({ label }), timeoutMs: 90000 })
        .then((r) => r.account),
    submitCode: (id: string, code: string) =>
      request<{ account: import('./colab').ColabAccount }>(`/api/colab/connect/${encodeURIComponent(id)}/code`, { method: 'POST', ...json({ code }), timeoutMs: 150000 })
        .then((r) => r.account),
    remove: (id: string) => request<{ ok: boolean }>(`/api/colab/accounts/${encodeURIComponent(id)}`, { method: 'DELETE', timeoutMs: 45000 }),
    activate: (id: string, gpu = 'T4') =>
      request<{ account: import('./colab').ColabAccount }>(`/api/colab/accounts/${encodeURIComponent(id)}/activate`, { method: 'POST', ...json({ gpu }), timeoutMs: 600000 })
        .then((r) => r.account),
    serve: (id: string, hfToken = '') =>
      request<{ account: import('./colab').ColabAccount }>(`/api/colab/accounts/${encodeURIComponent(id)}/serve`, { method: 'POST', ...json({ hf_token: hfToken }), timeoutMs: 60000 })
        .then((r) => r.account),
    register: (id: string, url: string, model = '') =>
      request<{ account: import('./colab').ColabAccount }>(`/api/colab/accounts/${encodeURIComponent(id)}/register`, { method: 'POST', ...json({ url, model }), timeoutMs: 45000 })
        .then((r) => r.account),
    stop: (id: string) =>
      request<{ account: import('./colab').ColabAccount }>(`/api/colab/accounts/${encodeURIComponent(id)}/stop`, { method: 'POST', timeoutMs: 120000 })
        .then((r) => r.account),
  },
  prompt: {
    get: () => request<{ prompt: string }>('/api/system-prompt').then((r) => r.prompt),
    put: (prompt: string) => request<{ ok: boolean }>('/api/system-prompt', { method: 'PUT', ...json({ prompt }) }),
  },
  inferway: {
    keys: () => request<import('./types').InferwayKeys>('/api/inferway/keys'),
    add: (key: string) => request<{ ok: boolean; added: boolean; total: number }>('/api/inferway/keys', { method: 'POST', ...json({ key }) }),
    remove: (id: string) => request<{ ok: boolean; total: number }>(`/api/inferway/keys/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  },
  groq: {
    keys: () => request<import('./types').GroqKeys>('/api/groq/keys'),
    add: (key: string) => request<{ ok: boolean; added: boolean; total: number }>('/api/groq/keys', { method: 'POST', ...json({ key }) }),
    remove: (id: string) => request<{ ok: boolean; total: number }>(`/api/groq/keys/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    test: (id: string) => request<import('./types').GroqKeyTest>(`/api/groq/keys/${encodeURIComponent(id)}/test`, { method: 'POST' }),
    setReasoning: (effort: string) => request<{ ok: boolean; reasoning_effort: string }>('/api/groq/reasoning', { method: 'PUT', ...json({ effort }) }),
  },
  providers: {
    list: () => request<{ providers: import('./types').ProviderInfo[] }>('/api/providers').then((r) => r.providers),
    addKey: (provider: string, key: string) => request<{ ok: boolean; added: boolean; total: number }>('/api/providers/keys', { method: 'POST', ...json({ provider, key }) }),
    removeKey: (provider: string, id: string) => request<{ ok: boolean; total: number }>(`/api/providers/${provider}/keys/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    test: (provider: string) => request<import('./types').ProviderTest>(`/api/providers/${provider}/test`, { method: 'POST' }),
    models: (provider: string) => request<import('./types').ProviderModels>(`/api/providers/${provider}/models`),
  },
  version: () => request<unknown>('/api/version').then(clean.version),
}
