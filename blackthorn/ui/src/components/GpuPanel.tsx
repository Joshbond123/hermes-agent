import { useState } from 'react'
import type { ColabAccount, ColabView } from '../colab'
import type { KaggleView } from '../kaggle'
import { ChipIcon } from './Icons'
import { Popover } from './Menu'

/** Header chip for the self-hosted model: green only when the endpoint actually answered. */
export function KaggleButton({ kaggle, open, onToggle }: { kaggle: KaggleView; open: boolean; onToggle: () => void }) {
  const health = kaggle.status?.health
  const power = kaggle.status?.power
  const starting = power?.starting || health?.status === 'STARTING' || health?.status === 'LOADING'
  const off = power ? !power.on : false
  const tone = health?.ok ? 'ok' : starting ? 'warn' : off ? 'idle' : health ? 'bad' : 'idle'
  const label = health?.ok ? 'GPU on' : starting ? 'GPU booting' : off ? 'GPU off' : health ? 'GPU down' : 'GPU'
  const hours = kaggle.status?.usage?.hours_remaining
  return (
    <button
      type="button"
      className={`cs-btn tone-${tone}${open ? ' open' : ''}`}
      onClick={onToggle}
      aria-haspopup="dialog"
      aria-expanded={open}
      data-popover-trigger
      title={health?.error || power?.stop_reason || kaggle.status?.url || 'The Kaggle GPU that serves Qwen'}
      data-testid="gpu-button"
    >
      <ChipIcon className="cs-icon" />
      <span className="cs-dot" aria-hidden />
      <span className="cs-label">{label}</span>
      {health?.ok && health.latency_ms ? <span className="cs-hours">{health.latency_ms} ms</span> : null}
      {!health?.ok && hours != null ? <span className="cs-hours">{hours} h left</span> : null}
    </button>
  )
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="cs-kv">
      <span>{label}</span>
      <span>{value}</span>
    </div>
  )
}

function clock(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return h > 0 ? `${h} h ${m} min` : `${m} min`
}

/** Primary and spare side by side: which one is serving, and whether the spare is even configured. */
function Rotation({ kaggle }: { kaggle: KaggleView }) {
  const status = kaggle.status
  const rotation = status?.rotation
  const sides = [
    { key: 'primary', label: 'Primary GPU', side: status?.primary },
    { key: 'backup', label: 'Backup GPU', side: status?.backup },
  ]
  if (!rotation?.backup_configured) {
    return (
      <div className="cs-grid" data-testid="gpu-rotation">
        <div><div className="cs-kv-label">Primary</div><div className="cs-kv-value">{status?.primary?.ok ? 'Serving' : 'Down'}</div></div>
        <div><div className="cs-kv-label">Backup</div><div className="cs-kv-value">Not configured</div></div>
      </div>
    )
  }
  const last = rotation.history?.[rotation.history.length - 1]
  return (
    <div data-testid="gpu-rotation">
      <div className="cs-grid">
        {sides.map(({ key, label, side }) => (
          <div key={key}>
            <div className="cs-kv-label">{label}{side?.active ? ' · active' : ''}</div>
            <div className="cs-kv-value">
              {side?.configured === false ? 'not configured'
                : side?.ok ? 'Serving'
                : side?.quota_exhausted ? 'Quota spent'
                : 'Standby'}
              {side?.hours_remaining != null ? ` · ${side.hours_remaining} h left` : ''}
            </div>
          </div>
        ))}
      </div>
      <p className="muted small" data-testid="gpu-rotation-note">
        {last
          ? `Switched to ${last.to} at ${new Date(last.at * 1000).toLocaleTimeString()} — ${last.reason}`
          : 'Primary is preferred; the backup starts only when the primary cannot serve.'}
      </p>
    </div>
  )
}

