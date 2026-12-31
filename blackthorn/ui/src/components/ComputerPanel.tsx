import { idleText, summarize, type ComputerView } from '../computer'
import type { PrivacyStatus } from '../types'
import { GlobeIcon, LockIcon, MonitorIcon } from './Icons'
import { Popover } from './Menu'

const STATE_TEXT: Record<string, string> = {
  ON: 'On', OFF: 'Off', STARTING: 'Starting', STOPPING: 'Pausing', ERROR: 'Error', BLOCKED: 'Blocked',
}

/** Header button: state dot, what the computer is doing, and how long it has been idle. */
export function ComputerButton({ computer, open, onToggle }: { computer: ComputerView; open: boolean; onToggle: () => void }) {
  const sum = summarize(computer)
  return (
    <button
      type="button"
      className={`cs-btn tone-${sum.tone}${open ? ' open' : ''}`}
      onClick={onToggle}
      aria-haspopup="dialog"
      aria-expanded={open}
      data-popover-trigger
      aria-label={`Computer: ${sum.label}${sum.idle ? `, idle ${sum.idle}` : ''}`}
      title={sum.detail}
      data-testid="computer-button"
    >
      <MonitorIcon className="cs-icon" />
      <span className="cs-dot" aria-hidden />
      <span className="cs-label">{sum.label}</span>
      {sum.idle && <span className="cs-hours" data-testid="computer-idle">{sum.idle}</span>}
    </button>
  )
}

/** The header toggle is a network-mode control, not a claim that a leak test ran. */
export function privacyIsDirect(computer: ComputerView): boolean {
  return computer.status?.privacy_required === false || computer.status?.network_mode === 'direct' ||
    computer.privacy?.privacy_required === false || computer.privacy?.mode === 'direct' ||
    computer.privacy?.direct_network === true
}

export function PrivacyButton({ computer }: { computer: ComputerView }) {
  const direct = privacyIsDirect(computer)
  const known = Boolean(computer.status || computer.privacy)
  const label = !known ? 'Network mode' : direct ? 'Direct network' : 'Privacy on'
  return (
    <button
      type="button"
      className={`cs-btn privacy-btn ${direct ? 'direct' : 'protected'}`}
      onClick={() => void computer.setMode(direct ? 'vpn+tor' : 'direct')}
      disabled={!known || computer.busy !== null}
      aria-pressed={!direct}
      aria-label={direct ? 'Turn on privacy with VPN and Tor' : 'Turn off privacy and use direct network'}
      title={direct
        ? 'Direct network: VPN, Tor, identity masking and the kill switch are off. Click to enable VPN + Tor.'
        : 'Privacy on: VPN + Tor and the kill switch. Click to use direct network.'}
      data-testid="privacy-toggle"
    >
      {direct ? <GlobeIcon className="cs-icon" /> : <LockIcon className="cs-icon" />}
      <span className="cs-dot" aria-hidden />
      <span className="cs-label">{computer.busy === 'mode' ? 'Changing…' : label}</span>
    </button>
  )
}

function Row({ label, value, strong }: { label: string; value: string; strong?: boolean }) {
  return (
    <div className="cs-kv">
      <span>{label}</span>
      <span className={strong ? 'cs-strong' : undefined}>{value}</span>
    </div>
  )
}

