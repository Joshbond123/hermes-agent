import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Boundary, pageFallback } from './Boundary'
import * as clean from './clean'
import { Chat } from './components/Chat'
import { ComputerPanel } from './components/ComputerPanel'
import type { ComputerView } from './computer'
import { parseSse } from './sse'
import type { Message } from './types'

const calls: { url: string; body: string }[] = []
beforeEach(() => {
  calls.length = 0
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => { calls.push({ url, body: String(init?.body) }); return new Response('{}') }))
  Element.prototype.scrollTo = () => undefined // jsdom has none
  vi.spyOn(console, 'error').mockImplementation(() => undefined)
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

let broken = true
function Bomb({ word }: { word: string }) {
  if (broken) throw new Error(`cannot draw ${word}`)
  return <p>{word} is fine</p>
}

describe('a fault in one part of the page', () => {
  it('stays in that part, is reported, and can be tried again', () => {
    broken = true
    render(<div><p>the rest</p><Boundary name="header"><Bomb word="one" /></Boundary></div>)
    expect(screen.getByText('the rest')).toBeTruthy()
    expect(screen.getByTestId('part-error-header')).toBeTruthy()
    expect(calls.map((c) => c.url)).toEqual(['/api/client-error'])
    expect(JSON.parse(calls[0].body)).toMatchObject({ where: 'header', message: 'cannot draw one' })
    broken = false
    fireEvent.click(screen.getByText('Try again'))
    expect(screen.getByText('one is fine')).toBeTruthy()
  })

  it('is tried again by itself when its data changes', () => {
    broken = true
    const view = render(<Boundary name="chat" resetKey={1}><Bomb word="two" /></Boundary>)
    expect(screen.getByTestId('part-error-chat')).toBeTruthy()
    broken = false
    view.rerender(<Boundary name="chat" resetKey={2}><Bomb word="two" /></Boundary>)
    expect(screen.getByText('two is fine')).toBeTruthy()
  })

  it('never leaves a blank page, even at the top', () => {
    broken = true
    render(<Boundary name="page" fallback={pageFallback}><Bomb word="three" /></Boundary>)
    expect(screen.getByTestId('page-error').textContent).toContain('Your chats are safe')
    expect(screen.getByText('Reload')).toBeTruthy()
  })

  it('shows a message as plain text when its own view fails, and keeps the others', () => {
    const bad = { id: 'b', role: 'assistant', content: 'the words are kept', status: 'stop', parts: [{ type: 'text', text: 'the words are kept' }], notices: 5 } as unknown as Message
    const good = { id: 'g', role: 'user', content: 'a question', status: '', parts: [{ type: 'text', text: 'a question' }] } as Message
    act(() => { render(<Chat chat={{ sessionId: 's', title: 't', messages: [good, bad], loading: false, loadError: null, run: null }} onRegenerate={() => undefined} onRetryLoad={() => undefined} onSuggest={() => undefined} />) })
    expect(screen.getByText('a question')).toBeTruthy()
    expect(screen.getByText('the words are kept')).toBeTruthy()
    expect(screen.getAllByTestId('message')).toHaveLength(2)
  })
})

describe('answers of the server', () => {
  it('are left as they are when they are right', () => {
    const files = [{ path: 'a/b.txt', name: 'b.txt', size: 3, dir: false, mtime: 1 }]
    const c = clean.conversation({
      session: { id: 's1', title: 'Hi', pinned: false, archived: false, created_at: 1, updated_at: 2, message_count: 2, model: 'm' },
      messages: [{ id: 'm1', seq: 2, role: 'assistant', content: 'x', status: 'stop', created_at: 5, meta: { model: 'm', duration_ms: 9 },
        parts: [{ type: 'text', text: 'note', role: 'update' }, { type: 'tool', id: 'c1', name: 'share_file', status: 'ok', args: 'a/b.txt', summary: 'ok', duration_ms: 4, exit_code: 0, files }, { type: 'text', text: 'x' }] }],
      live_run: { run_id: 'r1', last_seq: 4 },
    }, 's1')!
    expect(c.live_run).toEqual({ run_id: 'r1', last_seq: 4 })
    expect(c.messages[0].parts).toHaveLength(3)
    expect(c.messages[0].parts[0]).toEqual({ type: 'text', text: 'note', role: 'update' })
    expect(c.messages[0].parts[1]).toMatchObject({ name: 'share_file', exit_code: 0, files })
    expect(c.messages[0].meta).toMatchObject({ model: 'm', duration_ms: 9 })
  })

  it('lose only what cannot be drawn', () => {
    const c = clean.conversation({ session: { id: 's', title: { x: 1 } }, messages: [null, 7, { role: 'assistant', parts: [null, { type: 'text' }, { type: 'tool' }, { type: 'chart', data: 1 }, { type: 'text', text: 'kept' }], meta: { error: 'plain words' } }] }, 's')!
    expect(c.messages).toHaveLength(1)
    expect(c.messages[0].parts.map((p) => (p.type === 'tool' ? p.name : p.text))).toEqual(['tool', 'kept'])
    expect(c.messages[0].meta?.error?.message).toBe('plain words')
    expect(typeof c.session.title).toBe('string')
    const status = clean.computerStatus({ state: 'ERROR', error: { code: 'dns', message: 'no resolver' }, sandbox: { id: 'box' }, privacy: { components: [{ name: 'tor', detail: { message: 'down' } }] } })
    expect([status.error, status.sandbox, status.privacy?.components?.[0].detail]).toEqual(['no resolver', 'box', 'down'])
  })

  it('a verified privacy layer is never shown as missing', () => {
    const verified = { applied: true, ready: true, verified: true, mode: 'vpn+tor', kill_switch: true, exit_ip: '1.2.3.4' }
    const computer = { status: null, usage: null, verify: null, fetchedAt: 0, error: '', busy: null } as unknown as ComputerView
    for (const answer of [{ ...verified, configured: true }, { ...verified, profile: { configured: true } }]) {
      render(<ComputerPanel computer={{ ...computer, privacy: clean.privacy(answer) }} onClose={() => {}} />)
      expect(screen.getByTestId('privacy-state').textContent).toBe('VPN + Tor verified')
      cleanup()
    }
    render(<ComputerPanel computer={{ ...computer, privacy: clean.privacy({ configured: false }) }} onClose={() => {}} />)
    expect(screen.getByTestId('privacy-state').textContent).toMatch(/^No WireGuard profile/)
  })

  it('without their main part count as a failed request, not as an empty history', () => {
    expect(clean.sessions({ detail: 'x' })).toBeNull()
    expect(clean.conversation({ session: null, messages: null }, 's')).toBeNull()
    expect(clean.sessions({ sessions: [] })).toEqual([])
  })

  it('in a stream are cleaned too, and an unreadable event is skipped', () => {
    const { events } = parseSse('data: {"type":"text.delta","seq":1,"text":null}\n\ndata: 5\n\ndata: {"type":"tool.end","seq":2,"id":"a","status":"ok","summary":{"message":"m"},"files":"no"}\n\n')
    expect(events).toHaveLength(2)
    expect(events[0]).toMatchObject({ type: 'text.delta', text: '' })
    expect(events[1]).toMatchObject({ summary: 'm', files: undefined })
  })
})
