import { useEffect, useState } from 'react'
import { api, ApiError } from '../api'
import type { InferwayKey } from '../types'
import { Dialog } from './Dialog'
import { SystemPromptDialog } from './SystemPrompt'

const INFERWAY_KEY_MIN = 16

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