function PrivacyBody({ privacy, busy, onVerify, onMode, starting = false }: {
  privacy: PrivacyStatus | null
  busy: ComputerView['busy']
  onVerify: () => void
  onMode: (mode: 'direct' | 'vpn' | 'vpn+tor') => void
  starting?: boolean
}) {
  if (!privacy) return <p className="muted small">Reading the privacy layer…</p>
  if (privacy.mode === 'direct' || privacy.privacy_required === false || privacy.direct_network === true) {
    return (
      <>
        <div className="cs-pill tone-ok" data-testid="privacy-state">Direct network · privacy off</div>
        <p className="cs-note" data-testid="privacy-direct-note">
          VPN, Tor, DNS tunneling, identity masking and the kill switch are disabled. Traffic uses the sandbox&apos;s
          direct connection; no privacy or leak-free guarantee is claimed.
        </p>
        <div className="cs-grid">
          <div><div className="cs-kv-label">Network</div><div className="cs-kv-value">Direct</div></div>
          <div><div className="cs-kv-label">Root</div><div className="cs-kv-value">{privacy.root_ready ? 'passwordless · sandbox only' : 'checking…'}</div></div>
        </div>
        <div className="cs-actions">
          <button type="button" className="btn ghost" onClick={() => onMode('vpn+tor')} disabled={busy !== null} data-testid="privacy-enable">
            Turn on VPN + Tor
          </button>
        </div>
      </>
    )
  }
  if (!privacy.configured) {
    return (
      <p className="muted small" data-testid="privacy-state">
        No WireGuard profile is configured on this server, so the privacy layer is not active. External
        network access is blocked; local file and shell operations remain available.
      </p>
    )
  }
  if (privacy.stale) {
    return (
      <p className="muted small" data-testid="privacy-state">
        {privacy.error || 'The saved privacy status is from an earlier boot. It is re-applied and re-verified on the next start.'}
      </p>
    )
  }
  if (!privacy.applied) {
    return (
      <p className="muted small" data-testid="privacy-state">
        {privacy.error || (starting
          ? 'Starting the computer and applying the privacy layer. Network access opens as soon as it is verified; local files and commands work meanwhile.'
          : 'The privacy layer is not applied on this computer yet; it is applied before the computer becomes usable.')}
      </p>
    )
  }
  const tor = privacy.mode === 'vpn+tor'
  const verified = privacy.verified === true
  const ready = privacy.ready === true
  const label = ready
    ? (tor ? 'VPN + Tor verified' : 'VPN verified')
    : verified ? 'Layer down — re-verifying' : 'Not verified — external network blocked'
  const age = privacy.verification?.age_s
  return (
    <>
      <div className={`cs-pill tone-${ready ? 'ok' : 'bad'}`} data-testid="privacy-state">{label}</div>
      {!ready && (
        <p className="cs-note" data-testid="privacy-blocked">
          {privacy.error || 'External network access stays blocked until a live leak probe passes on this boot. Local file and shell operations remain available.'}
        </p>
      )}
      <div className="cs-grid">
        <div><div className="cs-kv-label">Exit (VPN)</div><div className="cs-kv-value" data-testid="privacy-vpn-ip">{privacy.exit_ip || '—'}</div></div>
        {tor && <div><div className="cs-kv-label">Exit (Tor)</div><div className="cs-kv-value" data-testid="privacy-tor-ip">{privacy.tor_exit_ip || '—'}</div></div>}
        <div><div className="cs-kv-label">DNS</div><div className="cs-kv-value">{privacy.dns || '—'}</div></div>
        <div><div className="cs-kv-label">Kill switch</div><div className="cs-kv-value">{privacy.kill_switch ? 'on' : 'off'}</div></div>
      </div>
      <Row label="WireGuard" value={privacy.wireproxy === 'up' ? 'connected' : 'down'} />
      <Row label="Tor" value={privacy.tor === 'up'
        ? (tor ? 'bootstrapped (traffic exit)' : 'bootstrapped (DNS transport)')
        : 'down'} />
      <Row label="Verified" value={verified
        ? `yes${typeof age === 'number' ? ` · ${Math.max(0, Math.round(age))}s ago` : ''}`
        : 'no — external network blocked until a probe passes'} />
      <Row label="Endpoint" value={privacy.endpoint || '—'} />
      {privacy.components && privacy.components.length > 0 && (
        <div data-testid="privacy-components">
          {privacy.components.map((c) => (
            <Row key={c.name} label={c.name} value={`${c.status} — ${c.detail}`} />
          ))}
        </div>
      )}
      <div className="cs-actions">
        <button type="button" className="btn" onClick={onVerify} disabled={busy !== null} data-testid="privacy-verify">
          {busy === 'verify' ? 'Testing…' : 'Run leak test'}
        </button>
        <button type="button" className="btn ghost" onClick={() => onMode(tor ? 'vpn' : 'vpn+tor')} disabled={busy !== null} data-testid="privacy-mode">
          {tor ? 'Use VPN only' : 'Use VPN + Tor'}
        </button>
      </div>
    </>
  )
}

