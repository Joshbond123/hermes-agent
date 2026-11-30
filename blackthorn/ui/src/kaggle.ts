import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './api'

/** What the server measured about the Kaggle-served model. Nothing here is guessed in the browser. */
export type KaggleStatus = {
  provider: string
  label: string
  kernel: string
  model: string
  url: string
  configured: boolean
  restartable: boolean
  last_restart: number
  health: {
    ok: boolean
    status: string
    model: string
    url?: string
    latency_ms?: number
    models?: string[]
    model_served?: boolean | null
    error?: string
    checked_at?: number
    recovery?: { ok: boolean; error?: string }
  }
  power?: KagglePower
  usage?: KaggleUsage
  settings?: KaggleSettings
  /** Rotation: which GPU is serving, and what the other one is doing. */
  active?: 'primary' | 'backup'
  primary?: GpuSide
  backup?: GpuSide
  rotation?: GpuRotation
}

export type GpuSide = {
  name: string
  configured: boolean
  active: boolean
  ok?: boolean
  kernel?: string
  url?: string
  model?: string
  hours_remaining?: number | null
  quota_exhausted?: boolean
}

export type GpuRotation = {
  active: string
  backup_configured: boolean
  last_switch: number
  history: { at: number; to: string; reason: string }[]
}

export type KaggleUsage = {
  hours_total: number
  hours_used: number
  hours_remaining: number
  percent_used: number
  current_session_seconds: number
  sessions_this_week: number
  idle_minutes: number
  week_label: string
  hours_basis: string
  usage_source: string
}

export type KagglePower = {
  on: boolean
  stop_requested: boolean
  stop_reason: string
  starting: boolean
  last_activity: number | null
  last_activity_reason: string
  busy: string
}

export type KaggleSettings = {
  idle_minutes: number
  idle_choices: number[]
  weekly_hours: number
}

export type KaggleTest = {
  ok: boolean
  model: string
  url: string
  ttft_ms: number | null
  total_ms: number
  chars: number
  tool_calls: number
  answer: string
}

export type KaggleView = {
  status: KaggleStatus | null
  test: KaggleTest | null
  loading: boolean
  busy: boolean
  error: string
  refresh: () => void
  recover: () => Promise<void>
  runTest: () => Promise<void>
  power: (on: boolean) => Promise<void>
  saveSettings: (patch: { idle_minutes?: number; weekly_hours?: number }) => Promise<void>
}

/**
 * Live health of the self-hosted model, polled from the server.
 *
 * The server probes the endpoint and (if it is down) re-runs the kernel, so this hook never has to
 * decide anything; it shows the measured state and offers the two actions that exist.
 */
export function useKaggle(): KaggleView {
  const [status, setStatus] = useState<KaggleStatus | null>(null)
  const [test, setTest] = useState<KaggleTest | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const inflight = useRef(false)

  const refresh = useCallback(() => {
    if (inflight.current) return
    inflight.current = true
    void (async () => {
      try {
        setStatus(await api.kaggle.status())
        setError('')
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Kaggle status is unavailable.')
      } finally {
        setLoading(false)
        inflight.current = false
      }
    })()
  }, [])

  useEffect(() => {
    refresh()
    const id = setInterval(refresh, 30000)
    const wake = () => { if (document.visibilityState === 'visible') refresh() }
    document.addEventListener('visibilitychange', wake)
    return () => {
      clearInterval(id)
      document.removeEventListener('visibilitychange', wake)
    }
  }, [refresh])

  const recover = useCallback(async () => {
    setBusy(true)
    try {
      await api.kaggle.recover()
      refresh()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'The recovery attempt failed.')
    } finally {
      setBusy(false)
    }
  }, [refresh])

  const runTest = useCallback(async () => {
    setBusy(true)
    try {
      setTest(await api.kaggle.test())
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'The test completion failed.')
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const power = useCallback(async (on: boolean) => {
    setBusy(true)
    try {
      if (on) await api.kaggle.start()
      else await api.kaggle.stop()
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : `Could not switch the GPU ${on ? 'on' : 'off'}.`)
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const saveSettings = useCallback(async (patch: { idle_minutes?: number; weekly_hours?: number }) => {
    setBusy(true)
    try {
      await api.kaggle.saveSettings(patch)
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the GPU settings.')
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  return { status, test, loading, busy, error, refresh, recover, runTest, power, saveSettings }
}