function ColabSection({ colab }: { colab: ColabView }) {
  const [label, setLabel] = useState('')
  const [code, setCode] = useState('')
  const [notice, setNotice] = useState('')
  const pending = colab.pending
  const start = async () => {
    setNotice('')
    const account = await colab.connect(label)
    if (account) {
      setCode('')
      setNotice('Authorization URL ready. Open it, approve Colab, then paste the code below.')
    }
  }
  const finish = async () => {
    if (!pending) return
    const account = await colab.submitCode(pending.id, code)
    if (account) {
      setCode('')
      setNotice(`Connected ${account.email || account.label}. The token is saved on the server.`)
    }
  }
  const statusTone = (a: ColabAccount) => a.status === 'connected' ? 'ok' : a.status === 'authorizing' ? 'warn' : 'bad'
  return (
    <section className="cs-colab" data-testid="colab-section">
      <div className="cs-colab-head">
        <div>
          <div className="cs-kv-label">Google Colab</div>
          <div className="muted small">Official Colab CLI · OAuth token stored server-side</div>
        </div>
        <span className="cs-pill tone-info" data-testid="colab-count">{colab.summary?.connected ?? 0} connected</span>
      </div>

      <p className="muted small">
        Only one Colab GPU runtime will be active at a time. Add as many accounts as you need; the active one rotates only when a new runtime is activated.
      </p>

      <div className="cs-colab-add">
        <label className="cs-field">
          <span>Account label</span>
          <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="e.g. personal Colab" disabled={colab.busy} data-testid="colab-label" />
        </label>
        <button type="button" className="btn" onClick={() => void start()} disabled={colab.busy} data-testid="colab-connect">
          {colab.busy && !pending ? 'Starting…' : 'Connect Colab'}
        </button>
      </div>

      {!colab.summary?.cli_installed && (
        <p className="muted small" data-testid="colab-cli-missing">The official Colab CLI is not installed on this host yet.</p>
      )}
      {colab.error && <p className="muted small" data-testid="colab-error">{colab.error}</p>}
      {notice && <p className="muted small" data-testid="colab-notice">{notice}</p>}

      {pending?.oauth_url && (
        <form className="cs-colab-oauth" onSubmit={(e) => { e.preventDefault(); void finish() }} data-testid="colab-oauth">
          <div className="cs-kv-label">Step 1 — open Google authorization</div>
          <a href={pending.oauth_url} target="_blank" rel="noreferrer" className="cs-colab-link" data-testid="colab-oauth-url">
            Open Google authorization
          </a>
          <div className="cs-kv-label">Step 2 — paste the authorization code</div>
          <input
            value={code}
            onChange={(e) => setCode(e.target.value)}
            placeholder="Paste the code Google shows"
            autoComplete="one-time-code"
            spellCheck={false}
            disabled={colab.busy}
            data-testid="colab-code"
          />
          <button type="submit" className="btn" disabled={colab.busy || !code.trim()} data-testid="colab-finish">
            {colab.busy ? 'Connecting…' : 'Finish connection'}
          </button>
        </form>
      )}

      {colab.accounts.length > 0 && (
        <ul className="cs-colab-list" data-testid="colab-accounts">
          {colab.accounts.map((a) => (
            <li key={a.id} className="cs-colab-account" data-testid={`colab-account-${a.id}`}>
              <div className="cs-colab-identity">
                <strong>{a.email || a.label}</strong>
                <span className="muted small">{a.email ? a.label : 'Google Colab'} · {a.runtime?.state?.replace('_', ' ') || 'not started'}{a.runtime?.gpu ? ` · ${a.runtime.gpu}` : ''}</span>
                {a.runtime?.base_url && <a href={a.runtime.base_url} target="_blank" rel="noreferrer" className="cs-colab-link small">Open model endpoint</a>}
                {a.runtime?.detail && <span className="muted small cs-colab-detail">{a.runtime.detail}</span>}
              </div>
              <span className={`cs-pill tone-${statusTone(a)}`}>{a.status}</span>
              {a.active && <span className="cs-pill tone-ok">active</span>}
              <div className="cs-colab-actions">
                {(a.runtime?.state === 'not_started' || a.runtime?.state === 'error') && (
                  <button type="button" className="btn small" onClick={() => void colab.activate(a.id)} disabled={colab.busy} data-testid={`colab-activate-${a.id}`}>Activate GPU</button>
                )}
                {(a.runtime?.state === 'running' || a.runtime?.state === 'starting') && (
                  <button type="button" className="btn small" onClick={() => void colab.serve(a.id)} disabled={colab.busy} data-testid={`colab-serve-${a.id}`}>Start model</button>
                )}
                {a.runtime?.state === 'starting_model' && <span className="muted small">Starting model…</span>}
                {a.runtime?.state !== 'not_started' && (
                  <button type="button" className="btn ghost small" onClick={() => void colab.stop(a.id)} disabled={colab.busy} data-testid={`colab-stop-${a.id}`}>Stop</button>
                )}
                <button type="button" className="btn ghost small" onClick={() => void colab.remove(a.id)} disabled={colab.busy} data-testid={`colab-remove-${a.id}`}>Remove</button>
              </div>
            </li>
          ))}
        </ul>
      )}

      {colab.accounts.length === 0 && !pending && (
        <p className="muted small" data-testid="colab-empty">No Colab accounts connected yet. Click Connect Colab to authorize one.</p>
      )}
      {colab.accounts.some((a) => a.status === 'connected') && !colab.summary?.active && (
        <p className="muted small" data-testid="colab-no-active">No Colab runtime is active yet. The account is connected; runtime activation is the next step.</p>
      )}
    </section>
  )
}

