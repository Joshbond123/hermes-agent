import { useEffect, useState } from 'react'
import { api, ApiError } from '../api'
import type { GroqKey, GroqKeys as GroqKeysInfo, InferwayKey, ProviderInfo, ProviderModels, ProviderTest } from '../types'
import { Dialog } from './Dialog'
import { SystemPromptDialog } from './SystemPrompt'

const INFERWAY_KEY_MIN = 16
const GROQ_KEY_MIN = 16

/** Inferway API keys saved on the server. Keys are added one at a time, with no limit. */
function InferwayKeys() {
  const [keys, setKeys] = useState<InferwayKey[]>([])
  const [active, setActive] = useState('')
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading')
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState<string | null>(null)

  const load = async () => {
    const r = await api.inferway.keys()
    setKeys(r.keys); setActive(r.active); setPhase('ready')
  }
  useEffect(() => {
    load().catch((e) => { setError(e instanceof ApiError ? e.message : 'Could not load the Inferway keys.'); setPhase('error') })
  }, [])

  const add = async () => {
    const key = value.trim()
    setMessage(''); setError(null)
    if (key.length < INFERWAY_KEY_MIN) { setError('Paste the whole key; it is longer than that.'); return }
    setBusy(true)
    try {
      const r = await api.inferway.add(key)
      setValue('')
      setMessage(r.added ? `Key saved (${r.total} saved here). Blackthorn moves to another key only when the one in use fails.` : 'That key is already saved.')
      await load()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Could not add the key.')
    } finally { setBusy(false) }
  }
  const remove = async (id: string) => {
    setBusy(true); setMessage(''); setError(null)
    try {
      await api.inferway.remove(id)
      setMessage('Key removed.')
      await load()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Could not remove the key.')
    } finally { setBusy(false) }
  }

  return (
    <>
      <p className="muted small">Keys for the Inferway model. Blackthorn keeps using one key and moves to the next only when a key is rejected or rate-limited. Add as many as you like.</p>
      <ul className="key-list" data-testid="inferway-key-list">
        {keys.map((k) => (
          <li key={k.id} className="key-row" data-testid="inferway-key" data-source={k.source}>
            <code className="key-label">{k.label}</code>
            <span className="muted small">{k.source === 'settings' ? 'added here' : 'server environment'}</span>
            {k.id === active && <span className="ok-text small" data-testid="inferway-key-active">in use</span>}
            {k.source === 'settings' && (
              <button type="button" className="btn small" disabled={busy} onClick={() => void remove(k.id)} aria-label={`Remove key ${k.label}`}>Remove</button>
            )}
          </li>
        ))}
        {phase === 'ready' && keys.length === 0 && <li className="muted small" data-testid="inferway-key-empty">No Inferway keys yet.</li>}
      </ul>
      <form className="key-add" onSubmit={(e) => { e.preventDefault(); void add() }}>
        <label className="field">Inferway API key
          <input type="password" autoComplete="off" spellCheck={false} value={value} data-testid="inferway-key-input"
            placeholder="inferway_live_…" disabled={busy || phase !== 'ready'}
            onChange={(e) => { setValue(e.target.value); setMessage('') }} />
        </label>
        <button className="btn" type="submit" disabled={busy || phase !== 'ready' || value.trim().length < INFERWAY_KEY_MIN} data-testid="inferway-key-add">
          {busy ? 'Working…' : 'Add key'}
        </button>
      </form>
      {error && <p className="error-text small" role="alert" data-testid="inferway-key-error">{error}</p>}
      {message && <p className="ok-text small" role="status" data-testid="inferway-key-status">{message}</p>}
    </>
  )
}

