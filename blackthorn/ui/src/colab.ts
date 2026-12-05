import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from './api'

export type ColabAccount = {
  id: string
  label: string
  email: string
  status: 'authorizing' | 'connected' | 'failed' | string
  connected_at: number
  created_at: number
  oauth_url?: string
  error?: string
  active?: boolean
  runtime?: { state: string; gpu?: string; model?: string; detail?: string; base_url?: string; session?: string }
}

export type ColabSummary = {
  accounts: ColabAccount[]
  connected: number
  authorizing: number
  active: string | null
  cli_installed: boolean
}

export type ColabView = {
  summary: ColabSummary | null
  accounts: ColabAccount[]
  pending: ColabAccount | null
  loading: boolean
  busy: boolean
  error: string
  refresh: () => void
  connect: (label: string) => Promise<ColabAccount | null>
  submitCode: (id: string, code: string) => Promise<ColabAccount | null>
  remove: (id: string) => Promise<void>
  activate: (id: string) => Promise<ColabAccount | null>
  serve: (id: string) => Promise<ColabAccount | null>
  stop: (id: string) => Promise<ColabAccount | null>
}

export function useColab(): ColabView {
  const [summary, setSummary] = useState<ColabSummary | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const inflight = useRef(false)

  const refresh = useCallback(() => {
    if (inflight.current) return
    inflight.current = true
    void (async () => {
      try {
        setSummary(await api.colab.accounts())
        setError('')
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Colab accounts are unavailable.')
      } finally {
        setLoading(false)
        inflight.current = false
      }
    })()
  }, [])

  useEffect(() => {
    refresh()
    const id = setInterval(refresh, 15000)
    const wake = () => { if (document.visibilityState === 'visible') refresh() }
    document.addEventListener('visibilitychange', wake)
    return () => {
      clearInterval(id)
      document.removeEventListener('visibilitychange', wake)
    }
  }, [refresh])

  const connect = useCallback(async (label: string) => {
    setBusy(true)
    try {
      const account = await api.colab.connect(label)
      setSummary((prev) => prev ? { ...prev, accounts: [...prev.accounts.filter((a) => a.id !== account.id), account], authorizing: prev.authorizing + 1 } : prev)
      setError('')
      return account
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start the Colab authorization.')
      return null
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const submitCode = useCallback(async (id: string, code: string) => {
    const pending = summary?.accounts.find((a) => a.id === id) ?? null
    if (!pending) {
      setError('Start Connect Colab again; this authorization session has expired.')
      return null
    }
    setBusy(true)
    try {
      const account = await api.colab.submitCode(pending.id, code)
      setSummary((prev) => prev ? {
        ...prev,
        accounts: prev.accounts.map((a) => a.id === account.id ? account : a),
        connected: prev.connected + 1,
        authorizing: Math.max(0, prev.authorizing - 1),
      } : prev)
      setError('')
      return account
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Google rejected the authorization code.')
      return null
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh, summary])

  const remove = useCallback(async (id: string) => {
    setBusy(true)
    try {
      await api.colab.remove(id)
      setSummary((prev) => prev ? {
        ...prev,
        accounts: prev.accounts.filter((a) => a.id !== id),
        connected: Math.max(0, prev.connected - (prev.accounts.find((a) => a.id === id)?.status === 'connected' ? 1 : 0)),
        authorizing: Math.max(0, prev.authorizing - (prev.accounts.find((a) => a.id === id)?.status === 'authorizing' ? 1 : 0)),
      } : prev)
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not remove the Colab account.')
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const activate = useCallback(async (id: string) => {
    setBusy(true)
    try {
      const account = await api.colab.activate(id)
      setSummary((prev) => prev ? { ...prev, accounts: prev.accounts.map((a) => a.id === id ? account : a), active: account.active ? id : prev.active } : prev)
      setError('')
      return account
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not activate the Colab GPU.')
      return null
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const serve = useCallback(async (id: string) => {
    setBusy(true)
    try {
      const account = await api.colab.serve(id)
      setSummary((prev) => prev ? { ...prev, accounts: prev.accounts.map((a) => a.id === id ? account : a) } : prev)
      setError('')
      return account
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start the Colab model.')
      return null
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const stop = useCallback(async (id: string) => {
    setBusy(true)
    try {
      const account = await api.colab.stop(id)
      setSummary((prev) => prev ? { ...prev, accounts: prev.accounts.map((a) => a.id === id ? account : a), active: prev.active === id ? null : prev.active } : prev)
      setError('')
      return account
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not stop the Colab runtime.')
      return null
    } finally {
      setBusy(false)
      refresh()
    }
  }, [refresh])

  const accounts = summary?.accounts ?? []
  return {
    summary, accounts, pending: accounts.find((a) => a.status === 'authorizing') ?? null,
    loading, busy, error, refresh, connect, submitCode, remove, activate, serve, stop,
  }
}