/** The computer panel: power, the idle clock, the workspace, and the privacy layer's measured state. */
export function ComputerPanel({ computer, onClose }: { computer: ComputerView; onClose: () => void }) {
  const { status, usage, privacy, verify, error, busy } = computer
  const state = status?.state || usage?.state || 'OFF'
  const blocked = state === 'BLOCKED' || Boolean(status?.blocked)
  const externalBlocked = Boolean(status?.external_blocked)
  const canStop = state === 'ON' || state === 'ERROR' || state === 'BLOCKED'
  const idle = status ? idleText(status.idle_seconds) : ''
  const window = status ? idleText(status.idle_stop_seconds) : '3h 0m'
  return (
    <Popover className="cs-panel" onClose={onClose} testId="computer-panel">
      <div className="cs-panel-head">
        <div>
          <div className="cs-panel-title">Computer</div>
          <div className="muted small">{status?.workspace || '/workspace'} · OpenHands sandbox</div>
        </div>
        <span className={`cs-pill tone-${blocked ? 'bad' : state === 'ON' ? (externalBlocked ? 'warn' : 'ok') : state === 'ERROR' ? 'bad' : state === 'OFF' ? 'off' : 'warn'}`} data-testid="computer-state">
          {STATE_TEXT[state] || state}
        </span>
      </div>

      {externalBlocked && !blocked && (
        <p className="cs-note" data-testid="computer-external-blocked">
          External network access is blocked until privacy is verified. The computer itself is available for local
          files and shell commands; network tools will refuse work.
        </p>
      )}

      {blocked && (
        <p className="cs-note" data-testid="computer-blocked">
          The computer is blocked until its privacy protection is verified. Network activity is refused, not merely
          reported. Use “Retry privacy” or “Run leak test” below.
        </p>
      )}

      <div className="cs-grid">
        <div><div className="cs-kv-label">Idle</div><div className="cs-kv-value" data-testid="computer-idle">{state === 'ON' ? idle : '—'}</div></div>
        <div><div className="cs-kv-label">Pauses after</div><div className="cs-kv-value">{window}</div></div>
        <div><div className="cs-kv-label">Agent using it</div><div className="cs-kv-value">{status?.agent_using ? 'yes' : 'no'}</div></div>
        <div><div className="cs-kv-label">Ran this month</div><div className="cs-kv-value">{usage ? `${usage.hours_used.toFixed(1)} h` : '—'}</div></div>
      </div>
      {status?.sandbox && <Row label="Sandbox" value={status.sandbox} />}
      {status?.boot && <Row label="Boot" value={status.boot.slice(0, 8)} />}
      {(error || status?.error) && <p className="muted small" data-testid="computer-error">{error || status?.error}</p>}

      <div className="cs-actions">
        {state === 'OFF' || state === 'ERROR' || blocked ? (
          <button type="button" className="btn" onClick={() => void computer.start()} disabled={busy !== null} data-testid="computer-start">
            {busy === 'start' ? 'Starting…' : blocked ? 'Retry privacy' : 'Start computer'}
          </button>
        ) : (
          <button type="button" className="btn" onClick={() => void computer.stop()} disabled={busy !== null || !canStop} data-testid="computer-stop">
            {busy === 'stop' ? 'Pausing…' : 'Pause computer'}
          </button>
        )}
        <button type="button" className="btn ghost" onClick={() => void computer.restart()} disabled={busy !== null} data-testid="computer-restart">
          {busy === 'restart' ? 'Restarting…' : 'Restart'}
        </button>
      </div>

      <div className="cs-panel-head" style={{ marginTop: 14 }}>
        <div>
          <div className="cs-panel-title">Privacy</div>
          <div className="muted small">optional VPN + Tor · direct network is the default</div>
        </div>
      </div>
      <PrivacyBody privacy={privacy} busy={busy} starting={computer.status?.state === 'STARTING'} onVerify={() => void computer.verifyLeaks()} onMode={(m) => void computer.setMode(m)} />
      {verify && (
        <div className="cs-grid" data-testid="privacy-verify-result">
          <div><div className="cs-kv-label">Verdict</div><div className="cs-kv-value">{verify.ok === true ? 'passed' : 'not passed'}</div></div>
          <div><div className="cs-kv-label">Direct route</div><div className="cs-kv-value">{verify.direct_egress || '—'}</div></div>
          <div><div className="cs-kv-label">IPv6</div><div className="cs-kv-value">{verify.ipv6_egress || '—'}</div></div>
          <div><div className="cs-kv-label">DNS resolver</div><div className="cs-kv-value">{verify.dns_resolver_ip || '—'}</div></div>
          <div><div className="cs-kv-label">Kill switch</div><div className="cs-kv-value">{verify.kill_switch_failover || '—'}</div></div>
        </div>
      )}

      <p className="muted small">
        A task starts the computer by itself and pauses it after {window} without work. Pausing never deletes
        files: the workspace, installed packages and network configuration survive, so unfinished work resumes.
      </p>
      {status?.agent_using && (
        <p className="cs-note">A task is using the computer, so it will not be paused until the task finishes.</p>
      )}
      <div className="cs-foot muted small">
        Updated {new Date(computer.fetchedAt || Date.now()).toLocaleTimeString()} · refreshes every few seconds
      </div>
    </Popover>
  )
}