/** GroqCloud keys for GPT-OSS 120B: added one at a time with no limit, each shown with its health. */
function GroqKeys() {
  const [info, setInfo] = useState<GroqKeysInfo | null>(null)
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading')
  const [value, setValue] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [checks, setChecks] = useState<Record<string, string>>({})

  const load = async () => {
    const r = await api.groq.keys()
    setInfo(r); setPhase('ready')
  }
  useEffect(() => {
    load().catch((e) => { setError(e instanceof ApiError ? e.message : 'Could not load the GroqCloud keys.'); setPhase('error') })
  }, [])

  const add = async () => {
    const key = value.trim()
    setMessage(''); setError(null)
    if (key.length < GROQ_KEY_MIN) { setError('Paste the whole key; it is longer than that.'); return }
    setBusy(true)
    try {
      const r = await api.groq.add(key)
      setValue('')
      setMessage(r.added ? `Key saved (${r.total} saved here). Blackthorn moves to another key only when the one in use fails.` : 'That key is already saved.')
      await load()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Could not add the key.')
    } finally { setBusy(false) }
  }
  const remove = async (id: string) => {
    setBusy(true); setMessage(''); setError(null)
    try {
      await api.groq.remove(id)
      setMessage('Key removed.')
      await load()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Could not remove the key.')
    } finally { setBusy(false) }
  }
  const test = async (k: GroqKey) => {
    setBusy(true); setError(null)
    setChecks((c) => ({ ...c, [k.id]: 'Checking…' }))
    try {
      const r = await api.groq.test(k.id)
      const text = r.ok
        ? `Working: GroqCloud answered in ${(r.latency_ms / 1000).toFixed(1)} s.`
        : `Not working: ${r.code === 'invalid_key' ? 'GroqCloud rejected this key.' : r.code === 'rate_limited' ? 'GroqCloud is rate-limiting this key right now.' : r.code === 'unreachable' ? 'GroqCloud did not answer.' : r.error || r.code || 'request failed'}`
      setChecks((c) => ({ ...c, [k.id]: text }))
      await load()
    } catch (e) {
      setChecks((c) => ({ ...c, [k.id]: e instanceof ApiError ? e.message : 'Could not check the key.' }))
    } finally { setBusy(false) }
  }
  const setEffort = async (effort: string) => {
    setBusy(true); setError(null)
    try {
      await api.groq.setReasoning(effort)
      await load()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Could not save the reasoning setting.')
    } finally { setBusy(false) }
  }

  const state = (k: GroqKey) => k.state === 'in_use' ? 'in use' : k.state === 'benched' ? `resting (retries in ${k.retry_in_s ?? 0} s)` : 'ready'

  return (
    <>
      <p className="muted small">
        Keys for GPT-OSS 120B on GroqCloud. Blackthorn keeps using one key and moves to the next only when a key is rejected,
        rate-limited or out of quota; a failing key is rested and picked up again later. Add as many as you like: nothing here
        increases GroqCloud's own limits for a key. Keys are stored on the server and are never shown or sent to the browser.
      </p>
      <ul className="key-list" data-testid="groq-key-list">
        {(info?.keys ?? []).map((k) => (
          <li key={k.id} className="key-row" data-testid="groq-key" data-source={k.source} data-state={k.state}>
            <code className="key-label">{k.label}</code>
            <span className="muted small">{k.source === 'settings' ? 'added here' : 'server environment'}</span>
            <span className={k.state === 'benched' ? 'error-text small' : 'ok-text small'} data-testid="groq-key-state">{state(k)}</span>
            <button type="button" className="btn small" disabled={busy} onClick={() => void test(k)} aria-label={`Check key ${k.label}`}>Check</button>
            {k.source === 'settings' && (
              <button type="button" className="btn small" disabled={busy} onClick={() => void remove(k.id)} aria-label={`Remove key ${k.label}`}>Remove</button>
            )}
            {checks[k.id] && <span className="muted small" data-testid="groq-key-check">{checks[k.id]}</span>}
          </li>
        ))}
      </ul>
      {phase === 'ready' && info && info.keys.length === 0 && <li className="muted small" data-testid="groq-key-empty">No GroqCloud keys yet.</li>}
      <form className="key-add" onSubmit={(e) => { e.preventDefault(); void add() }}>
        <label className="field">GroqCloud API key
          <input type="password" autoComplete="off" spellCheck={false} value={value} data-testid="groq-key-input"
            placeholder="gsk_…" disabled={busy || phase !== 'ready'}
            onChange={(e) => { setValue(e.target.value); setMessage('') }} />
        </label>
        <button className="btn" type="submit" disabled={busy || phase !== 'ready' || value.trim().length < GROQ_KEY_MIN} data-testid="groq-key-add">
          {busy ? 'Working…' : 'Add key'}
        </button>
      </form>
      {info && (
        <label className="field small">Reasoning effort before answering
          <select value={info.reasoning_effort} disabled={busy} onChange={(e) => void setEffort(e.target.value)} data-testid="groq-reasoning">
            {info.reasoning_efforts.map((e) => <option key={e} value={e}>{e}</option>)}
          </select>
        </label>
      )}
      {error && <p className="error-text small" role="alert" data-testid="groq-key-error">{error}</p>}
      {message && <p className="ok-text small" role="status" data-testid="groq-key-status">{message}</p>}
    </>
  )
}

