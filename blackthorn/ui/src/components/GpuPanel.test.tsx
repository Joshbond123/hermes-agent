// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { GpuPanel } from './GpuPanel'
import type { KaggleStatus, KaggleView } from '../kaggle'

afterEach(() => { cleanup(); vi.clearAllMocks() })

const status = (over: Partial<KaggleStatus> = {}): KaggleStatus => ({
  provider: 'kaggle-gpu', label: 'Qwen3.8 27B (Kaggle GPU)',
  kernel: 'black797/vexa-direct-gpu-endpoint', model: 'qwen3.8-27b-uncensored-q6_k',
  url: 'https://example.ngrok-free.dev/v1', configured: true, restartable: true, last_restart: 0,
  health: { ok: true, status: 'ONLINE', model: 'qwen3.8-27b-uncensored-q6_k', latency_ms: 212,
    models: ['qwen3.8-27b-uncensored-q6_k'], model_served: true, checked_at: 1795981935 },
  ...over,
})

const view = (over: Partial<KaggleView> = {}): KaggleView => ({
  status: status(), test: null, loading: false, busy: false, error: '',
  refresh: vi.fn(), recover: vi.fn(async () => {}), runTest: vi.fn(async () => {}),
  power: vi.fn(async () => {}), saveSettings: vi.fn(async () => {}),
  ...over,
})

const open = (kaggle: KaggleView) => render(<GpuPanel kaggle={kaggle} open onToggle={vi.fn()} onClose={vi.fn()} />)

describe('the self-hosted model panel', () => {
  it('reports the measured state and latency instead of a guess', () => {
    open(view())
    expect(screen.getByTestId('gpu-state').textContent).toBe('ONLINE')
    expect(screen.getByTestId('gpu-latency').textContent).toBe('212 ms')
    expect(screen.getByText('qwen3.8-27b-uncensored-q6_k')).toBeTruthy()
  })

  it('says why the endpoint is down and offers recovery', async () => {
    const kaggle = view({ status: status({ health: { ok: false, status: 'UNREACHABLE', model: 'x', error: 'ConnectTimeout' } }) })
    open(kaggle)
    expect(screen.getByTestId('gpu-state').textContent).toBe('UNREACHABLE')
    expect(screen.getByTestId('gpu-error').textContent).toContain('ConnectTimeout')
    fireEvent.click(screen.getByTestId('gpu-recover'))
    expect(kaggle.recover).toHaveBeenCalled()
  })

  it('shows the timing of a real streamed answer once one has run', () => {
    open(view({ test: { ok: true, model: 'qwen', url: 'u', ttft_ms: 430, total_ms: 910, chars: 2, tool_calls: 0, answer: 'OK' } }))
    expect(screen.getByTestId('gpu-test-result').textContent).toContain('430 ms')
    expect(screen.getByTestId('gpu-test-result').textContent).toContain('OK')
  })

  it('cannot run a test prompt while the endpoint is offline', () => {
    open(view({ status: status({ health: { ok: false, status: 'DOWN', model: 'x' } }) }))
    expect((screen.getByTestId('gpu-test') as HTMLButtonElement).disabled).toBe(true)
  })

  it('switches the GPU on and off from the panel', () => {
    const off = view({ status: status({ power: { on: false, stop_requested: true, stop_reason: 'idle 21 min', starting: false, last_activity: null, last_activity_reason: '', busy: '' },
      health: { ok: false, status: 'STOPPING', model: 'x', error: 'idle 21 min' } }) })
    open(off)
    expect(screen.getByTestId('gpu-power-state').textContent).toBe('Off')
    expect(screen.getByTestId('gpu-power').textContent).toContain('Turn GPU on')
    expect(screen.getByTestId('gpu-state').textContent).toBe('OFF')
    fireEvent.click(screen.getByTestId('gpu-power'))
    expect(off.power).toHaveBeenCalledWith(true)
  })

  it('turns a running GPU off and refuses to pretend a busy one is idle', () => {
    const on = view({ status: status({ power: { on: true, stop_requested: false, stop_reason: '', starting: false, last_activity: 1795981935, last_activity_reason: 'inference', busy: '1 task(s) running' } }) })
    open(on)
    expect(screen.getByTestId('gpu-power').textContent).toContain('Turn GPU off')
    expect(screen.getByText(/will not stop now/)).toBeTruthy()
    fireEvent.click(screen.getByTestId('gpu-power'))
    expect(on.power).toHaveBeenCalledWith(false)
  })

  it('plots measured hours against the weekly allowance', () => {
    open(view({ status: status({ usage: { hours_total: 30, hours_used: 7.5, hours_remaining: 22.5, percent_used: 25,
      current_session_seconds: 3720, sessions_this_week: 3, idle_minutes: 20, week_label: '2026-11-28',
      hours_basis: 'measured', usage_source: 'measured from observed GPU sessions' },
      settings: { idle_minutes: 20, idle_choices: [5, 10, 15, 20, 30, 45, 60], weekly_hours: 30 } }) }))
    expect(screen.getByTestId('gpu-quota-numbers').textContent).toBe('7.5 / 30 h')
    expect(screen.getByTestId('gpu-quota-legend').textContent).toContain('22.5 h left')
    expect(screen.getByTestId('gpu-quota-bar').getAttribute('aria-valuenow')).toBe('25')
    expect(screen.getByTestId('gpu-quota-bar').querySelector('i')?.getAttribute('style')).toContain('25%')
  })
})