/**
 * The GPU controller: the one place the Kaggle GPU is switched on and off.
 *
 * Everything it shows is measured by the server — the probe result, the session length, and the
 * weekly hours spent, which are summed from this deployment's own observed sessions. Kaggle
 * publishes no usage API, so the weekly allowance is a labelled setting the operator can correct
 * to the figure in their account; the bar plots measured hours against it.
 */
export function GpuPanel({ kaggle, colab, open, onToggle, onClose }: {
  kaggle: KaggleView
  colab?: ColabView
  open: boolean
  onToggle: () => void
  onClose: () => void
}) {
  const [busy, setBusy] = useState<'recover' | 'test' | 'power' | null>(null)
  const [idleDraft, setIdleDraft] = useState<number | null>(null)
  const [quotaDraft, setQuotaDraft] = useState<string>('')
  const health = kaggle.status?.health
  const power = kaggle.status?.power
  const usage = kaggle.status?.usage
  const settings = kaggle.status?.settings
  const running = power ? power.on : Boolean(health?.ok)
  const run = async (kind: 'recover' | 'test' | 'power') => {
    setBusy(kind)
    try {
      if (kind === 'recover') await kaggle.recover()
      else if (kind === 'test') await kaggle.runTest()
      else await kaggle.power(!running)
    } finally {
      setBusy(null)
    }
  }
  const percent = usage?.percent_used ?? 0
  const quotaTone = percent >= 90 ? 'bad' : percent >= 70 ? 'warn' : 'ok'
  const state = health?.ok ? (health.status || 'ONLINE') : power?.starting ? 'STARTING' : power && !power.on ? 'OFF' : health?.status || (kaggle.loading ? 'CHECKING' : 'UNKNOWN')
  const powerNote = !power ? ''
    : power.busy ? `Working: ${power.busy} — it will not stop now`
    : !power.on ? (power.stop_reason || 'Switched off')
    : power.last_activity ? `Stops after ${settings?.idle_minutes ?? 20} min idle · last used ${new Date(power.last_activity * 1000).toLocaleTimeString()}`
    : `Stops after ${settings?.idle_minutes ?? 20} min idle`
  return (
    <div className="rel">
      <KaggleButton kaggle={kaggle} open={open} onToggle={onToggle} />
      {open && (
        <Popover className="cs-panel" onClose={onClose} testId="gpu-panel">
          <div className="cs-panel-head">
            <div>
              <div className="cs-panel-title">{kaggle.status?.label || 'Kaggle GPU model'}</div>
              <div className="muted small">{kaggle.status?.kernel || 'black797/vexa-direct-gpu-endpoint'}</div>
            </div>
            <span className={`cs-pill tone-${health?.ok ? 'ok' : power?.starting ? 'warn' : power && !power.on ? 'off' : health ? 'bad' : 'warn'}`} data-testid="gpu-state">
              {state}
            </span>
          </div>

          <div className="cs-power">
            <div>
              <div className="cs-kv-label">GPU</div>
              <div className="cs-power-state" data-testid="gpu-power-state">{running ? 'On' : 'Off'}</div>
              {powerNote && <div className="muted small">{powerNote}</div>}
            </div>
            <button
              type="button"
              className={`btn ${running ? 'ghost' : ''}`}
              onClick={() => void run('power')}
              disabled={busy !== null || (!running && !kaggle.status?.restartable)}
              data-testid="gpu-power"
            >
              {busy === 'power' ? 'Switching…' : running ? 'Turn GPU off' : 'Turn GPU on'}
            </button>
          </div>

          <div className="cs-quota" data-testid="gpu-quota">
            <div className="cs-bar-head">
              <span>Weekly GPU hours</span>
              <span data-testid="gpu-quota-numbers">{usage ? `${usage.hours_used} / ${usage.hours_total} h` : '—'}</span>
            </div>
            <div
              className={`cs-bar tone-${quotaTone}`}
              role="progressbar"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={percent}
              aria-label="Weekly GPU hours used"
              data-testid="gpu-quota-bar"
            >
              <i style={{ width: `${Math.min(100, percent)}%` }} />
            </div>
            <div className="cs-bar-legend" data-testid="gpu-quota-legend">
              <span>{usage ? `${usage.hours_remaining} h left` : '—'}</span>
              <span>{usage ? `week of ${usage.week_label} · ${usage.sessions_this_week} session(s)` : ''}</span>
            </div>
          </div>

          <Rotation kaggle={kaggle} />
          {colab && <ColabSection colab={colab} />}

          <div className="cs-grid">
            <div><div className="cs-kv-label">Latency</div><div className="cs-kv-value" data-testid="gpu-latency">{health?.latency_ms != null ? `${health.latency_ms} ms` : '—'}</div></div>
            <div><div className="cs-kv-label">Model</div><div className="cs-kv-value">{kaggle.status?.model || '—'}</div></div>
            <div><div className="cs-kv-label">Session</div><div className="cs-kv-value">{usage ? clock(usage.current_session_seconds) : '—'}</div></div>
            <div><div className="cs-kv-label">Checked</div><div className="cs-kv-value">{health?.checked_at ? new Date(health.checked_at * 1000).toLocaleTimeString() : '—'}</div></div>
          </div>
          {kaggle.status?.url && <Row label="Endpoint" value={kaggle.status.url} />}
          {health?.error && <p className="muted small" data-testid="gpu-error">{health.error}</p>}
          {kaggle.error && <p className="muted small">{kaggle.error}</p>}

          {kaggle.test && (
            <div className="cs-grid" data-testid="gpu-test-result">
              <div><div className="cs-kv-label">First token</div><div className="cs-kv-value">{kaggle.test.ttft_ms != null ? `${kaggle.test.ttft_ms} ms` : '—'}</div></div>
              <div><div className="cs-kv-label">Full answer</div><div className="cs-kv-value">{kaggle.test.total_ms} ms</div></div>
              <div><div className="cs-kv-label">Answer</div><div className="cs-kv-value">{kaggle.test.answer || '(tool call)'}</div></div>
              <div><div className="cs-kv-label">Tool calls</div><div className="cs-kv-value">{kaggle.test.tool_calls}</div></div>
            </div>
          )}

          <div className="cs-actions">
            <button type="button" className="btn" onClick={() => void run('test')} disabled={busy !== null || !health?.ok} data-testid="gpu-test">
              {busy === 'test' ? 'Asking the model…' : 'Send a test prompt'}
            </button>
            <button type="button" className="btn ghost" onClick={() => void run('recover')} disabled={busy !== null || !kaggle.status?.restartable} data-testid="gpu-recover">
              {busy === 'recover' ? 'Re-running the kernel…' : 'Recover endpoint'}
            </button>
          </div>

          <div className="cs-settings">
            <label className="cs-field">
              <span>Idle stop</span>
              <select
                value={idleDraft ?? settings?.idle_minutes ?? 20}
                disabled={busy !== null || !settings}
                onChange={(e) => { const v = Number(e.target.value); setIdleDraft(v); void kaggle.saveSettings({ idle_minutes: v }) }}
                data-testid="gpu-idle-select"
              >
                {(settings?.idle_choices ?? [5, 10, 15, 20, 30, 45, 60]).map((m) => (
                  <option key={m} value={m}>{m} min</option>
                ))}
              </select>
            </label>
            <label className="cs-field">
              <span>Weekly allowance</span>
              <input
                type="number"
                min={1}
                max={200}
                step={0.5}
                value={quotaDraft || (settings ? String(settings.weekly_hours) : '')}
                placeholder={settings ? String(settings.weekly_hours) : '30'}
                disabled={busy !== null || !settings}
                onChange={(e) => setQuotaDraft(e.target.value)}
                onBlur={() => {
                  const v = Number(quotaDraft)
                  if (quotaDraft && Number.isFinite(v) && v !== settings?.weekly_hours) void kaggle.saveSettings({ weekly_hours: v })
                  setQuotaDraft('')
                }}
                data-testid="gpu-quota-input"
              />
            </label>
          </div>
          <p className="muted small">
            {usage?.hours_basis || 'Hours used are measured from this server\'s own sessions; the allowance is a setting.'}
          </p>
          <p className="muted small">
            Recovery re-runs the Kaggle kernel and waits for the endpoint to answer again; a working kernel is
            never interrupted. The model is offered in the picker only while this probe succeeds.
          </p>
        </Popover>
      )}
    </div>
  )
}