const PROVIDER_BLURB: Record<string, string> = {
  abliterator: 'Uncensored hosted models over an OpenAI-compatible API. Native tool calling; the agent keeps its computer and skills on this model.',
  freellm: 'APIsFreeLLM: a free hosted model over an OpenAI-compatible API, with no key, signup or payment. Native tool calling, so the agent keeps its computer and skills on this model. About one request per second and two in parallel per address.',
}

/** Abliterator and APIsFreeLLM: keys by id, a real connection test, and the live model catalogue. */
function Providers() {
  const [rows, setRows] = useState<ProviderInfo[]>([])
  const [phase, setPhase] = useState<'loading' | 'ready' | 'error'>('loading')
  const [value, setValue] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState<string>('')
  const [message, setMessage] = useState<Record<string, string>>({})
  const [error, setError] = useState<Record<string, string>>({})
  const [tests, setTests] = useState<Record<string, ProviderTest>>({})
  const [models, setModels] = useState<Record<string, ProviderModels>>({})

  const load = async () => {
    setRows(await api.providers.list()); setPhase('ready')
  }
  useEffect(() => {
    load().catch((e) => { setError({ ...error, all: e instanceof ApiError ? e.message : 'Could not load the providers.' }); setPhase('error') })
  }, [])

  const run = async (id: string, label: string, fn: () => Promise<void>) => {
    setBusy(id); setMessage({ ...message, [id]: '' }); setError({ ...error, [id]: '' })
    try { await fn() } catch (e) {
      setError({ ...error, [id]: e instanceof ApiError ? e.message : `Could not ${label}.` })
    } finally { setBusy('') }
  }
  const add = (id: string) => run(id, 'add the key', async () => {
    const key = (value[id] || '').trim()
    const r = await api.providers.addKey(id, key)
    setValue({ ...value, [id]: '' })
    setMessage({ ...message, [id]: r.added ? `Key saved (${r.total} saved here).` : 'That key is already saved.' })
    await load()
  })
  const remove = (id: string, keyId: string) => run(id, 'remove the key', async () => {
    await api.providers.removeKey(id, keyId)
    setMessage({ ...message, [id]: 'Key removed.' })
    await load()
  })
  const test = (id: string) => run(id, 'test the connection', async () => {
    const r = await api.providers.test(id)
    setTests({ ...tests, [id]: r })
    setMessage({ ...message, [id]: r.ok ? `Connected: ${r.model} answered "${(r.sample || '').trim()}" in ${(r.latency_ms / 1000).toFixed(1)}s${r.anonymous ? ' (anonymous key: lowest queue priority)' : ''}.` : '' })
    if (!r.ok) setError({ ...error, [id]: `The provider did not answer: ${r.error || r.code || 'no response'}` })
  })
  const showModels = (id: string) => run(id, 'read the model list', async () => {
    const r = await api.providers.models(id)
    setModels({ ...models, [id]: r })
    if (!r.ok) setError({ ...error, [id]: r.error || 'The provider did not list its models.' })
  })

  return (
    <>
      {phase === 'loading' && <p className="muted small">Reading the provider settings…</p>}
      {phase === 'error' && <p className="error-text small" role="alert">{error.all}</p>}
      {rows.map((p) => (
        <div key={p.id} className="provider" data-testid={`provider-${p.id}`} style={{ marginTop: '12px' }}>
          <strong>{p.label}</strong>
          <p className="muted small">{PROVIDER_BLURB[p.id]}</p>
          <p className="muted small" data-testid={`provider-${p.id}-state`}>
            {p.available ? (p.id === 'freellm' ? 'No key needed: this endpoint is open.' : (p.anonymous ? 'No personal key: requests use the anonymous key.' : 'Ready.')) : `Not available: ${p.reason}`}
            {' '}Model id <code>{p.model}</code>, endpoint <code>{p.base_url}</code>.
          </p>
          <ul className="key-list" data-testid={`provider-${p.id}-keys`}>
            {p.keys.map((k) => (
              <li key={k.id} className="key-row" data-source={k.source}>
                <code>{k.label}</code>
                <span className="muted small">{k.source === 'settings' ? 'saved in Settings' : 'from the server environment'}</span>
                {k.source === 'settings' && (
                  <button type="button" className="btn" disabled={busy === p.id} data-testid={`provider-${p.id}-remove`}
                    onClick={() => remove(p.id, k.id)}>Remove</button>
                )}
              </li>
            ))}
          </ul>
          {p.id !== 'freellm' && (<form className="provider-add" onSubmit={(e) => { e.preventDefault(); if (!busy && (value[p.id] || '').trim().length >= 8) add(p.id) }}>
            <label className="field">{p.label} API key
              <input type="password" autoComplete="off" spellCheck={false} value={value[p.id] || ''} data-testid={`provider-${p.id}-key-input`}
                placeholder="sk-abl-v1-…"
                disabled={!!busy} onChange={(e) => setValue({ ...value, [p.id]: e.target.value })} />
            </label>
            <button className="btn" type="submit" disabled={!!busy || (value[p.id] || '').trim().length < 8} data-testid={`provider-${p.id}-add`}>Save key</button>
          </form>)}
          <div style={{ display: 'flex', gap: '8px', marginTop: '8px' }}>
            <button type="button" className="btn" disabled={!!busy} data-testid={`provider-${p.id}-test`} onClick={() => test(p.id)}>Test connection</button>
            <button type="button" className="btn" disabled={!!busy} data-testid={`provider-${p.id}-models`} onClick={() => showModels(p.id)}>Show live models</button>
          </div>
          {tests[p.id] && (
            <p className={tests[p.id].ok ? 'ok-text small' : 'error-text small'} role="status" data-testid={`provider-${p.id}-test-result`}>
              {tests[p.id].ok ? `Connected in ${(tests[p.id].latency_ms / 1000).toFixed(1)}s.` : `Not connected (${(tests[p.id].latency_ms / 1000).toFixed(1)}s): ${tests[p.id].error || tests[p.id].code}`}
            </p>
          )}
          {models[p.id] && (
            <ul className="key-list" data-testid={`provider-${p.id}-model-list`} style={{ maxHeight: '180px', overflowY: 'auto' }}>
              {models[p.id].models.map((m) => (
                <li key={m.id} className="key-row"><code>{m.id}</code>
                  {m.count !== undefined && <span className="muted small">{m.count} worker(s), queue {Math.round(m.queued || 0)}</span>}
                </li>
              ))}
            </ul>
          )}
          {error[p.id] && <p className="error-text small" role="alert" data-testid={`provider-${p.id}-error`}>{error[p.id]}</p>}
          {message[p.id] && <p className="ok-text small" role="status" data-testid={`provider-${p.id}-status`}>{message[p.id]}</p>}
        </div>
      ))}
    </>
  )
}

