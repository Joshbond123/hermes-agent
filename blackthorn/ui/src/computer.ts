import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError } from './api'
import type { ComputerStatus, ComputerUsage, PrivacyStatus } from './types'

export interface ComputerView {
  status: ComputerStatus | null
  usage: ComputerUsage | null
  privacy: PrivacyStatus | null
  fetchedAt: number
  error: string | null
  busy: 'start' | 'stop' | 'restart' | 'verify' | 'mode' | null
  verify: PrivacyStatus | null
  refresh: () => Promise<void>
  start: () => Promise<void>
  stop: () => Promise<void>
  restart: () => Promise<void>
  verifyLeaks: () => Promise<void>
  setMode: (mode: 'direct' | 'vpn' | 'vpn+tor') => Promise<void>
}

/**
 * Live state of the agent's computer (an OpenHands sandbox) and of its privacy layer.
 *
 * The server owns the idle clock and the stop decision; this hook only mirrors them. Status, usage
 * and privacy are fetched together, polled every 5s while the panel is open (15s otherwise) and
 * again when the tab regains focus, so "idle 2h 58m" moves in something close to real time.
 */
export function useComputer(panelOpen: boolean, notify: (kind: 'info' | 'error', text: string) => void): ComputerView {
  const [status, setStatus] = useState<ComputerStatus | null>(null)
  const [usage, setUsage] = useState<ComputerUsage | null>(null)
  const [privacy, setPrivacy] = useState<PrivacyStatus | null>(null)
  const [verify, setVerify] = useState<PrivacyStatus | null>(null)
  const [fetchedAt, setFetchedAt] = useState(0)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState<ComputerView['busy']>(null)
  const inflight = useRef(false)
  const wasUsing = useRef<boolean | null>(null)

  const apply = useCallback((s: ComputerStatus, u: ComputerUsage | null) => {
    setStatus(s)
    if (u) setUsage(u)
    if (s.privacy) setPrivacy(s.privacy)
    setFetchedAt(Date.now())
    setError(null)
    if (u && wasUsing.current === true && !s.agent_using) {
      notify('info', 'The assistant finished with the computer; it will pause when idle.')
    }
    wasUsing.current = Boolean(s.agent_using)
  }, [notify])

  const refresh = useCallback(async () => {
    if (inflight.current) return
    inflight.current = true
    try {
      const [s, u] = await Promise.all([api.computer.status(), api.computer.usage()])
      apply(s, u)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Computer status is unavailable.')
    } finally {
      inflight.current = false
    }
  }, [apply])

  useEffect(() => { void refresh() }, [refresh])
  useEffect(() => {
    const interval = panelOpen ? 5000 : 15000
    const id = setInterval(() => void refresh(), interval)
    return () => clearInterval(id)
  }, [refresh, panelOpen])
  useEffect(() => {
    const wake = () => { if (document.visibilityState === 'visible') void refresh() }
    document.addEventListener('visibilitychange', wake)
    window.addEventListener('focus', wake)
    window.addEventListener('online', wake)
    return () => {
      document.removeEventListener('visibilitychange', wake)
      window.removeEventListener('focus', wake)
      window.removeEventListener('online', wake)
    }
  }, [refresh])

  const act = useCallback(async (kind: 'start' | 'stop' | 'restart') => {
    setBusy(kind)
    try {
      const next = kind === 'start' ? await api.computer.start()
        : kind === 'stop' ? await api.computer.stop()
        : await api.computer.restart()
      if (kind === 'stop' && next && (next as { stopped?: boolean }).stopped === false) {
        notify('info', (next as { detail?: string }).detail || 'The computer is busy, so it stayed on.')
      } else {
        notify('info', kind === 'start' ? 'Starting the computer.'
          : kind === 'stop' ? 'The computer is pausing; its files are kept.'
          : 'Restarting the computer; its files are kept.')
      }
      void refresh()
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : 'The computer action failed.')
    } finally {
      setBusy(null)
      void refresh()
    }
  }, [notify, refresh])

  const verifyLeaks = useCallback(async () => {
    setBusy('verify')
    try {
      const result = await api.computer.verify()
      if (result.skipped === true && result.direct_network === true) {
        setVerify(null)
        notify('info', 'Direct network is selected. VPN, Tor and identity masking are off, so the protected-mode leak test is not applicable; no leak-free guarantee is claimed.')
      } else {
        setVerify(result)
        setPrivacy(result)
        const passed = result.ok === true || result.passed === true || result.ready === true
        notify(passed ? 'info' : 'error', passed
          ? 'Leak test passed: traffic exits through the privacy layer and direct egress is blocked.'
          : `Leak test did not pass${result.error ? `: ${result.error}` : ''}. External network access stays blocked; local operations remain available.`)
      }
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : 'The leak test could not run.')
    } finally {
      setBusy(null)
      void refresh()
    }
  }, [notify, refresh])

  const setMode = useCallback(async (mode: 'direct' | 'vpn' | 'vpn+tor') => {
    setBusy('mode')
    try {
      const next = await api.computer.setMode(mode)
      setPrivacy(next)
      if (mode === 'direct') {
        if (next.error) {
          notify('error', `Direct mode was selected, but the old privacy cleanup is incomplete: ${next.error}`)
        } else {
          notify('info', 'Privacy is off. The sandbox is using direct network access; VPN, Tor, identity masking and the kill switch are disabled.')
        }
      } else if (next.ready === false) {
        notify('error', `Mode changed but privacy did not verify: ${next.error || 'see the panel'}. External network access stays blocked; local operations remain available.`)
      } else {
        notify('info', mode === 'vpn+tor' ? 'Traffic now leaves through Proton VPN and then Tor.' : 'Traffic now leaves through Proton VPN.')
      }
      void refresh()
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : 'The privacy mode could not be changed.')
    } finally {
      setBusy(null)
      void refresh()
    }
  }, [notify, refresh])

  return {
    status, usage, privacy, verify, fetchedAt, error, busy, refresh,
    start: () => act('start'), stop: () => act('stop'), restart: () => act('restart'),
    verifyLeaks, setMode,
  }
}