export function SettingsDialog({
  theme,
  onTheme,
  onClose,
  onPromptSaved,
}: {
  theme: 'system' | 'light' | 'dark'
  onTheme: (t: 'system' | 'light' | 'dark') => void
  onClose: () => void
  onPromptSaved: () => void
}) {
  const [promptOpen, setPromptOpen] = useState(false)
  const [currentPassword, setCurrentPassword] = useState('')
  const [newPassword, setNewPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [passwordBusy, setPasswordBusy] = useState(false)
  const [passwordMessage, setPasswordMessage] = useState('')

  return (
    <>
      <Dialog title="Settings" onClose={onClose} testId="settings-dialog">
        <div className="settings-body" data-testid="settings-body">
          <section className="settings-section">
            <h3 className="settings-h">Appearance</h3>
            <label className="field row">
              <span>Theme</span>
              <select
                value={theme}
                onChange={(e) => onTheme(e.target.value as 'system' | 'light' | 'dark')}
                data-testid="theme-select"
                aria-label="Theme"
              >
                <option value="system">System</option>
                <option value="dark">Dark</option>
                <option value="light">Light</option>
              </select>
            </label>
          </section>
          <section className="settings-section">
            <h3 className="settings-h">Agent</h3>
            <p className="muted small">System prompt shapes how Blackthorn answers. Changes apply to the next message.</p>
            <button
              type="button"
              className="btn"
              data-testid="open-system-prompt"
              onClick={() => setPromptOpen(true)}
            >
              Edit system prompt
            </button>
          </section>
          <section className="settings-section">
            <h3 className="settings-h">Inferway API keys</h3>
            <InferwayKeys />
          </section>
          <section className="settings-section">
            <h3 className="settings-h">GroqCloud API keys · GPT-OSS 120B</h3>
            <GroqKeys />
          </section>
          <section className="settings-section">
            <h3 className="settings-h">Abliterator &amp; APIsFreeLLM</h3>
            <Providers />
          </section>
          <section className="settings-section">
            <h3 className="settings-h">Account</h3>
            <form onSubmit={async (e) => {
              e.preventDefault(); setPasswordMessage('')
              if (passwordBusy) return
              if (newPassword !== confirmPassword) { setPasswordMessage('New passwords do not match.'); return }
              if (currentPassword === newPassword) { setPasswordMessage('Choose a different new password.'); return }
              setPasswordBusy(true)
              try {
                await api.auth.reset(currentPassword, newPassword)
                setCurrentPassword(''); setNewPassword(''); setConfirmPassword('')
                setPasswordMessage('Password changed. Other sessions have been signed out.')
              } catch (err) {
                setPasswordMessage(err instanceof ApiError ? err.message : 'Could not change password')
              } finally { setPasswordBusy(false) }
            }}>
              <p className="muted small">Change your owner password here. You will stay signed in; other sessions will be signed out.</p>
              <label className="field">Current password <input type="password" autoComplete="current-password" value={currentPassword} onChange={e => setCurrentPassword(e.target.value)} required disabled={passwordBusy} /></label>
              <label className="field">New password (16+ characters) <input type="password" autoComplete="new-password" minLength={16} value={newPassword} onChange={e => setNewPassword(e.target.value)} required disabled={passwordBusy} /></label>
              <label className="field">Confirm new password <input type="password" autoComplete="new-password" minLength={16} value={confirmPassword} onChange={e => setConfirmPassword(e.target.value)} required disabled={passwordBusy} /></label>
              <button className="btn" type="submit" disabled={passwordBusy}>{passwordBusy ? 'Changing…' : 'Change password'}</button>
              {passwordMessage && <p role="status" className="muted small">{passwordMessage}</p>}
            </form>
            <button type="button" className="btn" onClick={() => void api.auth.logout().then(() => window.location.reload())}>Sign out</button>
          </section>
        </div>
        <div className="dialog-actions">
          <span className="spacer" />
          <button type="button" className="btn primary" onClick={onClose} data-testid="settings-close">
            Done
          </button>
        </div>
      </Dialog>
      {promptOpen && (
        <SystemPromptDialog
          onClose={() => setPromptOpen(false)}
          onSaved={() => {
            onPromptSaved()
            setPromptOpen(false)
          }}
        />
      )}
    </>
  )
}