export type Tone = 'ok' | 'warn' | 'bad' | 'off' | 'idle'

const LABEL: Record<string, string> = {
  ON: 'Computer on',
  OFF: 'Computer off',
  STARTING: 'Computer starting',
  STOPPING: 'Computer pausing',
  ERROR: 'Computer error',
  BLOCKED: 'Privacy blocked',
}

/** "2h 41m" for the idle clock, capped for display. */
export function idleText(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return h > 0 ? `${h}h ${m}m` : `${m}m`
}

/** One-line summary for the header button: what the computer is doing, and how long it has been idle. */
export function summarize(c: ComputerView): { label: string; tone: Tone; detail: string; idle: string } {
  const s = c.status
  if (c.error && !s) return { label: 'Computer unavailable', tone: 'bad', detail: c.error, idle: '' }
  if (!s) return { label: 'Checking computer', tone: 'idle', detail: 'Asking the server about the sandbox', idle: '' }
  const state = (c.busy === 'start' ? 'STARTING' : c.busy === 'stop' ? 'STOPPING' : s.state) || 'OFF'
  const idle = state === 'ON' && !s.agent_using ? idleText(s.idle_seconds) : ''
  if (state === 'BLOCKED' || s.blocked) {
    return { label: LABEL.BLOCKED, tone: 'bad',
             detail: s.privacy_reason || s.error || 'Privacy is not verified, so the computer is not usable', idle: '' }
  }
  if (state === 'ERROR') return { label: LABEL.ERROR, tone: 'bad', detail: s.error || 'The sandbox reported an error', idle }
  if (state === 'STARTING' || state === 'STOPPING') {
    return { label: LABEL[state], tone: 'warn', detail: state === 'STARTING' ? 'Starting the sandbox' : 'Pausing safely', idle }
  }
  if (state === 'ON') {
    if (s.agent_using) return { label: 'Computer in use', tone: 'ok', detail: 'The assistant is working on the computer now', idle: '' }
    if (s.external_blocked) {
      return { label: 'Computer on · network blocked', tone: 'warn',
               detail: s.privacy_reason || 'External network access is blocked until privacy is verified; local operations remain available', idle }
    }
    return { label: 'Computer on · idle', tone: 'ok', detail: 'It pauses by itself after three hours without work', idle }
  }
  return { label: LABEL.OFF, tone: 'off', detail: 'Off — a new task starts it again', idle }
}
